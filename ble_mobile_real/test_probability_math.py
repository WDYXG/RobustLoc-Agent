import numpy as np

from ble_mobile_real.probability_math import (
    covariance_information,
    linearized_information,
    position_velocity_jacobians,
    synthetic_checks,
    whitened_covariance_gram,
)


def test_all_signed_mean_jacobians_by_central_differences():
    anchors = np.array([[3, 4, 1], [5, -3, 2], [3, 4, 1], [-2, 5, 1.]])
    times = np.array([-3., -3., 0., 2.])
    ids = 'ABAC'
    row = np.array([0, 1, 0, 2])
    epoch = np.array([0, 0, 1, 2])

    def mean(theta):
        x = theta[:2] + times[:, None] * theta[2:4]
        d = np.sqrt(np.sum((x - anchors[:, :2]) ** 2, axis=1) + (anchors[:, 2] - .3) ** 2)
        return theta[4:7][row] + theta[7] * np.log10(d) + theta[8:11][epoch] + theta[11:]

    theta = np.array([.2, .5, -.2, .3, -42., -43., -45., -20., .5, .2, -.2, 0., .1, .1, .2])
    x = theta[:2] + times[:, None] * theta[2:4]
    design = position_velocity_jacobians(x, anchors, .3, theta[7], times, ids, theta[4:7][row])
    jac = np.column_stack((design.position, design.velocity, design.calibration,
                           design.shared_by_epoch, design.free_packet_effects))
    offsets = np.eye(len(theta)) * 1e-5
    expected = np.column_stack([(mean(theta + offset) - mean(theta - offset)) / 2e-5 for offset in offsets])
    assert np.allclose(jac, expected, rtol=1e-7, atol=1e-8)
    assert np.allclose(design.intercepts.sum(axis=1), design.shared_by_epoch.sum(axis=1))


def test_profile_equals_schur_complement_with_correlated_noise():
    pos = np.array([[1., 0.], [1., 1.], [0., 2.], [2., -1.]])
    nuisance = np.ones((len(pos), 1))
    cov = np.diag([2., 1., 3., 2.]) + .4 * np.ones((len(pos), len(pos)))
    design = np.column_stack((pos, nuisance))
    information = design.T @ np.linalg.solve(cov, design)
    schur = information[:2, :2] - information[:2, 2:] @ np.linalg.solve(information[2:, 2:], information[2:, :2])
    assert np.allclose(linearized_information(pos, nuisance, cov)['eigenvalues'], np.linalg.eigvalsh(schur))


def test_covariance_fisher_matches_trace_and_detects_aliases():
    identity = np.eye(3)
    common = np.ones((3, 3))
    cov = 3 * identity + 2 * common
    components = [identity, common, identity]
    whitened = [np.linalg.solve(cov, a) for a in components]
    exact = [[.5 * np.trace(a @ b) for b in whitened] for a in whitened]
    assert np.allclose(whitened_covariance_gram(components, cov), exact)
    info = covariance_information(components, cov, ('measurement', 'common-epoch', 'per-packet-effect'))
    assert info['rank'] == 2 and info['normalized_fisher_condition_number'] is None


def test_seeded_recovery_and_exact_counterexamples():
    result = synthetic_checks()
    assert all(result['checks'].values()), result
    assert result['mirror']['equal_mean_max_db'] == 0
    assert result['mirror']['local_rank'] == 2
