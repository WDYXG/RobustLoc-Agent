"""Calibration covariance and task-held-out irregular-time RSSI noise fits."""

from dataclasses import asdict, dataclass
from hashlib import sha256
from math import pi

import numpy as np
from scipy.linalg import cholesky, solve_triangular
from scipy.optimize import minimize

from . import audit


FAMILIES = ('iid', 'ou', 'matern32', 'car2')
CALIBRATION_DATE = '2024-07-03'
DEVELOPMENT_DATE = '2024-06-26'
HAC_BANDWIDTHS_S = (15, 30, 60)
NUGGET_BOUNDS_DB = (0.25, 30.0)
PROCESS_BOUNDS_DB = (0.03, 30.0)
TIME_BOUNDS_S = (1.0, 300.0)
CAR_FREQUENCY_BOUNDS = (0.002, pi / 5)


@dataclass(frozen=True)
class TemporalNoise:
    family: str
    nugget_sd_db: float
    process_sd_db: float = 0.0
    time_scale_s: float | None = None
    angular_frequency_rad_s: float | None = None

    def __post_init__(self):
        if self.family not in FAMILIES or not (np.isfinite(self.nugget_sd_db) and self.nugget_sd_db > 0):
            raise ValueError('Expected a supported noise family and positive nugget scale')
        if not np.isfinite(self.process_sd_db) or self.process_sd_db < 0:
            raise ValueError('Process scale must be nonnegative and finite')
        if self.family == 'iid':
            if self.process_sd_db or self.time_scale_s is not None or self.angular_frequency_rad_s is not None:
                raise ValueError('IID has no correlated process parameters')
        elif self.time_scale_s is None or not (np.isfinite(self.time_scale_s) and self.time_scale_s > 0):
            raise ValueError('Temporal models require a positive finite time scale')
        if self.family == 'car2':
            frequency = self.angular_frequency_rad_s
            if frequency is None or not (np.isfinite(frequency) and frequency > 0):
                raise ValueError('Underdamped CAR(2) requires a positive finite angular frequency')
        elif self.angular_frequency_rad_s is not None:
            raise ValueError('Only CAR(2) has an angular frequency')


def process_covariance(abs_gaps_s, noise):
    """Stationary process covariance for same-beacon absolute time gaps, without nugget."""
    gap = np.asarray(abs_gaps_s, dtype=float)
    if noise.family == 'iid':
        return np.zeros_like(gap)
    u = gap / noise.time_scale_s
    if noise.family == 'matern32':
        u = np.sqrt(3.0) * u
        correlation = (1.0 + u) * np.exp(-u)
    elif noise.family == 'car2':
        angle = noise.angular_frequency_rad_s * gap
        correlation = np.exp(-u) * (np.cos(angle) + u * np.sinc(angle / pi))
    else:
        correlation = np.exp(-u)
    return noise.process_sd_db ** 2 * correlation


def kernel_covariance(times_s, noise, *, include_nugget=True):
    """Covariance on irregular observation times, allowing same-time measurements."""
    t = np.asarray(times_s, dtype=float)
    if t.ndim != 1 or not np.all(np.isfinite(t)):
        raise ValueError('Expected one-dimensional finite observation times')
    matrix = process_covariance(np.abs(t[:, None] - t), noise)
    if include_nugget:
        matrix.flat[::len(t) + 1] += noise.nugget_sd_db ** 2
    return matrix


def residual_design(capture, model):
    """Diagnostic-only residual and design with positive beta and frozen mean."""
    beacon_ids = sorted(model['anchors_xyz_m'])
    beacon_index = {key: j for j, key in enumerate(beacon_ids)}
    keys = capture.MAC_ADDRESS.tolist()
    positions = capture[audit.XY].to_numpy(float)
    anchors = np.asarray([model['anchors_xyz_m'][key] for key in keys])
    dz = model['target_height_m'] - anchors[:, 2]
    squared_distance = np.sum((positions - anchors[:, :2]) ** 2, axis=1) + dz ** 2
    if np.any(squared_distance <= 0):
        raise ValueError('Log-distance is undefined for coincident observations')
    design = np.zeros((len(keys), len(beacon_ids) + 1))
    design[np.arange(len(keys)), [beacon_index[key] for key in keys]] = 1.0
    design[:, -1] = -0.5 * np.log10(squared_distance)
    theta = np.array([model['intercepts_dbm'][key] for key in beacon_ids] + [-model['slope_db_per_decade']])
    return beacon_ids, design, theta, capture.RSSI.to_numpy(float) - design @ theta


