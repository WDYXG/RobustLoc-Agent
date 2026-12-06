"""Orthogonal covariance signatures and causal batch likelihoods for raw RSSI."""

from dataclasses import asdict, dataclass
from math import log, pi

import numpy as np
from scipy.linalg import cholesky, solve_triangular
from scipy.optimize import minimize
from scipy.special import logsumexp

from .joint_noise import DEVELOPMENT_DATE, residual_design


LOG_2PI = log(2 * pi)
OUTLIER_PROBABILITY = .08
OUTLIER_SCALE_RATIO = 4.


@dataclass(frozen=True)
class NoiseParameters:
    shared_sd_db: float
    process_sd_db: float
    nugget_sd_db: float
    time_scale_s: float

    def __post_init__(self):
        values = (self.shared_sd_db, self.process_sd_db, self.nugget_sd_db, self.time_scale_s)
        if not np.isfinite(values).all() or min(values[:2]) < 0 or min(values[2:]) <= 0:
            raise ValueError('Covariance components must be finite, with positive nugget and time scale')


@dataclass(frozen=True)
class EpochLikelihood:
    log_density: np.ndarray
    conditional_mean: np.ndarray
    conditional_covariance: np.ndarray
    time_s: float
    packet_identity: tuple
    prior_mean: np.ndarray
    prior_covariance: np.ndarray
    cross_covariance: np.ndarray
    component_probability: np.ndarray
    clean_precision: np.ndarray
    clean_score: np.ndarray
    rank_one_scale: np.ndarray | None


def _component_weights(size):
    """Independent Bernoulli contamination conditioned on at most one event."""
    p = OUTLIER_PROBABILITY
    return np.r_[1 - p, np.full(size, p)] / (1 - p + size * p)


def _gaussian_components(error, background_covariance, noise_sd, robust):
    """Compute the normalized mixture using exact rank-one determinant/inverse changes."""
    size = error.shape[1]
    total_variance = noise_sd ** 2
    weights = _component_weights(size) if robust else np.ones(1)
    excess = OUTLIER_SCALE_RATIO ** 2 - 1
    clean_variance = total_variance / (1 + weights[-1] * excess) if robust else total_variance
    covariance = background_covariance + clean_variance * np.eye(size)
    factor = np.linalg.cholesky(covariance)
    whitened = np.linalg.solve(factor, error[..., None])[..., 0]
    precision = np.linalg.inv(covariance)
    score = (precision @ error[..., None])[..., 0]
    base = -.5 * (size * LOG_2PI + np.sum(whitened ** 2, axis=1)) - np.log(
        np.diagonal(factor, axis1=1, axis2=2)).sum(axis=1)
    if not robust:
        return base, np.ones((len(error), 1)), precision, score, None
    update = clean_variance * excess
    determinant_ratio = 1 + update * np.diagonal(precision, axis1=1, axis2=2)
    correction = update / determinant_ratio
    relative = .5 * (correction * score ** 2 - np.log(determinant_ratio))
    log_terms = base[:, None] + np.column_stack((np.zeros(len(error)), relative)) + np.log(weights)
    normalizer = logsumexp(log_terms, axis=1)
    return normalizer, np.exp(log_terms - normalizer[:, None]), precision, score, correction


