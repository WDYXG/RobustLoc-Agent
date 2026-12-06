"""Local calculations for known-height Gaussian log-RSSI models.

The information calculation is a fixed-covariance, mean-model diagnostic. A
finite bound presumes the usual local regularity and unbiasedness conditions.
Neither numerical rank nor the bound establishes global identifiability.
"""

from dataclasses import dataclass
from math import log, pi

import numpy as np
from scipy.linalg import cholesky, solve_triangular


@dataclass(frozen=True)
class RSSILinearization:
    mean_dbm: np.ndarray
    jacobian_xy: np.ndarray
    jacobian_path_loss: np.ndarray
    jacobian_offset: np.ndarray


def log_rssi_and_jacobian(xy, anchors_xyz, target_z, intercept_dbm, path_loss_index,
                          *, reference_distance_m=1.0):
    """Return means and derivatives for r = A - 10 n log10(d/d0).

    Height, anchor locations and reference distance are fixed. The last
    Jacobian is for a common additive dB offset. Use ``intercept_design``
    for unrestricted per-beacon intercept derivatives. A coincident slant
    distance is outside the differentiable model domain.
    """
    xy = np.asarray(xy, dtype=float)
    anchors = np.asarray(anchors_xyz, dtype=float)
    intercept = np.asarray(intercept_dbm, dtype=float)
    if (xy.shape != (2,) or anchors.ndim != 2 or anchors.shape[1] != 3 or not len(anchors)
            or intercept.shape not in ((), (len(anchors),))):
        raise ValueError('Expected horizontal XY, nonempty XYZ anchors, and scalar or row intercepts')
    if not (np.isfinite(xy).all() and np.isfinite(anchors).all() and np.isfinite(intercept).all()
            and np.isfinite([target_z, path_loss_index, reference_distance_m]).all()):
        raise ValueError('Coordinates and propagation parameters must be finite')
    if path_loss_index <= 0 or reference_distance_m <= 0:
        raise ValueError('Path-loss index and reference distance must be positive')

    horizontal = xy - anchors[:, :2]
    distance = np.hypot(np.hypot(horizontal[:, 0], horizontal[:, 1]), target_z - anchors[:, 2])
    if np.any(distance <= 0) or not np.isfinite(distance).all():
        raise ValueError('Slant distances must be finite and positive')
    log_range = np.log10(distance) - np.log10(reference_distance_m)
    return RSSILinearization(
        mean_dbm=intercept - 10 * path_loss_index * log_range,
        jacobian_xy=(-10 * path_loss_index / log(10)) * (horizontal / distance[:, None]) / distance[:, None],
        jacobian_path_loss=(-10 * log_range)[:, None],
        jacobian_offset=np.ones((len(distance), 1)),
    )


def intercept_design(beacon_ids):
    """Return the unrestricted per-beacon intercept Jacobian and its column labels."""
    ids = tuple(beacon_ids)
    if not ids:
        raise ValueError('At least one beacon observation is required')
    labels = tuple(sorted(set(ids)))
    columns = {label: index for index, label in enumerate(labels)}
    design = np.zeros((len(ids), len(labels)))
    design[np.arange(len(ids)), [columns[label] for label in ids]] = 1.
    return design, labels


def _covariance_factor(covariance, size):
    covariance = np.asarray(covariance, dtype=float)
    if covariance.shape != (size, size) or not np.isfinite(covariance).all():
        raise ValueError('Covariance must be finite and square on the observation space')
    if not np.allclose(covariance, covariance.T, rtol=1e-12, atol=0.):
        raise ValueError('Covariance must be symmetric')
    try:
        return cholesky(covariance, lower=True, check_finite=False)
    except np.linalg.LinAlgError as exc:
        raise ValueError('Covariance must be positive definite') from exc


def gaussian_nll(residual_db, covariance, *, include_constant=True):
    """Evaluate the Gaussian negative log likelihood using a Cholesky factor."""
    residual = np.asarray(residual_db, dtype=float)
    if residual.ndim != 1 or not len(residual) or not np.isfinite(residual).all():
        raise ValueError('Residuals must be a nonempty finite vector')
    factor = _covariance_factor(covariance, len(residual))
    whitened = solve_triangular(factor, residual, lower=True, check_finite=False)
    value = .5 * np.dot(whitened, whitened) + np.log(np.diag(factor)).sum()
    if include_constant:
        value += .5 * len(residual) * log(2 * pi)
    return float(value)


def irregular_exponential_covariance(times_s, *, process_sd_db, correlation_time_s, nugget_sd_db):
    """Exponential covariance plus independent nugget for one residual process.

    Actual time gaps are used, and duplicate timestamps are allowed. Separate
    beacon processes need separately modeled blocks or cross-covariances.
    """
    times = np.asarray(times_s, dtype=float)
    if times.ndim != 1 or not len(times) or not np.isfinite(times).all():
        raise ValueError('Timestamps must be a nonempty finite vector')
    if (not np.isfinite([process_sd_db, correlation_time_s, nugget_sd_db]).all()
            or process_sd_db < 0 or correlation_time_s <= 0 or nugget_sd_db <= 0):
        raise ValueError('Require nonnegative process scale, positive correlation time and positive nugget')
    gaps = np.abs(times[:, None] - times[None, :])
    covariance = process_sd_db**2 * np.exp(-gaps / correlation_time_s)
    covariance.flat[::len(times) + 1] += nugget_sd_db**2
    return covariance


