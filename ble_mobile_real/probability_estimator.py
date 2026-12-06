"""Bounded-grid causal localization directly from asynchronously recorded RSSI."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from math import ceil, floor, isfinite, sqrt

import numpy as np
from scipy.linalg import cholesky, solve_triangular
from scipy.ndimage import gaussian_filter, label
from scipy.special import logsumexp

from .joint_estimator import RSSIPacket


@dataclass(frozen=True)
class ProbabilityOptions:
    grid_step_m: float = .25
    margin_m: float = 3.
    motion_sd_m_per_sqrt_s: float = .45
    motion: bool = True
    window_s: float = 10.
    max_coast_s: float = 20.
    region_mass: float = .95


@dataclass(frozen=True)
class PositionGrid:
    """Regular XY cells indexed row-major, beginning at the lower-left corner."""

    origin_xy: tuple[float, float]
    shape: tuple[int, int]
    step_m: float

    @classmethod
    def around(cls, anchors_xyz, step_m, margin_m):
        xy = np.asarray(anchors_xyz, dtype=float)[:, :2]
        low = np.floor((xy.min(axis=0) - margin_m) / step_m) * step_m
        cells = [ceil(value) for value in (xy.max(axis=0) + margin_m - low) / step_m]
        return cls(tuple(low), tuple(cells[::-1]), step_m)

    @cached_property
    def points(self):
        rows, columns = np.indices(self.shape)
        points = np.column_stack((columns.ravel(), rows.ravel())).astype(float)
        points = np.asarray(self.origin_xy) + self.step_m * (points + .5)
        points.setflags(write=False)
        return points

    @cached_property
    def boundary(self):
        edges = np.zeros(self.shape, dtype=bool)
        edges[[0, -1], :] = True
        edges[:, [0, -1]] = True
        return edges.ravel()

    def cell_index(self, xy):
        """Return the cell containing a point, or None for a point outside the domain."""
        j, i = (floor((value - origin) / self.step_m) for value, origin in zip(xy, self.origin_xy, strict=True))
        h, w = self.shape
        return i * w + j if 0 <= i < h and 0 <= j < w else None

    def contains(self, region_bits, xy):
        index = self.cell_index(xy)
        if region_bits is None or index is None:
            return False
        packed = bytes.fromhex(region_bits)
        if len(packed) != ceil(len(self.points) / 8):
            raise ValueError('Region does not match the position grid')
        return bool(packed[index // 8] & (1 << (7 - index % 8)))


@dataclass(frozen=True)
class PacketInnovation:
    beacon_id: str
    measurement_s: float
    residual_db: float
    standardized: float
    whitened: float


@dataclass(frozen=True)
class SpatialMode:
    """Peak of one connected highest-density-region component."""

    position: tuple[float, float]
    probability: float
    area_m2: float


@dataclass(frozen=True)
class ProbabilityResult:
    position: tuple[float, float] | None
    mean_position: tuple[float, float] | None
    region_bits: str | None
    area_m2: float | None
    region_probability: float | None
    modes: tuple[SpatialMode, ...]
    boundary_mass: float | None
    reason: str
    packets: int
    beacons: int
    window_packets: int
    window_beacons: int
    late_packets: int = 0
    prediction_count: int = 0
    log_predictive_density: float | None = None
    innovations: tuple[PacketInnovation, ...] = ()
    measurement_epochs: int = 0
    max_predictive_covariance_condition: float | None = None
    posterior_age_s: float | None = None


def highest_density_mask(probabilities, mass):
    order = np.sort(probabilities)[::-1]
    cutoff = order[min(len(order) - 1, int(np.searchsorted(np.cumsum(order), mass)))]
    # Equal-mass cells at the boundary of the set are kept together.
    return probabilities >= cutoff - 1e-14 * cutoff


def summarize_grid(grid, probabilities, mass):
    mask = highest_density_mask(probabilities, mass)
    groups, n = label(mask.reshape(grid.shape))
    groups = groups.ravel()
    modes = []
    for component in range(1, n + 1):
        idx = np.flatnonzero(groups == component)
        weights = probabilities[idx]
        modes.append(SpatialMode(tuple(grid.points[idx[np.argmax(weights)]]), float(weights.sum()),
                                 float(len(idx) * grid.step_m**2)))
    modes.sort(key=lambda mode: mode.probability, reverse=True)
    return dict(position=tuple(grid.points[np.argmax(probabilities)]),
                mean_position=tuple(probabilities @ grid.points),
                region_bits=np.packbits(mask).tobytes().hex(), area_m2=float(mask.sum() * grid.step_m**2),
                region_probability=float(probabilities[mask].sum()), modes=tuple(modes),
                boundary_mass=float(probabilities[grid.boundary].sum()))


def predictive_innovations(prior, packets, mean_by_cell, covariance_by_cell):
    """Moment-matched prediction whitened before the observation updates location."""
    mean = prior @ mean_by_cell
    centered = mean_by_cell - mean
    covariance = np.einsum('i,ijk->jk', prior, covariance_by_cell, optimize=True)
    covariance += centered.T @ (centered * prior[:, None])
    residual = np.array([packet.rssi_dbm for packet in packets]) - mean
    standardized = residual / np.sqrt(np.diag(covariance))
    white = solve_triangular(cholesky(covariance, lower=True), residual, lower=True)
    items = tuple(PacketInnovation(packet.beacon_id, packet.measurement_s, float(r), float(s), float(w))
                  for packet, r, s, w in zip(packets, residual, standardized, white, strict=True))
    return items, float(np.linalg.cond(covariance))


class ProbabilityLocator:
    """One disposable locator per physical task. RSSI and anchor geometry are the inputs."""

    def __init__(self, anchors_xyz_m: Mapping[str, Sequence[float]], observation,
                 options: ProbabilityOptions = ProbabilityOptions()):
        anchors = np.asarray(list(anchors_xyz_m.values()), dtype=float)
        if anchors.ndim != 2 or anchors.shape[1] != 3 or not np.all(np.isfinite(anchors)):
            raise ValueError('Expected at least one finite XYZ anchor')
        scales = (options.grid_step_m, options.margin_m, options.motion_sd_m_per_sqrt_s,
                  options.window_s, options.max_coast_s)
        if not all(isfinite(s) and s > 0 for s in scales) or not 0 < options.region_mass < 1:
            raise ValueError('Invalid grid, diffusion, age or credible mass')
        self.grid = PositionGrid.around(anchors, options.grid_step_m, options.margin_m)
        self.anchor_ids = frozenset(anchors_xyz_m)
        self.observation = observation
        self.options = options
        self.prior = np.full(len(self.grid.points), 1 / len(self.grid.points))
        self.probabilities = None
        self.last_tick = None
        self.state_time = None
        self.last_available = None
        self.seen = {}

    def _select(self, tick, packets):
        """Select new causal packets from an overlapping observation window."""
        window = {}
        for p in packets:
            t, a = p.measurement_s, p.available_s
            if not isfinite(t) or not isfinite(a) or a < t:
                raise ValueError('Invalid measurement or availability time')
            if not tick - self.options.window_s < t <= a <= tick:
                continue
            if p.beacon_id not in self.anchor_ids or not isfinite(p.rssi_dbm):
                raise ValueError('Invalid beacon or RSSI in a causal packet')
            key = p.beacon_id, t
            if window.setdefault(key, p) != p:
                raise ValueError('Conflicting packets with the same beacon and time')
        self.seen = {k: p for k, p in self.seen.items() if k[1] > tick - self.options.window_s}
        late, fresh = 0, []
        for key, p in window.items():
            if key in self.seen:
                if self.seen[key] != p:
                    raise ValueError('Previously received packet has changed')
                continue
            if self.last_tick is not None and p.available_s <= self.last_tick:
                raise ValueError('Scoring stream skipped a previously available packet')
            self.seen[key] = p
            if self.last_tick is not None and p.measurement_s <= self.last_tick:
                late += 1  # No delayed-state smoother in this causal implementation.
            else:
                fresh.append(p)
        fresh.sort(key=lambda p: (p.measurement_s, p.beacon_id))
        return window, fresh, late

    def _predict(self, epoch):
        if self.probabilities is None or not self.options.motion:
            return self.prior
        dt = epoch - self.state_time
        if dt < 0:
            raise ValueError('Cannot predict backwards')
        if dt == 0:
            return self.probabilities
        sd_cells = self.options.motion_sd_m_per_sqrt_s * sqrt(dt) / self.grid.step_m
        prediction = gaussian_filter(self.probabilities.reshape(self.grid.shape), sd_cells, mode='reflect').ravel()
        return prediction / prediction.sum()

    def step(self, tick: float, packets: Sequence[RSSIPacket]) -> ProbabilityResult:
        if not isfinite(tick) or (self.last_tick is not None and tick <= self.last_tick):
            raise ValueError('Output times must increase within a task')
        window, fresh, late = self._select(tick, packets)
        groups = {}
        for packet in fresh:
            groups.setdefault(packet.measurement_s, []).append(packet)
        log_score, innovations, conditions = 0., [], []
        for epoch, group in groups.items():
            prior = self._predict(epoch)
            observed = self.observation.evaluate(self.grid.points, tuple(group))
            if observed.log_density.shape != prior.shape or not np.all(np.isfinite(observed.log_density)):
                raise ValueError('Every grid cell needs a finite likelihood')
            with np.errstate(divide='ignore'):
                log_posterior = np.log(prior) + observed.log_density
            evidence = float(logsumexp(log_posterior))
            self.probabilities = np.exp(log_posterior - evidence)
            self.state_time = epoch
            new_innovations, condition = predictive_innovations(
                prior, group, observed.conditional_mean, observed.conditional_covariance)
            innovations.extend(new_innovations)
            conditions.append(condition)
            log_score += evidence
            self.observation.update(tuple(group), self.grid.points, self.probabilities, observed)
        self.last_tick = tick
        if fresh:
            self.last_available = max(p.available_s for p in fresh)
        age = tick - self.last_available if self.last_available is not None else None
        detail = dict(packets=len(fresh), beacons=len({p.beacon_id for p in fresh}), window_packets=len(window),
                      window_beacons=len({key[0] for key in window}), late_packets=late,
                      prediction_count=len(fresh), log_predictive_density=log_score if fresh else None,
                      innovations=tuple(innovations), measurement_epochs=len(groups),
                      max_predictive_covariance_condition=max(conditions) if conditions else None,
                      posterior_age_s=age)
        if self.probabilities is None or age > self.options.max_coast_s or (not fresh and not self.options.motion):
            reason = ('uninitialized' if self.probabilities is None else
                      'past-coast-age' if age > self.options.max_coast_s else 'no-fresh-packet-independent')
            return ProbabilityResult(None, None, None, None, None, (), None, reason, **detail)
        prior_at_tick = self._predict(tick) if self.options.motion else self.probabilities
        self.probabilities, self.state_time = prior_at_tick, tick
        return ProbabilityResult(**summarize_grid(self.grid, prior_at_tick, self.options.region_mass),
                                 reason='update' if fresh else 'coast', **detail)