def _hac_meat(capture, scores, span_s):
    """Same-task Bartlett time kernel on sums of score vectors per recording second."""
    meat = np.zeros((scores.shape[1], scores.shape[1]))
    for _, group in capture.groupby('task', sort=False):
        times, time_index = np.unique(group.s.to_numpy(), return_inverse=True)
        epoch_scores = np.zeros((len(times), scores.shape[1]))
        np.add.at(epoch_scores, time_index, scores[group.index.to_numpy()])
        meat += epoch_scores.T @ epoch_scores
        for offset in range(1, span_s):
            dt = times[offset:] - times[:-offset]
            close = dt < span_s
            cross = epoch_scores[:-offset][close].T @ (epoch_scores[offset:][close] * (1 - dt[close, None] / span_s))
            meat += cross + cross.T
    return meat


def calibration_uncertainty(repo, manifest, model):
    """Read exactly the pinned July 3 CSV and attach uncertainty to frozen OLS means."""
    item = manifest['inputs']['calibration']
    if (manifest['dataset_commit'] != audit.COMMIT or item['date'] != CALIBRATION_DATE or
            model['date'] != CALIBRATION_DATE or item['packets'] != 13941):
        raise ValueError('Calibration manifest mismatch')
    raw = audit.git(repo, 'show', f"{audit.COMMIT}:{item['path']}")
    if sha256(raw).hexdigest() != item['sha256']:
        raise ValueError('Calibration CSV digest mismatch')
    capture = audit.parse_capture(raw, model['anchors_xyz_m'], item['path'])
    if set(capture.TIMESTAMP.str[:10]) != {CALIBRATION_DATE} or len(capture) != item['packets']:
        raise ValueError('Calibration capture date or count mismatch')
    beacon_ids, design, theta, error = residual_design(capture, model)
    count, dimension = design.shape
    gram = design.T @ design
    rank = int(np.linalg.matrix_rank(design))
    normal_residual = float(np.linalg.norm(design.T @ error, ord=np.inf))
    if rank != dimension or dimension != 17 or normal_residual > 1e-6:
        raise ValueError('Full-rank calibration design no longer reproduces the frozen OLS mean')
    bread = np.linalg.solve(gram, np.eye(dimension))
    iid = ((error @ error) / (count - dimension)) * bread
    scores = design * error[:, None]
    sensitivity = {}
    for span in HAC_BANDWIDTHS_S:
        cov = (count / (count - dimension)) * (bread @ _hac_meat(capture, scores, span) @ bread)
        cov = (cov + cov.T) / 2.0
        cholesky(cov, lower=True)
        sensitivity[str(span)] = cov.tolist()
    chosen = np.asarray(sensitivity['30'])
    sign = np.ones(dimension)
    sign[-1] = -1.0
    return dict(parameter_order=[*beacon_ids, 'beta_db_per_decade'], frozen_theta=theta.tolist(),
                covariance=chosen.tolist(), covariance_for_signed_slope=(chosen * np.outer(sign, sign)).tolist(),
                iid_covariance=iid.tolist(), covariances_by_hac_bandwidth_s=sensitivity,
                residual_rmse_db=float(np.sqrt(np.mean(error ** 2))), design_rank=rank,
                design_condition_number=float(np.linalg.cond(design)),
                primary_min_eigenvalue=float(np.linalg.eigvalsh(chosen)[0]),
                primary_parameter_sd=np.sqrt(np.diag(chosen)).tolist(),
                normal_equation_max_residual=normal_residual, primary_hac_bandwidth_s=30,
                summary='Time-Bartlett sandwich on same-task epoch-aggregated OLS scores, HC1-scaled; independent tasks assumed. '
                        'Allows same-time cross-Beacon dependence. No across-date drift term.',
                calibration_csv=item, dataset_commit=manifest['dataset_commit'],
                calibration_tasks=int(capture.task.nunique()))


