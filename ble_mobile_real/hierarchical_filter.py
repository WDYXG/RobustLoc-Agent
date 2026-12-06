"""Two-clock assumed-density filtering for raw RSSI observations.

The physical state lives at output ticks. The calibration parameters are
static and the beacon OU states advance at each actual measurement time. A
packet is used once, at its first causal output tick. Within a batch, positions
are either shared or tied to the current velocity by bounded timestamp offsets.
"""

from dataclasses import dataclass
from math import isfinite

import numpy as np
from scipy.special import logsumexp

from .hierarchical_observations import packet_mean_and_jacobian, packet_update, propagate_ou
from .joint_estimator import RSSIPacket, cv_transition


@dataclass(frozen=True)
class HierarchicalOptions:
    within_window_motion: bool = False
    max_modes: int = 1
    temporal: bool = True
    robust: bool = True
    window_s: float = 10.
    velocity_prior: float = .20
    acceleration_intensity: float = .0008
    motion_gain: float = .50
    motion_information_floor: float = .05
    max_coast_s: float = 20.
    max_position_sd_m: float = 10.
    reported_mode_mass: float = .99


@dataclass(frozen=True)
class Mode:
    position: tuple
    velocity_m_s: tuple
    covariance: np.ndarray
    weight: float


@dataclass(frozen=True)
class HierarchicalResult:
    position: tuple | None
    covariance: np.ndarray | None
    modes: tuple
    reason: str
    packets: int
    beacons: int
    window_packets: int = 0
    window_beacons: int = 0
    late_packets: int = 0
    log_predictive_density: float | None = None
    prediction_count: int = 0
    motion_activated: bool = False
    motion_information_min: float | None = None
    mixture_covariance: np.ndarray | None = None
    full_state_mean: np.ndarray | None = None
    state_position_sd_m: float | None = None


@dataclass
class _Branch:
    mean: np.ndarray
    covariance: np.ndarray
    log_weight: float


def _predict_motion(mean, covariance, gap_s, intensity):
    transition, process = cv_transition(gap_s, intensity)
    mean, covariance = mean.copy(), covariance.copy()
    mean[:4] = transition @ mean[:4]
    covariance[:4, :] = transition @ covariance[:4, :]
    covariance[:, :4] = covariance[:, :4] @ transition.T
    covariance[:4, :4] += process
    return mean, covariance


def motion_information(position_jacobian, packet_lags_s, marginal_variance_db2):
    """Weak-axis velocity information after projecting away unknown XY."""
    jac = np.asarray(position_jacobian) / np.sqrt(marginal_variance_db2)
    lags = np.asarray(packet_lags_s)
    if np.unique(lags).size < 2 or len(jac) < 4:
        return 0.
    velocity = jac * lags[:, None]
    profiled = velocity - jac @ np.linalg.lstsq(jac, velocity, rcond=None)[0]
    return max(0., float(np.linalg.eigvalsh(profiled.T @ profiled)[0]))


