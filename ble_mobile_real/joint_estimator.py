"""Causal fixed-window inference for asynchronous raw BLE RSSI.

The posterior maximization retains three distinct factors: a known-height
log-RSSI mean with a Gaussian calibration prior, a Gaussian time-correlated
beacon field, and an independent Gaussian or Student-t measurement nugget.
Each window is solved afresh. The previous mode supplies a numerical start
only, so overlapping packets never enter an accumulated posterior twice.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from math import log, sqrt

import numpy as np
from scipy.linalg import cholesky, cho_solve
from scipy.optimize import least_squares
from scipy.special import logsumexp

from .statistical_model import efficient_information, sparse_slant_feasible_set


@dataclass(frozen=True)
class RSSIPacket:
    beacon_id: str
    measurement_s: float
    available_s: float
    rssi_dbm: float


@dataclass(frozen=True)
class JointOptions:
    calibration: bool = True
    temporal: bool = True
    motion: bool = True
    robust: bool = True
    window_s: float = 10.
    acceleration_intensity: float = .09
    initial_velocity_sd_m_s: float = 1.5
    student_df: float = 5.
    max_starts: int = 5
    max_evaluations: int = 160
    mode_separation_m: float = .75
    min_mode_weight: float = .02


@dataclass(frozen=True)
class PosteriorMode:
    position: tuple[float, float]
    velocity_m_s: tuple[float, float] | None
    covariance: np.ndarray
    weight: float
    objective: float
    gradient_norm: float


@dataclass(frozen=True)
class StepResult:
    position: tuple[float, float] | None
    covariance: np.ndarray | None
    modes: tuple[PosteriorMode, ...]
    reason: str
    packets: int
    beacons: int
    starts: int = 0
    converged_starts: int = 0
    evaluations: int = 0
    information_rank: int | None = None
    information_eigenvalues: tuple[float, float] | None = None
    conditional_crlb_rmse_m: float | None = None
    mixture_covariance: np.ndarray | None = None


def cv_transition(dt_s, acceleration_intensity):
    """Exact discretization of dXY=V dt, dV=sqrt(q) dW in two dimensions."""
    if not np.isfinite([dt_s, acceleration_intensity]).all() or min(dt_s, acceleration_intensity) < 0:
        raise ValueError("Require finite nonnegative time and acceleration intensity")
    eye, zero = np.eye(2), np.zeros((2, 2))
    transition = np.block([[eye, dt_s * eye], [zero, eye]])
    covariance = acceleration_intensity * np.block([
        [dt_s**3 / 3 * eye, dt_s**2 / 2 * eye],
        [dt_s**2 / 2 * eye, dt_s * eye],
    ])
    return transition, covariance


def _state_map(times, position_sd, options):
    """Map independent standard normal coordinates to all position/velocity states."""
    if not options.motion:
        return np.broadcast_to(position_sd * np.eye(2), (len(times), 2, 2))
    states = np.zeros((len(times), 4, 4 * len(times)))
    states[0, :, :4] = np.diag(np.repeat((position_sd, options.initial_velocity_sd_m_s), 2))
    for k, gap in enumerate(np.diff(times), start=1):
        f, q = cv_transition(gap, options.acceleration_intensity)
        states[k] = f @ states[k - 1]
        states[k, :, 4*k:4*k+4] = cholesky(q, lower=True, check_finite=False)
    return states


def _student_residual(standardized, df):
    """Signed sqrt deviance and its derivative, with a stable zero limit."""
    square = standardized**2
    deviance = np.sqrt((df + 1) * np.log1p(square / df))
    scale = np.full(len(square), sqrt((df + 1) / df))
    np.divide((df + 1) * np.abs(standardized), (df + square) * deviance,
              out=scale, where=deviance > 0)
    return np.copysign(deviance, standardized), scale


class _WindowModel:
    """Whiten Gaussian priors so that the latent objective adds ||z||²/2."""

    def __init__(self, estimator, t_s, packets):
        self.options = estimator.options
        self.centre = estimator.centre
        self.position_sd = estimator.position_sd
        self.t_s = t_s
        self.measurement_s = np.array([p.measurement_s for p in packets])
        self.rssi = np.array([p.rssi_dbm for p in packets])
        self.beacon_rows = np.array([estimator.index[p.beacon_id] for p in packets])
        unique_beacons, self.beacon_index = np.unique(self.beacon_rows, return_inverse=True)
        self.anchors = estimator.anchors[self.beacon_rows]
        self.height2 = (estimator.target_z - self.anchors[:, 2])**2
        self.intercepts = estimator.intercepts[self.beacon_rows]
        self.slope = estimator.slope
        self.nugget = estimator.nugget
        self.scale = self.nugget
        if self.options.robust:
            self.scale *= sqrt((self.options.student_df - 2) / self.options.student_df)

        times, use = np.unique(np.r_[self.measurement_s, t_s], return_inverse=True)
        self.span = float(t_s - times[0])
        state_maps = _state_map(times, self.position_sd, self.options)
        self.measurement_map = state_maps[use[:-1], :2]
        self.output_map = state_maps[use[-1]]
        self.state_dim = self.output_map.shape[1]

        self.intercept_factor = np.zeros((len(packets), 0))
        self.slope_factor = np.zeros(0)
        if self.options.calibration:
            indices = np.r_[unique_beacons, len(estimator.anchors)]
            covariance = estimator.calibration_covariance[np.ix_(indices, indices)]
            factor = cholesky(covariance, lower=True, check_finite=False)
            self.intercept_factor, self.slope_factor = factor[self.beacon_index], factor[-1]

        m = len(packets)
        self.process_factor = np.zeros((m, 0))
        if estimator.process_covariance is not None:
            same_beacon = self.beacon_rows[:, None] == self.beacon_rows[None, :]
            gaps = np.abs(self.measurement_s[:, None] - self.measurement_s[None, :])
            covariance = np.asarray(estimator.process_covariance(gaps)) * same_beacon
            if (covariance.shape != gaps.shape or not np.isfinite(covariance).all()
                    or not np.allclose(covariance, covariance.T)):
                raise ValueError("Invalid Gaussian process covariance")
            if not self.options.temporal:
                # Preserve the pointwise variance and Student-t nugget, removing
                # only covariance between distinct packet factors.
                covariance = np.diag(covariance.diagonal())
            eigenvalues, axes = np.linalg.eigh(covariance)
            tolerance = m * np.finfo(float).eps * max(1., eigenvalues[-1])
            if eigenvalues[0] < -tolerance:
                raise ValueError("Gaussian process covariance must be positive semidefinite")
            positive = eigenvalues > tolerance
            self.process_factor = axes[:, positive] * np.sqrt(eigenvalues[positive])

        self.calibration_stop = self.state_dim + len(self.slope_factor)
        self.dim = self.calibration_stop + self.process_factor.shape[1]
        self.prior_jacobian = np.eye(self.dim)
        self.output_jacobian = np.pad(self.output_map[:2], ((0, 0), (0, self.dim - self.state_dim)))

    def mean_and_gradient(self, latent):
        state, cal, process = np.split(latent, (self.state_dim, self.calibration_stop))
        xy = self.centre + self.measurement_map @ state
        horizontal = xy - self.anchors[:, :2]
        # The published geometry has nonzero vertical separation. This limit
        # also defines the documented behavior for an exactly coincident anchor.
        distance2 = np.square(horizontal).sum(axis=1) + self.height2
        safe = np.maximum(1e-12, distance2)
        log_range = .5 * np.log10(safe)
        slope = self.slope + self.slope_factor @ cal
        mean = self.intercepts + self.intercept_factor @ cal
        mean += slope * log_range + self.process_factor @ process
        translation = (slope / log(10.) * (distance2 > 1e-12) / safe)[:, None] * horizontal
        return mean, translation, log_range

    def residual(self, latent):
        mean, _, _ = self.mean_and_gradient(latent)
        ratio = (mean - self.rssi) / self.scale
        if self.options.robust:
            ratio, _ = _student_residual(ratio, self.options.student_df)
        return np.r_[ratio, latent]

    def jacobian(self, latent):
        mean, translation, log_range = self.mean_and_gradient(latent)
        derivatives = np.concatenate((
            np.einsum("mi,mij->mj", translation, self.measurement_map),
            self.intercept_factor + log_range[:, None] * self.slope_factor,
            self.process_factor,
        ), axis=1)
        gain = 1. / self.scale
        if self.options.robust:
            _, derivative = _student_residual((mean - self.rssi) / self.scale, self.options.student_df)
            gain = derivative[:, None] / self.scale
        return np.vstack((derivatives * gain, self.prior_jacobian))

    def output_state(self, latent):
        state = self.output_map @ latent[:self.state_dim]
        state[:2] += self.centre
        return state

    def conditional_information(self, latent):
        """Mean-information for a common XY shift and fixed Gaussian covariance."""
        _, gradient, log_range = self.mean_and_gradient(latent)
        covariance = self.process_factor @ self.process_factor.T
        covariance += self.nugget**2 * np.eye(len(self.rssi))
        propagated_cal = self.intercept_factor + log_range[:, None] * self.slope_factor
        covariance += propagated_cal @ propagated_cal.T
        return efficient_information(gradient, covariance)

    def initial(self, state):
        latent = np.zeros(self.dim)
        xy = np.asarray(state[:2])
        if self.options.motion and len(state) == 4:
            latent[2:4] = state[2:] / self.options.initial_velocity_sd_m_s
            xy = xy - self.span * state[2:]
        latent[:2] = (xy - self.centre) / self.position_sd
        return latent


class JointRSSIEstimator:
    """One isolated chronological episode; supply raw packets at each output time.

    Calibration covariance order is sorted beacon IDs followed by the signed
    slope. The optional kernel callable returns the correlated component only,
    in dB², for an array of absolute time differences. RSSI uses a 1 m reference.
    """

    def __init__(self, anchors_xyz_m: Mapping[str, Sequence[float]], target_z_m: float,
                 intercepts_dbm: Mapping[str, float], slope_db_per_decade: float,
                 calibration_covariance: np.ndarray | None,
                 process_covariance: Callable[[np.ndarray], np.ndarray] | None, nugget_sd_db: float,
                 options: JointOptions = JointOptions()):
        keys = sorted(anchors_xyz_m)
        self.index = {key: index for index, key in enumerate(keys)}
        self.anchors = np.asarray([anchors_xyz_m[key] for key in keys], dtype=float)
        self.intercepts = np.asarray([intercepts_dbm[key] for key in keys], dtype=float)
        self.target_z, self.slope, self.nugget = target_z_m, slope_db_per_decade, nugget_sd_db
        self.options = options
        self.process_covariance = process_covariance
        scales = (options.window_s, options.acceleration_intensity, options.initial_velocity_sd_m_s,
                  options.mode_separation_m, nugget_sd_db)
        if (self.anchors.shape != (len(keys), 3) or not keys or
                not np.isfinite(self.anchors).all() or not np.isfinite(self.intercepts).all() or
                not np.isfinite([target_z_m, slope_db_per_decade, options.student_df, *scales]).all() or
                min(scales) <= 0 or slope_db_per_decade >= 0 or options.student_df <= 2 or
                options.max_starts < 1 or options.max_evaluations < 1 or not 0 <= options.min_mode_weight < 1):
            raise ValueError("Invalid joint estimator configuration")
        self.calibration_covariance = None
        if options.calibration:
            covariance = np.asarray(calibration_covariance, dtype=float)
            if (covariance.shape != (len(keys) + 1,) * 2 or not np.isfinite(covariance).all()
                    or not np.allclose(covariance, covariance.T)):
                raise ValueError("Invalid sorted-beacon signed-slope covariance")
            cholesky(covariance, lower=True, check_finite=False)
            self.calibration_covariance = covariance
        self.centre = self.anchors[:, :2].mean(axis=0)
        self.position_sd = max(2., float(np.linalg.norm(np.ptp(self.anchors[:, :2], axis=0))))
        self.previous = None
        self.last_tick = None

    def _starts(self, model):
        """Separate mirror branches at initialization; retain solutions by evidence."""
        geometry = model.anchors
        # Reverse time ordering before selecting the most recent reading per beacon.
        _, first = np.unique(model.beacon_rows[::-1], return_index=True)
        representatives = len(model.rssi) - 1 - first
        pseudoranges = np.power(10., np.clip((model.rssi - model.intercepts) / model.slope, -3., 3.))
        close = representatives[np.argsort(pseudoranges[representatives])[:2]]
        local_geometry = geometry[close]
        starts = []
        if len(close) == 2:
            sparse = sparse_slant_feasible_set(local_geometry, pseudoranges[close], self.target_z)
            starts.extend(sparse.points_xy)
        if self.previous is not None and model.t_s - self.previous[0] <= self.options.window_s:
            previous_time, previous_state = self.previous
            previous_state = previous_state.copy()
            if len(previous_state) == 4:
                previous_state[:2] += (model.t_s - previous_time) * previous_state[2:]
            starts.append(previous_state)
        weights = 1. / (1. + pseudoranges[representatives]**2)
        weighted = np.average(geometry[representatives, :2], axis=0, weights=weights)
        starts.extend((weighted, self.centre))
        if len(close) == 2:
            direction = local_geometry[1, :2] - local_geometry[0, :2]
            length = np.linalg.norm(direction)
            if length > 0:
                orthogonal = np.array([-direction[1], direction[0]]) / length
                starts.extend((weighted + 2. * orthogonal, weighted - 2. * orthogonal))
        else:
            # One instantaneous range has a circle-like spatial ridge.
            anchor = local_geometry[0, :2]
            radius = min(self.position_sd, pseudoranges[close[0]])
            starts.extend(anchor + np.array([dx, dy]) * radius for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)))

        unique = []
        for state in starts:
            latent = model.initial(state)
            if all(np.linalg.norm(latent - other) > .02 for other in unique):
                unique.append(latent)
        return unique[:self.options.max_starts]

    def step(self, t_s: float, packets: Sequence[RSSIPacket]) -> StepResult:
        if not np.isfinite(t_s) or (self.last_tick is not None and t_s <= self.last_tick):
            raise ValueError("Window outputs must be chronological within one episode")
        self.last_tick = t_s
        available = tuple(sorted((p for p in packets if t_s - self.options.window_s < p.measurement_s <= t_s
                                  and p.available_s <= t_s),
                                 key=lambda p: (p.measurement_s, p.beacon_id, p.available_s, p.rssi_dbm)))
        if not available:
            return StepResult(None, None, (), "no-causal-packets", 0, 0)
        if any(p.beacon_id not in self.index or not np.isfinite(p.rssi_dbm) or
               not np.isfinite(p.available_s) or p.available_s < p.measurement_s for p in available):
            raise ValueError("Invalid timestamp, signal or beacon in a causal packet")
        beacons = len({p.beacon_id for p in available})
        model = _WindowModel(self, t_s, available)
        starts = self._starts(model)
        found = []
        evaluations = converged = 0
        for initial in starts:
            fit = least_squares(model.residual, initial, jac=model.jacobian, method="lm",
                                x_scale="jac", max_nfev=self.options.max_evaluations,
                                ftol=1e-6, xtol=1e-6, gtol=1e-6)
            evaluations += fit.nfev
            if not fit.success:
                continue
            converged += 1
            precision = cholesky(fit.jac.T @ fit.jac, lower=True, check_finite=False)
            covariance = model.output_jacobian @ cho_solve((precision, True), model.output_jacobian.T,
                                                           check_finite=False)
            log_mass = -fit.cost - np.log(precision.diagonal()).sum()
            found.append((log_mass, model.output_state(fit.x), covariance, fit))
        if not found:
            return StepResult(None, None, (), "optimizer-budget", len(available), beacons,
                              len(starts), converged, evaluations)

        distinct = []
        for entry in sorted(found, key=lambda e: e[0], reverse=True):
            if all(np.linalg.norm(entry[1][:2] - other[1][:2]) >= self.options.mode_separation_m
                   for other in distinct):
                distinct.append(entry)
        normalizer = logsumexp([entry[0] for entry in distinct])
        retained = [distinct[0], *(entry for entry in distinct[1:]
                                   if np.exp(entry[0] - normalizer) >= self.options.min_mode_weight)]
        masses = np.array([entry[0] for entry in retained])
        weights = np.exp(masses - logsumexp(masses))
        modes = tuple(PosteriorMode(tuple(state[:2]), tuple(state[2:]) if len(state) == 4 else None,
                                    cov, float(weight), float(fit.cost), float(fit.optimality))
                      for weight, (_, state, cov, fit) in zip(weights, retained, strict=True))
        _, state, covariance, fit = retained[0]
        self.previous = t_s, state
        information = model.conditional_information(fit.x)
        mixture_mean = sum(w * entry[1][:2] for w, entry in zip(weights, retained, strict=True))
        mixture_cov = sum(w * (entry[2] + np.outer(entry[1][:2] - mixture_mean, entry[1][:2] - mixture_mean))
                          for w, entry in zip(weights, retained, strict=True))
        return StepResult(modes[0].position, covariance, modes, "posterior-mode", len(available), beacons,
                          len(starts), converged, evaluations, information.rank, tuple(information.eigenvalues),
                          information.rmse_floor_m, mixture_cov)
