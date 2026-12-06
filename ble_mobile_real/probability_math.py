"""Independent local information and seeded synthetic checks for packet RSSI models."""

from collections import defaultdict
from dataclasses import dataclass
from math import log

import numpy as np
from scipy.linalg import cholesky, solve_triangular
from scipy.optimize import least_squares

from . import audit
from .statistical_model import efficient_information, intercept_design, sparse_slant_feasible_set


@dataclass(frozen=True)
class ObservationDesign:
    mean_dbm: np.ndarray
    position: np.ndarray
    velocity: np.ndarray
    calibration: np.ndarray
    intercepts: np.ndarray
    shared_by_epoch: np.ndarray
    free_packet_effects: np.ndarray


def position_velocity_jacobians(xy_at_packet, anchors_xyz, target_z, slope_db_per_decade,
                               elapsed_s, beacon_ids, intercept_dbm=0.0, *, beacon_order=None):
    """Differentiate the log-distance mean for common position and velocity shifts.

    A signed slope b is used, with h = alpha + b log10(d / 1 m). Under the CV
    parametrization x(t_j) = p + elapsed_j*v, dx/dp = I and dx/dv = elapsed_j*I.
    Calibration columns are ordered beacon intercepts then the signed slope.
    """
    anchors = np.asarray(anchors_xyz, dtype=float)
    t = np.asarray(elapsed_s, dtype=float)
    xy = np.asarray(xy_at_packet, dtype=float)
    ids = tuple(beacon_ids)
    if (len(ids) == 0 or anchors.shape != (len(ids), 3) or t.shape != (len(ids),) or
            xy.shape not in ((2,), (len(ids), 2)) or not np.isfinite([target_z, slope_db_per_decade]).all() or
            slope_db_per_decade >= 0 or not all(np.isfinite(x).all() for x in (anchors, t, xy))):
        raise ValueError('Expected finite geometry, times and strictly negative propagation slope')
    offset = np.asarray(intercept_dbm, dtype=float)
    if offset.shape not in ((), (len(ids),)) or not np.isfinite(offset).all():
        raise ValueError('Expected a finite intercept or one intercept per packet')
    horizontal = xy - anchors[:, :2]
    d2 = np.square(horizontal).sum(axis=1) + np.square(target_z - anchors[:, 2])
    if not np.all(np.isfinite(d2) & (d2 > 0)):
        raise ValueError('Finite positive slant distance required')
    log_range = 0.5 * np.log10(d2)
    g = (slope_db_per_decade / log(10)) * horizontal / d2[:, None]
    observed_intercepts, _ = intercept_design(ids)
    if beacon_order is None:
        calibr_intercepts = observed_intercepts
    else:
        cols = {key: i for i, key in enumerate(beacon_order)}
        if len(cols) != len(beacon_order) or any(key not in cols for key in ids):
            raise ValueError('Calibration beacon order must list every observed beacon exactly once')
        calibr_intercepts = np.zeros((len(ids), len(cols)))
        calibr_intercepts[np.arange(len(ids)), [cols[key] for key in ids]] = 1.
    time_offsets, _ = intercept_design(t)
    return ObservationDesign(offset + slope_db_per_decade * log_range, g, t[:, None] * g,
                             np.column_stack((calibr_intercepts, log_range)), observed_intercepts,
                             time_offsets, np.eye(len(ids)))


def linearized_information(jacobian, nuisance, covariance):
    """Independent whitened Schur/projection result, excluding any target prior."""
    proof = efficient_information(jacobian, covariance, nuisance, rtol=1e-9)
    values = proof.eigenvalues
    return dict(rank=proof.rank, nuisance_rank=proof.nuisance_rank,
                eigenvalues=values.tolist(),
                condition_number=float(values[1] / values[0]) if proof.rank == 2 else None,
                conditional_rmse_floor=proof.rmse_floor_m)


def whitened_covariance_gram(components, covariance):
    """Gaussian covariance Fisher for a fixed mean and linear covariance weights."""
    kernels = np.asarray(components, dtype=float)
    cov = np.asarray(covariance, dtype=float)
    if (kernels.ndim != 3 or kernels.shape[1] == 0 or kernels.shape[1:] != cov.shape or
            not np.isfinite(kernels).all() or not np.isfinite(cov).all() or
            not np.allclose(kernels, kernels.transpose(0, 2, 1)) or not np.allclose(cov, cov.T)):
        raise ValueError('Covariance kernels and reference covariance must be finite and symmetric')
    l = cholesky(cov, lower=True, check_finite=False)
    vectors = []
    for kernel in kernels:
        left = solve_triangular(l, kernel, lower=True, check_finite=False)
        normalized = solve_triangular(l, left.T, lower=True, check_finite=False).T
        vectors.append(normalized.ravel())
    a = np.asarray(vectors)
    return 0.5 * a @ a.T