class ProbabilityObservation:
    """Per-epoch likelihood and nuisance moments for a sequential position grid.

    The static calibration covariance is propagated within the epoch. The
    likelihood projects the incoming joint state to independent location and OU
    marginals, and does not persist calibration posterior across epochs.
    """

    def __init__(self, anchors_xyz_m, target_z_m, intercepts_dbm, slope_db_per_decade,
                 calibration_covariance, noise, *, shared=True, temporal=True, robust=True):
        ids = sorted(anchors_xyz_m)
        self.index = {key: k for k, key in enumerate(ids)}
        self.xyz = np.asarray([anchors_xyz_m[key] for key in ids], dtype=float)
        self.intercepts = np.asarray([intercepts_dbm[key] for key in ids], dtype=float)
        self.target_z, self.slope, self.noise = target_z_m, slope_db_per_decade, noise
        self.calibration = np.asarray(calibration_covariance, dtype=float)
        n = len(ids)
        if (not n or self.xyz.shape != (n, 3) or not np.isfinite(self.xyz).all() or
                not np.isfinite(self.intercepts).all() or not np.isfinite([target_z_m, self.slope]).all()
                or self.slope >= 0 or self.calibration.shape != (n + 1, n + 1)
                or not np.isfinite(self.calibration).all() or not np.allclose(self.calibration, self.calibration.T)
                or np.min(np.linalg.eigvalsh(self.calibration)) < -1e-10):
            raise ValueError('Invalid observation model geometry or calibration')
        self.shared, self.temporal, self.robust = shared, temporal, robust
        self.stationary = noise.process_sd_db ** 2 * np.eye(n)
        self._mean = np.zeros(n)
        self._covariance = self.stationary.copy()
        self._last_time = None

    def _packet_values(self, packets):
        identity = tuple((p.beacon_id, float(p.measurement_s), float(p.rssi_dbm)) for p in packets)
        if (not identity or len({p[0] for p in identity}) != len(identity) or
                len({p[1] for p in identity}) != 1 or not np.isfinite([p[1:] for p in identity]).all()):
            raise ValueError('An epoch must have unique beacons at one finite measurement time')
        timestamp = identity[0][1]
        if self._last_time is not None and timestamp <= self._last_time:
            raise ValueError('Each observed epoch must be used once in chronological order')
        indices = np.array([self.index[p[0]] for p in identity])
        return timestamp, indices, np.array([p[2] for p in identity]), identity

    def evaluate(self, points_xy, packets):
        """Candidate-conditional normalized log densities, without updating history."""
        t_s, indices, rssi, identity = self._packet_values(packets)
        points = np.asarray(points_xy, dtype=float)
        if points.ndim != 2 or points.shape[1] != 2 or not len(points) or not np.isfinite(points).all():
            raise ValueError('A finite nonempty XY grid is required')
        if self.temporal and self._last_time is not None:
            rho = np.exp(-(t_s - self._last_time) / self.noise.time_scale_s)
            mean = rho * self._mean
            covariance = rho ** 2 * self._covariance + (1 - rho ** 2) * self.stationary
        else:
            mean = np.zeros(len(self.stationary))
            covariance = self.stationary
        cross = covariance[:, indices]
        anchors = self.xyz[indices]
        offsets = points[:, None] - anchors[None, :, :2]
        squared_ranges = np.sum(offsets ** 2, axis=2) + (self.target_z - anchors[:, 2]) ** 2
        if np.any(squared_ranges <= 0):
            raise ValueError('RSSI mean is undefined at a coincident three-dimensional point')
        log_range = .5 * np.log10(squared_ranges)
        prediction = self.intercepts[indices] + self.slope * log_range + mean[indices]
        cal_cross = self.calibration[indices, -1]
        row_slope = log_range[:, :, None]
        cal = (self.calibration[np.ix_(indices, indices)][None, :, :] + row_slope * cal_cross[None, None, :]
               + cal_cross[None, :, None] * row_slope.transpose(0, 2, 1)
               + self.calibration[-1, -1] * row_slope @ row_slope.transpose(0, 2, 1))
        n = len(indices)
        relative_shared = np.ones((n, n)) if self.shared else np.eye(n)
        background = cal + cross[indices] + self.noise.shared_sd_db ** 2 * relative_shared
        marginal = background + self.noise.nugget_sd_db ** 2 * np.eye(n)
        density, probability, precision, score, rank_one_scale = _gaussian_components(
            rssi - prediction, background, self.noise.nugget_sd_db, self.robust)
        return EpochLikelihood(density, prediction, marginal, t_s, identity, mean, covariance, cross,
                               probability, precision, score, rank_one_scale)

    def update(self, packets, points_xy, posterior, evaluation):
        """Project posterior nuisance to its Gaussian moments for the next epoch."""
        t_s, _, _, identity = self._packet_values(packets)
        weight = np.asarray(posterior, dtype=float)
        if (identity != evaluation.packet_identity or weight.shape != evaluation.log_density.shape or
                len(points_xy) != len(weight) or not np.isfinite(weight).all() or np.any(weight < 0)
                or not np.isclose(weight.sum(), 1., atol=1e-9, rtol=0)):
            raise ValueError('Update requires the evaluated epoch and normalized position weights')
        if self.temporal and self.noise.process_sd_db > 0:
            precision = evaluation.clean_precision
            score = evaluation.clean_score
            expectation_precision = np.einsum('g,gij->ij', weight, precision)
            component_weights = weight[:, None] * evaluation.component_probability
            if evaluation.rank_one_scale is None:
                component_score = score[:, None, :]
            else:
                correction = evaluation.rank_one_scale
                # Each alternative inflates one packet's conditional nugget.
                alternative = score[:, None, :] - (correction * score)[:, :, None] * precision.transpose(0, 2, 1)
                component_score = np.concatenate((score[:, None, :], alternative), axis=1)
                expectation_precision -= np.einsum('gj,gij,gkj->ik', component_weights[:, 1:] * correction,
                                                    precision, precision)
            first = np.einsum('gj,gji->i', component_weights, component_score)
            second = np.einsum('gj,gji,gjk->ik', component_weights, component_score, component_score)
            cross = evaluation.cross_covariance
            self._mean = evaluation.prior_mean + cross @ first
            covariance = evaluation.prior_covariance + cross @ (second - first[:, None] * first[None, :]
                                                                 - expectation_precision) @ cross.T
            self._covariance = (covariance + covariance.T) * .5
            # Moment matching is PSD analytically. Fail on substantive numerical drift.
            if np.min(np.linalg.eigvalsh(self._covariance)) < -1e-8:
                raise RuntimeError('OU posterior covariance lost positive semidefiniteness')
        self._last_time = t_s