class HierarchicalRSSIFilter:
    """A new object per task; online updates never receive reference positions."""

    def __init__(self, anchors_xyz_m, target_z_m, intercepts_dbm, slope_db_per_decade,
                 calibration_covariance, noise, options=HierarchicalOptions()):
        keys = sorted(anchors_xyz_m)
        self.index = {name: i for i, name in enumerate(keys)}
        self.anchors = np.asarray([anchors_xyz_m[name] for name in keys], dtype=float)
        self.intercepts = np.asarray([intercepts_dbm[name] for name in keys], dtype=float)
        self.calibration = np.asarray(calibration_covariance, dtype=float)
        self.target_height, self.slope, self.noise, self.options = target_z_m, slope_db_per_decade, noise, options
        if (self.anchors.shape != (len(keys), 3) or not len(keys) or not np.isfinite(self.anchors).all()
                or self.calibration.shape != (len(keys) + 1, len(keys) + 1)
                or not np.isfinite(self.calibration).all() or not np.allclose(self.calibration, self.calibration.T)
                or not np.isfinite(self.intercepts).all() or not isfinite(target_z_m)
                or not isfinite(slope_db_per_decade) or slope_db_per_decade >= 0
                or (options.temporal and noise.family not in ('ou', 'iid'))
                or type(options.max_modes) is not int or not 1 <= options.max_modes <= 4
                or not 0 < options.reported_mode_mass <= 1
                or not (0 <= options.motion_gain <= 1) or not isfinite(options.motion_information_floor)
                or options.motion_information_floor <= 0 or any(not isfinite(x) or x <= 0 for x in (
                    options.window_s, options.velocity_prior, options.acceleration_intensity,
                    options.max_coast_s, options.max_position_sd_m))):
            raise ValueError('Invalid hierarchical filter configuration')
        np.linalg.cholesky(self.calibration)
        self.mean = self.anchors[:, :2].mean(axis=0)
        self.position_sd = max(3., .55 * float(np.linalg.norm(np.ptp(self.anchors[:, :2], axis=0))))
        self.branches = []
        self.last_tick = None
        self.last_observation_available = None
        self.seen = {}

    def _initialize(self, observed):
        n = len(self.anchors)
        mean = np.r_[self.mean, np.zeros(3 + 2*n)]
        prior = np.zeros((len(mean), len(mean)))
        prior[:2, :2] = np.eye(2) * self.position_sd**2
        prior[2:4, 2:4] = np.eye(2) * self.options.velocity_prior**2
        prior[4:5+n, 4:5+n] = self.calibration
        prior[5+n:, 5+n:] = np.eye(n) * self.noise.process_sd_db**2
        count = self.options.max_modes
        if count == 1:
            return [_Branch(mean, prior, 0.)]

        # Condition the prior orientation on the visible beacon identities only.
        # A symmetric two-mode prior separates the weak side of the beacon line.
        xy = self.anchors[sorted(observed), :2]
        differences = xy[None, :, :] - xy[:, None, :]
        direction = differences.reshape(-1, 2)[np.argmax(np.sum(differences**2, axis=-1))]
        norm = np.linalg.norm(direction)
        primary = np.array([-direction[1], direction[0]]) / norm if norm else np.array([1., 0.])
        secondary = np.array([-primary[1], primary[0]])
        angles = np.arange(count) * (2*np.pi / count)
        offsets = .80 * self.position_sd * (np.outer(np.cos(angles), primary) + np.outer(np.sin(angles), secondary))
        offsets -= offsets.mean(axis=0)
        prior[:2, :2] -= offsets.T @ offsets / count
        return [_Branch(mean + np.r_[offset, np.zeros(len(mean) - 2)], prior.copy(), -np.log(count))
                for offset in offsets]

    def _select(self, tick, packets):
        window = {}
        for packet in packets:
            recorded, available = packet.measurement_s, packet.available_s
            if not isfinite(recorded) or not isfinite(available) or available < recorded:
                raise ValueError('Invalid measurement or availability time')
            if not (tick - self.options.window_s < recorded <= available <= tick):
                continue
            if packet.beacon_id not in self.index or not isfinite(packet.rssi_dbm):
                raise ValueError('Invalid causal RSSI measurement')
            key = packet.beacon_id, recorded
            if window.setdefault(key, packet) != packet:
                raise ValueError('Conflicting packets share a measurement key')
        self.seen = {key: packet for key, packet in self.seen.items() if key[1] > tick - self.options.window_s}
        fresh, late = [], 0
        for key, packet in window.items():
            if key in self.seen:
                if self.seen[key] != packet:
                    raise ValueError('Previously delivered packet changed')
                continue
            if self.last_tick is not None and packet.available_s <= self.last_tick:
                raise ValueError('Previously available packet missing from the received stream')
            self.seen[key] = packet
            if self.last_tick is not None and packet.measurement_s < self.last_tick:
                late += 1
            else:
                fresh.append(packet)
        fresh.sort(key=lambda p: (p.measurement_s, p.beacon_id))
        return window, fresh, late

    def _position_parameters(self, packet):
        beacon = self.index[packet.beacon_id]
        return beacon, self.anchors[beacon], self.target_height, self.intercepts[beacon], self.slope

    def _update(self, tick, fresh):
        count = len(fresh)
        lag = np.array([p.measurement_s - tick for p in fresh])
        information_min = None
        if self.options.within_window_motion and count:
            centre = max(self.branches, key=lambda branch: branch.log_weight).mean
            gradients = [packet_mean_and_jacobian(centre, *self._position_parameters(p), 0.,
                                                 temporal=self.options.temporal)[1][:2] for p in fresh]
            variance = self.noise.nugget_sd_db**2 + self.noise.process_sd_db**2
            information_min = motion_information(gradients, lag, variance)
        motion = information_min is not None and information_min >= self.options.motion_information_floor
        effective_lag = self.options.motion_gain * lag if motion else np.zeros_like(lag)
        log_mass = []
        advanced = []
        for branch in self.branches:
            time = self.last_tick if self.last_tick is not None else fresh[0].measurement_s
            mean, covariance = branch.mean, branch.covariance
            evidence = branch.log_weight
            for packet, offset in zip(fresh, effective_lag, strict=True):
                if self.options.temporal:
                    mean, covariance = propagate_ou(mean, covariance, packet.measurement_s - time, self.noise)
                mean, covariance, log_score = packet_update(mean, covariance, *self._position_parameters(packet),
                        packet.rssi_dbm, offset, self.noise, temporal=self.options.temporal, robust=self.options.robust)
                evidence += log_score
                time = packet.measurement_s
            if self.options.temporal:
                mean, covariance = propagate_ou(mean, covariance, tick - time, self.noise)
            advanced.append((mean, covariance))
            log_mass.append(evidence)
        log_score = float(logsumexp(log_mass))
        self.branches = [_Branch(mean, covariance, evidence - log_score)
                         for (mean, covariance), evidence in zip(advanced, log_mass, strict=True)]
        return log_score if count else None, motion, information_min

    def step(self, tick, packets: tuple[RSSIPacket, ...]) -> HierarchicalResult:
        if not isfinite(tick) or (self.last_tick is not None and tick <= self.last_tick):
            raise ValueError('Output times must increase within one task')
        window, fresh, late = self._select(tick, packets)
        fresh_beacons = {self.index[p.beacon_id] for p in fresh}
        details = dict(packets=len(fresh), beacons=len(fresh_beacons), window_packets=len(window),
                       window_beacons=len({key[0] for key in window}), late_packets=late)
        if not self.branches:
            if not fresh:
                self.last_tick = tick
                return HierarchicalResult(None, None, (), 'uninitialized', **details)
            self.branches = self._initialize(fresh_beacons)
        if self.last_tick is not None:
            self.branches = [_Branch(*_predict_motion(b.mean, b.covariance, tick - self.last_tick,
                            self.options.acceleration_intensity), b.log_weight) for b in self.branches]
        log_score, motion, information = self._update(tick, fresh)
        self.last_tick = tick
        if fresh:
            self.last_observation_available = max(p.available_s for p in fresh)
        ordered = sorted(self.branches, key=lambda b: b.log_weight, reverse=True)
        weights = np.exp([b.log_weight for b in ordered])
        mixed = sum(w * b.mean for w, b in zip(weights, ordered, strict=True))
        xy = mixed[:2]
        covariance = sum(w * (b.covariance[:2, :2] + np.outer(b.mean[:2] - xy, b.mean[:2] - xy))
                         for w, b in zip(weights, ordered, strict=True))
        sd = float(np.sqrt(np.linalg.eigvalsh(covariance)[-1]))
        values = details | dict(log_predictive_density=log_score, prediction_count=len(fresh),
                                motion_activated=motion, motion_information_min=information,
                                state_position_sd_m=sd, full_state_mean=mixed)
        if tick - self.last_observation_available > self.options.max_coast_s or sd > self.options.max_position_sd_m:
            reason = 'past-coast-age' if tick - self.last_observation_available > self.options.max_coast_s else 'uncertain'
            return HierarchicalResult(None, None, (), reason, **values)
        modes, included = [], 0.
        for b, weight in zip(ordered, weights, strict=True):
            modes.append(Mode(tuple(b.mean[:2]), tuple(b.mean[2:4]), b.covariance[:2, :2], float(weight)))
            included += weight
            if included >= self.options.reported_mode_mass:
                break
        return HierarchicalResult(modes[0].position, modes[0].covariance, tuple(modes), 'update' if fresh else 'coast',
                                  mixture_covariance=covariance, **values)