@dataclass(frozen=True)
class InformationResult:
    information: np.ndarray
    rank: int
    nuisance_rank: int
    eigenvalues: np.ndarray
    rank_threshold: float
    covariance_bound: np.ndarray | None
    rmse_floor_m: float | None


def efficient_information(position_jacobian, covariance, nuisance_jacobian=None, *, rtol=None):
    """Profile nuisance directions from the whitened mean Jacobian.

    The projection remains meaningful for a rank-deficient nuisance block.
    The bound is omitted if the profiled position derivative lacks numerical
    rank two. Rank tolerance is relative to the unprofiled whitened position
    derivative, avoiding apparent information created by projection roundoff.
    """
    position = np.asarray(position_jacobian, dtype=float)
    if position.ndim != 2 or position.shape[1] != 2 or not len(position) or not np.isfinite(position).all():
        raise ValueError('Position Jacobian must be nonempty and finite with two columns')
    nuisance = (np.empty((len(position), 0)) if nuisance_jacobian is None else
                np.asarray(nuisance_jacobian, dtype=float))
    if nuisance.ndim != 2 or len(nuisance) != len(position) or not np.isfinite(nuisance).all():
        raise ValueError('Nuisance Jacobian must be finite on the same observation rows')
    if rtol is None:
        rtol = np.finfo(float).eps * max(len(position), 2 + nuisance.shape[1])
    if not np.isfinite(rtol) or not 0 < rtol < 1:
        raise ValueError('Relative rank tolerance must lie strictly between zero and one')

    factor = _covariance_factor(covariance, len(position))
    whitened = solve_triangular(factor, position, lower=True, check_finite=False)
    reference_scale = np.linalg.svd(whitened, compute_uv=False)[0]
    threshold = float(rtol * reference_scale)
    nuisance_rank = 0
    effective = whitened
    if nuisance.shape[1]:
        nuisance_whitened = solve_triangular(factor, nuisance, lower=True, check_finite=False)
        basis, nuisance_values, _ = np.linalg.svd(nuisance_whitened, full_matrices=False)
        nuisance_rank = int(np.count_nonzero(nuisance_values > rtol * nuisance_values[0]))
        if nuisance_rank == len(position):
            effective = np.zeros_like(whitened)
        elif nuisance_rank:
            directions = basis[:, :nuisance_rank]
            effective = whitened - directions @ (directions.T @ whitened)

    _, singular, vh = np.linalg.svd(effective, full_matrices=False)
    rank = min(len(position) - nuisance_rank, int(np.count_nonzero(singular > threshold)))
    eigenvalues = np.sort(np.pad(singular ** 2, (0, 2 - len(singular))))
    bound = (vh.T / singular**2) @ vh if rank == 2 else None
    rmse = None if bound is None else float(np.sqrt(np.trace(bound)))
    return InformationResult(effective.T @ effective, rank, nuisance_rank, eigenvalues, threshold, bound, rmse)


@dataclass(frozen=True)
class SparseSlantSet:
    kind: str
    points_xy: np.ndarray
    circle_centre_xy: np.ndarray | None = None
    circle_radius_m: float | None = None


def sparse_slant_feasible_set(anchors_xyz, slant_ranges_m, target_z, *, atol_m=1e-10):
    """Classify one/two exact slant constraints as empty, point, two-points or circle.

    The domain is the full XY plane at a known height, with fixed anchor
    coordinates and already calibrated exact ranges. A tolerance is used for
    numerical boundary comparisons. A tangency may be unique yet singular.
    """
    anchors = np.asarray(anchors_xyz, dtype=float)
    ranges = np.asarray(slant_ranges_m, dtype=float)
    if anchors.shape not in ((1, 3), (2, 3)) or ranges.shape != (len(anchors),):
        raise ValueError('One or two XYZ anchors and their slant ranges are required')
    if (not np.isfinite([target_z, atol_m]).all() or atol_m < 0 or not np.isfinite(anchors).all()
            or not np.isfinite(ranges).all() or np.any(ranges < 0)):
        raise ValueError('Require finite geometry and nonnegative ranges and tolerance')
    vertical = np.abs(target_z - anchors[:, 2])
    empty = SparseSlantSet('empty', np.empty((0, 2)))
    if np.any(ranges + atol_m < vertical):
        return empty
    radius = np.sqrt(np.maximum(0., (ranges - vertical) * (ranges + vertical)))
    first = anchors[0, :2]
    one_circle = (SparseSlantSet('point', first[None, :]) if radius[0] <= atol_m else
                  SparseSlantSet('circle', np.empty((0, 2)), first, float(radius[0])))
    if len(anchors) == 1:
        return one_circle

    displacement = anchors[1, :2] - first
    separation = float(np.hypot(*displacement))
    difference = abs(radius[0] - radius[1])
    combined = radius.sum()
    if separation <= atol_m:
        return one_circle if difference <= atol_m else empty
    if separation > combined + atol_m or separation < difference - atol_m:
        return empty
    unit = displacement / separation
    along = .5 * (separation + (radius[0] - radius[1]) * combined / separation)
    midpoint = first + along * unit
    if min(combined - separation, separation - difference) <= atol_m:
        return SparseSlantSet('point', midpoint[None, :])
    transverse = np.sqrt(max(0., (radius[0] - along) * (radius[0] + along)))
    shift = transverse * np.array([-unit[1], unit[0]])
    return SparseSlantSet('two-points', np.stack((midpoint + shift, midpoint - shift)))