@dataclass(frozen=True)
class ResidualBlock:
    """A complete task, used for covariance fitting or residual scoring only."""

    task: int
    t_s: np.ndarray
    beacon: np.ndarray
    residual_db: np.ndarray
    calibration_covariance: np.ndarray

    def __post_init__(self):
        if (not len(self.t_s) or self.t_s.ndim != 1 or self.beacon.shape != self.t_s.shape or
                self.residual_db.shape != self.t_s.shape or
                self.calibration_covariance.shape != (len(self.t_s), len(self.t_s)) or
                np.any(np.diff(self.t_s) < 0) or not np.isfinite(self.residual_db).all()):
            raise ValueError('Expected a finite chronological residual block from one task')


@dataclass(frozen=True)
class _Prepared:
    task: int
    residual: np.ndarray
    gaps: np.ndarray
    same_epoch: np.ndarray
    same_beacon: np.ndarray
    calibration: np.ndarray
    beacon: np.ndarray


def _prepared(block):
    gaps = np.abs(block.t_s[:, None] - block.t_s[None, :])
    return _Prepared(block.task, block.residual_db, gaps, gaps == 0,
                     block.beacon[:, None] == block.beacon[None, :], block.calibration_covariance, block.beacon)


def _task_covariance(block, params, *, shared=True, temporal=True):
    n = len(block.residual)
    iid_variance = params.nugget_sd_db ** 2
    covariance = block.calibration.copy()
    if shared:
        covariance += params.shared_sd_db ** 2 * block.same_epoch
    else:
        iid_variance += params.shared_sd_db ** 2
    if temporal:
        covariance += params.process_sd_db ** 2 * np.exp(-block.gaps / params.time_scale_s) * block.same_beacon
    else:
        iid_variance += params.process_sd_db ** 2
    covariance.flat[::n + 1] += iid_variance
    return covariance


def _innovations(block, params, *, shared=True, temporal=True):
    cov = _task_covariance(block, params, shared=shared, temporal=temporal)
    factor = cholesky(cov, lower=True, check_finite=False)
    white = solve_triangular(factor, block.residual, lower=True, check_finite=False)
    nll = .5 * (LOG_2PI + white ** 2) + np.log(factor.diagonal())
    return nll, white


BOUNDS = ((.05, 12.), (.05, 18.), (.25, 20.), (1., 200.))