def _variance_summary(gram, labels):
    magnitude = np.sqrt(np.maximum(0., np.diag(gram)))
    denominators = np.outer(magnitude, magnitude)
    unit = np.divide(gram, denominators, out=np.zeros_like(gram), where=denominators > 0)
    values = np.linalg.eigvalsh(unit)
    tolerance = max(1e-9, 1e-9 * values[-1])
    rank = int(np.count_nonzero(values > tolerance))
    return dict(parameters=list(labels), rank=rank, normalized_fisher_eigenvalues=values.tolist(),
                normalized_fisher_condition_number=float(values[-1] / values[0]) if rank == len(labels) else None,
                fisher_diagonal=np.diag(gram).tolist())


def covariance_information(components, covariance, labels):
    return _variance_summary(whitened_covariance_gram(components, covariance), labels)


def _scenario_summary(values):
    conditioned = [row['condition_number'] for row in values if row['condition_number'] is not None]
    floors = [row['conditional_rmse_floor'] for row in values if row['conditional_rmse_floor'] is not None]
    return dict(windows=len(values), rank_counts={str(k): sum(row['rank'] == k for row in values) for k in range(3)},
                condition_number=audit.qs(conditioned), conditional_rmse_floor=audit.qs(floors))


def _geometry_rows(design, covariance):
    g, z = design.position, design.velocity
    shared, free = design.shared_by_epoch, design.intercepts
    return {
        'position_calibrated': linearized_information(g, None, covariance),
        'position_given_free_epoch_offsets': linearized_information(g, shared, covariance),
        'position_given_free_epoch_offsets_and_slope': linearized_information(
            g, np.column_stack((shared, design.calibration[:, -1])), covariance),
        'position_given_free_beacon_offsets': linearized_information(g, free, covariance),
        'position_given_free_beacon_epoch_offsets': linearized_information(g, design.free_packet_effects, covariance),
        'velocity_given_position': linearized_information(z, g, covariance),
        'velocity_given_position_and_free_epoch_offsets': linearized_information(
            z, np.column_stack((g, shared)), covariance),
        'velocity_given_position_and_free_epoch_offsets_plus_beacon_offsets': linearized_information(
            z, np.column_stack((g, shared, free)), covariance),
    }


def _kernel_blocks(times, ids, scale_s):
    gaps = np.abs(times[:, None] - times[None, :])
    same_epoch = gaps == 0
    same_beacon = np.equal.outer(ids, ids)
    ou = np.exp(-gaps / scale_s)
    return np.stack((np.eye(len(times)), same_epoch, same_epoch & same_beacon, same_beacon * ou, ou))