@dataclass(frozen=True)
class ResidualSeries:
    task: int
    times_s: np.ndarray
    residual_db: np.ndarray
    abs_gaps_s: np.ndarray


def _noise_from_logs(family, values):
    return TemporalNoise(family, *(float(value) for value in np.exp(values)))


def _gaussian_innovations(block, noise):
    covariance = process_covariance(block.abs_gaps_s, noise)
    covariance.flat[::len(block.times_s) + 1] += noise.nugget_sd_db ** 2
    factor = cholesky(covariance, lower=True, check_finite=False)
    whitened = solve_triangular(factor, block.residual_db, lower=True, check_finite=False)
    log_density = -0.5 * (np.log(2 * pi) + whitened ** 2) - np.log(factor.diagonal())
    return log_density, whitened


def _fit_blocks(blocks, family):
    residuals = np.concatenate([block.residual_db for block in blocks])
    rms = float(np.sqrt(np.mean(residuals ** 2)))
    if family == 'iid':
        return TemporalNoise('iid', float(np.clip(rms, *NUGGET_BOUNDS_DB))), {'converged': True, 'starts': 0}
    bounds = [NUGGET_BOUNDS_DB, PROCESS_BOUNDS_DB, TIME_BOUNDS_S]
    starts = [[rms * 0.9, rms * 0.45, 8.0], [rms * 0.7, rms * 0.7, 40.0]]
    if family == 'car2':
        bounds.append(CAR_FREQUENCY_BOUNDS)
        starts = [starts[0] + [0.15], starts[1] + [0.012], starts[0] + [0.35]]
    limits = np.log(np.asarray(bounds))

    def nll(values):
        noise = _noise_from_logs(family, values)
        val = sum(-_gaussian_innovations(block, noise)[0].sum() for block in blocks)
        return val / len(residuals)

    results = [minimize(nll, np.log(np.clip(start, *np.asarray(bounds).T)), method='L-BFGS-B',
                        bounds=limits, options={'maxiter': 120, 'ftol': 1e-9}) for start in starts]
    successful = [result for result in results if result.success and np.isfinite(result.fun)]
    if not successful:
        raise RuntimeError(f'No converged optimization start for {family}: {[str(x.message) for x in results]}')
    best = min(successful, key=lambda result: result.fun)
    return _noise_from_logs(family, best.x), dict(converged=True, starts=len(results),
        converged_starts=len(successful), iterations=int(best.nit),
        training_mean_negative_log_density=float(best.fun),
        starts_negative_log_density=[float(result.fun) for result in results])


def _correlation(x, y):
    if len(x) < 3 or np.ptp(x) == 0 or np.ptp(y) == 0:
        return None
    return float(np.corrcoef(x, y)[0, 1])


def _test_blocks(blocks, noise):
    innovations, log_values, previous, current = [], [], [], []
    for block in blocks:
        log_density, whitened = _gaussian_innovations(block, noise)
        log_values.extend(log_density)
        innovations.extend(whitened)
        previous.extend(whitened[:-1])
        current.extend(whitened[1:])
    z = np.asarray(innovations)
    return dict(packets=len(z), mean_log_predictive_density_per_packet=float(np.mean(log_values)),
                mean_whitened_residual=float(np.mean(z)), whitened_rmse=float(np.sqrt(np.mean(z ** 2))),
                whitened_gaussian_95_bracket=float(np.mean(np.abs(z) <= 1.959963984540054)),
                adjacent_whitened_correlation=_correlation(previous, current), adjacent_pairs=len(previous))