def fit_covariance_blocks(residual_blocks):
    """Fit pooled Gaussian residual variance components with bounded multi-start MLE."""
    blocks = [_prepared(block) for block in residual_blocks]
    if not blocks:
        raise ValueError('At least one training task is required')
    sample = np.concatenate([block.residual for block in blocks])
    scale = float(np.sqrt(np.mean(sample ** 2)))
    bounds = np.asarray(BOUNDS)
    starts = ([scale * .3, scale * .45, scale * .8, 12.],
              [scale * .55, scale * .55, scale * .65, 28.])

    def objective(log_theta):
        params = NoiseParameters(*np.exp(log_theta))
        return sum(np.sum(_innovations(block, params)[0]) for block in blocks) / len(sample)

    solutions = [minimize(objective, np.log(np.clip(start, *bounds.T)), method='L-BFGS-B',
                          bounds=np.log(bounds), options={'maxiter': 110, 'ftol': 1e-10}) for start in starts]
    valid = [p for p in solutions if p.success and np.isfinite(p.fun)]
    if not valid:
        raise RuntimeError('No finite converged residual covariance fit')
    best = min(valid, key=lambda p: p.fun)
    params = NoiseParameters(*map(float, np.exp(best.x)))
    active = np.isclose(best.x[:, None], np.log(bounds), atol=1e-4, rtol=0).any(axis=1)
    metadata = dict(starts=len(solutions), converged_starts=len(valid), iterations=int(best.nit),
                    function_evaluations=int(sum(p.nfev for p in solutions)),
                    mean_training_nll=float(best.fun),
                    start_nll=[float(p.fun) for p in solutions],
                    active_bounds=[name for name, flag in zip(asdict(params), active, strict=True) if flag])
    return params, metadata


def covariance_signature(residual_blocks, params):
    """Rank of the fixed-mean covariance derivatives in log-parameter coordinates."""
    products = np.zeros((4, 4))
    shared_pairs = time_pairs = size = 0
    for raw in residual_blocks:
        block = _prepared(raw)
        same_epoch = np.triu(block.same_epoch, 1)
        same_beacon = np.triu(block.same_beacon, 1)
        shared_pairs += int(np.count_nonzero(same_epoch & ~block.same_beacon))
        time_pairs += int(np.count_nonzero(same_beacon & ~block.same_epoch))
        n = len(block.residual)
        size += n
        v = block.gaps / params.time_scale_s
        scan = np.exp(-v) * block.same_beacon
        derivative = np.stack((2 * params.shared_sd_db ** 2 * block.same_epoch,
                               2 * params.process_sd_db ** 2 * scan,
                               2 * params.nugget_sd_db ** 2 * np.eye(n), params.process_sd_db ** 2 * v * scan))
        flat = derivative.reshape(4, -1)
        products += flat @ flat.T
    singular = np.sqrt(np.maximum(0., np.linalg.eigvalsh(products)[::-1]))
    threshold = 1e-7 * singular[0]
    rank = int(np.sum(singular > threshold))
    return dict(rank=rank, condition=float(singular[0] / singular[-1]) if rank == 4 else None,
                singular_values=singular.tolist(), simultaneous_cross_beacon_pairs=shared_pairs,
                across_epoch_same_beacon_pairs=time_pairs, packets=size,
                diagnostic='Unweighted covariance derivative rank on the declared design, not a physical label or variance confidence interval')


def _correlation(a, b):
    if len(a) < 3 or not np.ptp(a) or not np.ptp(b):
        return None
    return float(np.corrcoef(a, b)[0, 1])


def held_out_scores(raw, params):
    block = _prepared(raw)
    if len(set(zip(raw.t_s, raw.beacon, strict=True))) != len(raw.t_s):
        raise ValueError('Duplicate beacon and second inside held-out residual task')
    scores = {}
    rows, cols = np.nonzero(np.triu(block.same_epoch & ~block.same_beacon, 1))
    by_beacon = [np.flatnonzero(raw.beacon == beacon) for beacon in np.unique(raw.beacon)]
    left = np.concatenate([indices[:-1] for indices in by_beacon])
    right = np.concatenate([indices[1:] for indices in by_beacon])
    for label, shared, time in (('shared-ou', True, True), ('independent-epoch', False, True),
                                ('time-white', True, False), ('iid', False, False)):
        nll, white = _innovations(block, params, shared=shared, temporal=time)
        same_a, same_b = np.r_[white[rows], white[cols]], np.r_[white[cols], white[rows]]
        scores[label] = dict(packets=len(nll), mean_log_density=float(-np.mean(nll)),
                             whitened_rmse=float(np.sqrt(np.mean(white ** 2))),
                             whitened_adjacent_same_beacon_corr=_correlation(white[left], white[right]),
                             whitened_same_epoch_cross_beacon_corr=_correlation(same_a, same_b),
                             same_beacon_pairs=len(left), same_epoch_cross_beacon_pairs=len(rows))
    return scores