def audit_design(capture, model, uncertainty=None, *, grid=None, window_s=10.):
    """Use labeled raw development geometry only for evaluation-time rank diagnostics.

    Both fresh recording epochs and overlapping windows are mathematical probes.
    The latter do not imply permission to assimilate the same packet twice.
    """
    if (set(capture.TIMESTAMP.str[:10]) != {'2024-06-26'} or model['date'] != '2024-07-03' or
            not np.isfinite(window_s) or window_s <= 0):
        raise ValueError('Only June 26 reference geometry with frozen July 3 calibration is authorized')
    order = sorted(model['anchors_xyz_m'])
    cal = None if uncertainty is None else np.asarray(uncertainty['covariance_for_signed_slope'], dtype=float)
    if cal is not None:
        if cal.shape != (len(order) + 1,) * 2 or uncertainty['parameter_order'][:-1] != order:
            raise ValueError('Frozen calibration covariance and design order mismatch')
        cholesky(cal, lower=True)
    observations = {'fresh_epoch': defaultdict(lambda: defaultdict(list)),
                    'historical_window': defaultdict(lambda: defaultdict(list))}
    sparsity = defaultdict(lambda: defaultdict(int))
    kernel_gram = np.zeros((5, 5))
    pair_counts = defaultdict(int)
    ticks = defaultdict(list)
    if grid is not None:
        for row in grid:
            ticks[row['task']].append(row['t_s'])

    def check(kind, time, ids, xy, pos):
        count = len(set(ids))
        group = ('1-2' if count <= 2 else '3-5' if count <= 5 else '6+')
        design = position_velocity_jacobians(xy, pos, model['target_height_m'], model['slope_db_per_decade'],
                                             time - time[-1], ids, beacon_order=order)
        covariance = np.eye(len(time)) * model['sigma_r_db'] ** 2
        if cal is not None:
            covariance += design.calibration @ cal @ design.calibration.T
        entries = _geometry_rows(design, covariance)
        for level in ('all', group):
            sparsity[kind, level]['nonempty'] += 1
            sparsity[kind, level]['multiple_timestamps'] += int(time[0] != time[-1])
            for label, entry in entries.items():
                observations[kind][level][label].append(entry)

    for task, block in capture.groupby('task', sort=False):
        times = block.s.to_numpy(float)
        ids = block.MAC_ADDRESS.to_numpy(str)
        xy = block[audit.XY].to_numpy(float)
        anchors = np.array([model['anchors_xyz_m'][key] for key in ids], dtype=float)
        if np.any(np.diff(times) < 0):
            raise ValueError('Chronological task packets required')
        task_ticks = ticks[task] if grid is not None else audit.output_grid(times.astype(int))
        boundaries = np.r_[0, np.flatnonzero(np.diff(times)) + 1, len(times)]
        for left, right in zip(boundaries[:-1], boundaries[1:], strict=True):
            section = slice(left, right)
            check('fresh_epoch', times[section], ids[section], xy[section], anchors[section])
        for tick in task_ticks:
            start, end = np.searchsorted(times, [tick - window_s, tick], side='right')
            if end > start:
                section = slice(start, end)
                check('historical_window', times[section], ids[section], xy[section], anchors[section])
            else:
                sparsity['historical_window', 'all']['empty'] += 1
        components = _kernel_blocks(times, ids, 15.)
        identity, epoch, _, beacon_ou, shared_ou = components
        lower = np.tril(np.ones_like(identity, dtype=bool), k=-1)
        pair_counts['same_epoch_distinct_beacon'] += int(np.count_nonzero(lower & (epoch > 0)))
        pair_counts['same_beacon_positive_lag'] += int(np.count_nonzero(lower & np.equal.outer(ids, ids)))
        pair_counts['different_beacon_positive_lag'] += int(np.count_nonzero(
            lower & ~np.equal.outer(ids, ids) & (epoch == 0)))
        # Reference point for numerical conditioning, not a fitted or physical covariance claim.
        covariance = 25 * identity + 2.25 * epoch + 9 * beacon_ou
        if cal is not None:
            design = position_velocity_jacobians(xy, anchors, model['target_height_m'], model['slope_db_per_decade'],
                                                 times - times[0], ids, beacon_order=order)
            covariance += design.calibration @ cal @ design.calibration.T
        kernel_gram += whitened_covariance_gram(components, covariance)
    names = ('nugget', 'common_white_epoch', 'beacon_white_epoch', 'beacon_ou_tau15', 'common_ou_tau15')
    variants = {'white_alias': (0, 1, 2), 'white_epoch_with_beacon_ou': (0, 1, 3),
                'common_and_beacon_ou': (0, 3, 4)}
    matrices = {name: _variance_summary(kernel_gram[np.ix_(indices, indices)], [names[i] for i in indices])
                for name, indices in variants.items()}
    return dict(reference_only=True, packets=len(capture), tasks=int(capture.task.nunique()),
                windows={kind: {group: dict(sparsity[kind, group],
                                             information={name: _scenario_summary(items) for name, items in results.items()})
                                for group, results in groups.items()} for kind, groups in observations.items()},
                covariance_components=dict(pair_support=dict(pair_counts), variants=matrices,
                    reference='Fixed Gaussian covariance with nominal nugget 5 dB, shared epoch 1.5 dB, '
                              'beacon OU 3 dB at 15 seconds, optional frozen calibration covariance. '
                              'Ranks concern variance kernel weights, not per-packet latent recoverability.'))