def _cross_beacon_diagnostics(frame):
    # Same recorded second is the only timing alignment available here.
    centered = frame.residual_db - frame.groupby(['task', 'MAC_ADDRESS']).residual_db.transform('mean')
    groups = [(int(task), block) for task, block in frame.assign(centered=centered).groupby('task')]
    diagnostics, overall_a, overall_b = {}, [], []
    for task, block in groups:
        pairs = block[['s', 'MAC_ADDRESS', 'centered']].merge(block[['s', 'MAC_ADDRESS', 'centered']], on='s')
        pairs = pairs[pairs.MAC_ADDRESS_x < pairs.MAC_ADDRESS_y]
        x, y = pairs.centered_x.tolist(), pairs.centered_y.tolist()
        overall_a.extend(x + y)
        overall_b.extend(y + x)
        diagnostics[str(task)] = dict(pairs=len(pairs), centered_corr=_correlation(x + y, y + x))
    return dict(same_recording_second_only=True, per_task=diagnostics,
                distinct_beacon_pairs=len(overall_a) // 2,
                centered_corr=_correlation(overall_a, overall_b),
                treatment='Descriptive pooled symmetric residual association after task/beacon centering; shared packets and routes within task.')


def fit_residual_models(development_capture, model):
    """Fit pooled fixed-mean Gaussian kernels and score whole held-out development tasks."""
    if set(development_capture.TIMESTAMP.str[:10]) != {DEVELOPMENT_DATE}:
        raise ValueError('Noise fitting accepts only June 26 development observations')
    _, _, _, error = residual_design(development_capture, model)
    frame = development_capture.assign(residual_db=error)
    blocks = []
    for (task, _), group in frame.groupby(['task', 'MAC_ADDRESS'], sort=False):
        times = group.s.to_numpy(float)
        if np.any(np.diff(times) <= 0):
            raise ValueError('Expected strictly increasing same-task/beacon observation times')
        blocks.append(ResidualSeries(int(task), times, group.residual_db.to_numpy(float),
                                     np.abs(times[:, None] - times)))
    tasks = sorted(set(block.task for block in blocks))
    if len(tasks) != 7:
        raise ValueError('Development task boundaries changed')
    folds = {}
    for test_task in tasks:
        training = [block for block in blocks if block.task != test_task]
        test_blocks = [block for block in blocks if block.task == test_task]
        results = {}
        for family in FAMILIES:
            fit, receipt = _fit_blocks(training, family)
            results[family] = dict(parameters=asdict(fit), optimizer=receipt,
                                   held_out_score=_test_blocks(test_blocks, fit))
        folds[str(test_task)] = dict(training_tasks=[task for task in tasks if task != test_task],
                                    fitted=results)
    metrics = {}
    for family in FAMILIES:
        scores = [fold['fitted'][family]['held_out_score'] for fold in folds.values()]
        metrics[family] = {f'task_mean_{key}': float(np.mean([s[key] for s in scores if s[key] is not None]))
                           for key in ('mean_log_predictive_density_per_packet', 'whitened_rmse',
                                       'whitened_gaussian_95_bracket', 'adjacent_whitened_correlation')}
        metrics[family]['pooled_mean_log_predictive_density_per_packet'] = float(np.average(
            [score['mean_log_predictive_density_per_packet'] for score in scores],
            weights=[score['packets'] for score in scores]))
    results = {}
    for family in FAMILIES:
        fit, receipt = _fit_blocks(blocks, family)
        results[family] = dict(parameters=asdict(fit), optimizer=receipt)
    score_name = 'task_mean_mean_log_predictive_density_per_packet'
    return dict(folds=folds, full_development_fit=results, comparison=metrics,
                highest_task_equal_predictive_density=max(FAMILIES, key=lambda family: metrics[family][score_name]),
                cross_beacon=_cross_beacon_diagnostics(frame), packets=len(frame), blocks=len(blocks),
                has_channel_column=any('channel' in column.lower() for column in development_capture.columns),
                recording_timestamp_field='TIMESTAMP', separately_measured_arrival_timestamp=False,
                parameter_bounds=dict(nugget_sd_db=NUGGET_BOUNDS_DB, process_sd_db=PROCESS_BOUNDS_DB,
                                      time_scale_s=TIME_BOUNDS_S, angular_frequency_rad_s=CAR_FREQUENCY_BOUNDS),
                scope='Fixed frozen mean, Gaussian marginal MLE, pooled process and nugget variance components. '
                      'Exact chronological innovations within each held-out task/beacon, no held-out fit inputs. '
                      'Reference positions used only to form residual targets; RSSI residual fit and forecast are not position evaluation. '
                      'Models reset at every task boundary and omit shared processes.')