def fit_noise_models(capture, model, covariance_signed):
    """Leave each June 26 task out of fitting in its entirety."""
    if set(capture.TIMESTAMP.str[:10]) != {DEVELOPMENT_DATE}:
        raise ValueError('Research fitting accepts only June 26 capture')
    _, design, _, error = residual_design(capture, model)
    design[:, -1] *= -1  # Convert the positive beta design to a signed slope.
    covariance_signed = np.asarray(covariance_signed, dtype=float)
    blocks = []
    for task, rows in capture.reset_index(drop=True).groupby('task', sort=False):
        selectors = rows.index.to_numpy()
        h = design[selectors]
        blocks.append(ResidualBlock(int(task), rows.s.to_numpy(), rows.MAC_ADDRESS.to_numpy(), error[selectors],
                                    h @ covariance_signed @ h.T))
    if len(blocks) != 7 or sum(len(block.residual_db) for block in blocks) != 3345:
        raise ValueError('Frozen complete-task development population changed')
    folds = {}
    for held in blocks:
        train = [block for block in blocks if block.task != held.task]
        params, optimization = fit_covariance_blocks(train)
        folds[str(held.task)] = dict(training_tasks=[block.task for block in train], parameters=asdict(params),
                                     optimizer=optimization, covariance_signature=covariance_signature(train, params),
                                     held_out_score=held_out_scores(held, params))
    summary = {}
    for name in next(iter(folds.values()))['held_out_score']:
        rows = [fold['held_out_score'][name] for fold in folds.values()]
        summary[name] = {key: float(np.mean([p[key] for p in rows if p[key] is not None])) for key in
                         ('mean_log_density', 'whitened_rmse', 'whitened_adjacent_same_beacon_corr',
                          'whitened_same_epoch_cross_beacon_corr') if any(p[key] is not None for p in rows)}
    return dict(folds=folds, comparison_task_equal=summary, bounds=BOUNDS,
                calibration='Frozen July 3 design mean and signed-slope HAC covariance. '
                            'Residual forecasts integrate the shared calibration draw across a task; '
                            'position-grid filters marginalize within epoch then project it away.',
                variance_structure='Gaussian shared independent recording-epoch effect, per-beacon OU, iid nugget. '
                                   'Paired ablations retain pointwise variance and keep fitted settings.',
                truth_boundary='The seven June 26 labels supply the offline residual objective. '
                               'Each scored task is kept out of parameter fitting, and never supplies locator inputs.')


def main():
    import argparse
    from pathlib import Path
    from time import perf_counter

    from v5.researcher.io import file_hash, read, write_new
    from .research.data import STAGE2
    from .research.round2_data import development_inputs

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-repo', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError('Residual fit requires a new artifact')
    start = perf_counter()
    manifest, model, capture = development_inputs(args.source_repo)
    calibration_path = STAGE2.parent / 'v5-ble-joint-001' / 'calibration-uncertainty.json'
    calibration_hash = file_hash(calibration_path)
    if calibration_hash != '3537f2627329786e178e6909c43909fe39aaefacb2b0d3515e3f0a5350ca7a12':
        raise ValueError('Frozen July 3 covariance differs from its archive SHA-256')
    calibration = read(calibration_path)
    if calibration['parameter_order'][:-1] != sorted(model['anchors_xyz_m']):
        raise ValueError('Frozen calibration design changed')
    result = fit_noise_models(capture, model, calibration['covariance_for_signed_slope'])
    result['provenance'] = dict(source_commit=manifest['dataset_commit'],
        raw_csv_reads=[manifest['inputs']['development']],
        frozen_calibration=calibration['calibration_csv'], frozen_covariance_sha256=calibration_hash,
        frozen_calibration_mean_sha256=file_hash(STAGE2 / 'calibration.json'),
        logic_sha256=file_hash(__file__), elapsed_wall_s=perf_counter() - start)
    write_new(args.output, result)


if __name__ == '__main__':
    main()