def synthetic_checks(seed=20261203):
    """Separate synthetic sufficient conditions from impossibility witnesses."""
    rng = np.random.default_rng(seed)
    anchors = np.array([[-3., 0., 1.], [3., 0., 1.], [0., 4., 1.],
                        [0., -4., 1.], [4., 5., 2.], [-4., 5., 2.]])
    target_z, slope = 0.25, -20.
    drift = np.array([.12, -.08])
    centre = np.array([.4, 1.6])
    times = np.repeat([0., 1., 3., 7., 12.], len(anchors))
    ids = tuple('ABCDEF') * 5
    xyz = np.tile(anchors, (5, 1))

    def mean_from_vec(param):
        design = position_velocity_jacobians(param[:2] + times[:, None] * param[2:4],
                    xyz, target_z, slope, times, ids, -48.)
        mean = design.mean_dbm + design.shared_by_epoch @ param[4:]
        return mean, design

    expected = np.r_[centre, drift, [-2., .6, -.2, .25, 1.2]]
    truth, design = mean_from_vec(expected)
    noise_db = 0.02
    observed = truth + rng.normal(0., noise_db, size=len(truth))

    def jacobian(param):
        _, model = mean_from_vec(param)
        return np.column_stack((model.position, model.velocity, model.shared_by_epoch))

    fit = least_squares(lambda param: mean_from_vec(param)[0] - observed, np.zeros(len(expected)), jac=jacobian,
                        max_nfev=100, ftol=1e-12, xtol=1e-12, gtol=1e-12)
    position_error = float(np.linalg.norm(fit.x[:2] - expected[:2]))
    velocity_error = float(np.linalg.norm(fit.x[2:4] - expected[2:4]))
    offset_error = float(np.linalg.norm(fit.x[4:] - expected[4:]))
    cov = np.eye(len(times)) * noise_db ** 2
    motion = linearized_information(design.velocity, np.column_stack((design.position, design.shared_by_epoch)), cov)
    same = position_velocity_jacobians(centre, anchors, target_z, slope, np.full(len(anchors), 2.), 'ABCDEF')
    same_motion = linearized_information(same.velocity, same.position, np.eye(len(anchors)))
    free = linearized_information(design.position, design.free_packet_effects, cov)

    # Three known variance weights recovered independently of geometry position fitting.
    synthetic_times = np.repeat([0., 1.5, 4., 9.], 3)
    synthetic_ids = np.tile(list('ABC'), 4)
    full = _kernel_blocks(synthetic_times, synthetic_ids, 3.)
    components = full[[0, 1, 3]]
    true_variances = np.array([2., 1., 1.5])
    noise = np.einsum('k,kij->ij', true_variances, components)
    replicates = rng.multivariate_normal(np.zeros(len(synthetic_times)), noise, 4096)
    sample = replicates.T @ replicates / len(replicates)
    kernels = components.reshape(3, -1)
    estimate = np.linalg.lstsq(kernels.T, sample.ravel(), rcond=None)[0]
    var_rank = covariance_information(components, noise, ('nugget', 'common_white', 'beacon_ou'))
    aliased = covariance_information(full[[0, 1, 2]], noise, ('nugget', 'common_white', 'beacon_white'))
    one_per_time = _kernel_blocks(np.arange(4), np.array(list('AABC')), 3.)
    no_coincident = covariance_information(one_per_time[[0, 1]], np.eye(4), ('nugget', 'common_white'))

    mirrored_anchors = anchors[:2]
    mirror = centre * [1., -1.]
    ranges = np.linalg.norm(np.c_[np.tile(centre, (2, 1)), np.full(2, target_z)] - mirrored_anchors, axis=1)
    feasible = sparse_slant_feasible_set(mirrored_anchors, ranges, target_z)
    slopes = position_velocity_jacobians(centre, mirrored_anchors, target_z, slope, [0., 0.], 'AB')
    mirrored = position_velocity_jacobians(mirror, mirrored_anchors, target_z, slope, [0., 0.], 'AB')
    one = linearized_information(slopes.position[:1], None, np.eye(1))['rank']
    two_fixed = linearized_information(slopes.position, None, np.eye(2))['rank']
    two_free_shared = linearized_information(slopes.position, slopes.shared_by_epoch, np.eye(2))['rank']
    collinear = position_velocity_jacobians([.4, 0.], mirrored_anchors, target_z, slope, [0., 0.], 'AB')
    collinear_rank = linearized_information(collinear.position, None, np.eye(2))['rank']
    variance_error = float(np.max(np.abs(estimate - true_variances)))
    mirror_error = float(np.max(np.abs(slopes.mean_dbm - mirrored.mean_dbm)))
    checks = dict(single_epoch_velocity_not_identified=same_motion['rank'] == 0,
                  free_packet_effect_erases_position=free['rank'] == 0,
                  motion_recovery=bool(fit.success and motion['rank'] == 2 and position_error < .04 and
                                       velocity_error < .01 and offset_error < .1),
                  variance_recovery=bool(var_rank['rank'] == 3 and variance_error < .25),
                  white_aliases=aliased['rank'] == 2 and no_coincident['rank'] == 1,
                  sparse_geometry=one == 1 and two_fixed == 2 and two_free_shared == 1 and collinear_rank == 1,
                  global_reflection=bool(feasible.kind == 'two-points' and mirror_error == 0))
    return dict(seed=seed, checks=checks, motion_recovery=dict(iterations=int(fit.nfev),
        position_error_m=position_error, velocity_error_m_s=velocity_error, epoch_offset_l2_error_db=offset_error,
        true_parameters=expected.tolist(), recovered_parameters=fit.x.tolist(), effective_velocity_information=motion),
        variance_recovery=dict(independent_replicates=len(replicates), true_db2=true_variances.tolist(),
                               estimates_db2=estimate.tolist(), max_error_db2=variance_error, information=var_rank),
        exact_aliases=dict(single_epoch_velocity=same_motion, white_components=aliased,
                           common_white_without_coincidences=no_coincident),
        mirror=dict(points_xy=feasible.points_xy.tolist(), equal_mean_max_db=mirror_error, local_rank=two_fixed,
                    one_beacon_rank=one, common_unconstrained_two_beacon_rank=two_free_shared, on_axis_rank=collinear_rank))
