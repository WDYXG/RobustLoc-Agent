import numpy as np
import pytest
from scipy.special import logsumexp
from scipy.stats import multivariate_normal

from ble_mobile_real.joint_estimator import RSSIPacket
from ble_mobile_real.probability_likelihood import (
    NoiseParameters, ProbabilityObservation, ResidualBlock, _component_weights, _prepared,
    _task_covariance, covariance_signature, fit_covariance_blocks, held_out_scores,
)


def fixture(shared=True, temporal=True, robust=True, calibration=None):
    return ProbabilityObservation({'a': [0., 0., 2.], 'b': [4., 0., 3.]}, 1., {'a': -48., 'b': -55.},
                                  -20., np.zeros((3, 3)) if calibration is None else calibration,
                                  NoiseParameters(2., 3., 4., 10.), shared=shared, temporal=temporal,
                                  robust=robust)


def test_normalized_location_densities_and_exact_calibration_marginal():
    calibration = np.array([[.5, .2, -.1], [.2, .8, .15], [-.1, .15, .9]])
    probe = fixture(calibration=calibration)
    packets = (RSSIPacket('a', 100., 100., -62.), RSSIPacket('b', 100., 100., -70.))
    grid = np.array([[2., 0.], [2., 1.]])
    result = probe.evaluate(grid, packets)
    weights = _component_weights(2)
    clean = 16. / (1. + weights[-1] * 15.)
    for row, xy in enumerate(grid):
        delta = xy - probe.xyz[:, :2]
        ranges = np.sqrt(np.sum(delta ** 2, axis=1) + (probe.xyz[:, -1] - 1.) ** 2)
        design = np.column_stack((np.eye(2), np.log10(ranges)))
        covariance = design @ calibration @ design.T + 9. * np.eye(2) + 4.
        means = np.array([-48., -55.]) - 20. * np.log10(ranges)
        expectation = []
        for w, added in zip(weights, ([0., 0.], [15 * clean, 0.], [0., 15 * clean]), strict=True):
            expectation.append(np.log(w) + multivariate_normal.logpdf([-62., -70.], means,
                               covariance + np.diag(clean + np.asarray(added))))
        np.testing.assert_allclose(result.log_density[row], logsumexp(expectation))
        np.testing.assert_allclose(result.conditional_covariance[row], covariance + 16. * np.eye(2))
        np.testing.assert_allclose(result.component_probability[row].sum(), 1.)
    controls = fixture(shared=False, calibration=calibration).evaluate(grid, packets)
    delta = result.conditional_covariance - controls.conditional_covariance
    np.testing.assert_allclose(delta, [[[0., 4.], [4., 0.]]] * len(grid))


def test_ou_filter_hand_update_and_once_only():
    probe = fixture(shared=False, robust=False)
    packets = (RSSIPacket('a', 100., 100., -52.),)
    grid = np.array([[0., 0.]])  # Frozen prediction -48 dBm, innovation -4 dB.
    observation = probe.evaluate(grid, packets)
    probe.update(packets, grid, [1.], observation)
    with pytest.raises(ValueError, match='once'):
        probe.evaluate(grid, packets)
    more = (RSSIPacket('a', 110., 111., -52.),)
    result = probe.evaluate(grid, more)
    # Gaussian Kalman scalar conditioning then exact OU prediction.
    rho = np.exp(-1.)
    noise_var = 4. + 16.
    np.testing.assert_allclose(result.conditional_mean[0, 0], -48. + rho * 9. / (9. + noise_var) * -4.)
    expected_p = rho ** 2 * (9. - 81. / (9. + noise_var)) + (1. - rho ** 2) * 9.
    np.testing.assert_allclose(result.conditional_covariance[0, 0, 0], expected_p + noise_var)


def test_covariance_signature_requires_both_pair_types_and_recovers_synthetic_components():
    rng = np.random.default_rng(38103)
    parameters = NoiseParameters(2.6, 3.5, 2.2, 19.)
    blocks = []
    n = 144
    for task in range(1, 10):
        times = np.repeat(np.cumsum(rng.integers(3, 13, size=n // 4)), 4)
        b = np.tile(np.arange(4), n // 4)
        template = ResidualBlock(task, times, b, np.zeros(n), np.zeros((n, n)))
        factor = np.linalg.cholesky(_task_covariance(_prepared(template), parameters))
        blocks.append(ResidualBlock(task, times, b, factor @ rng.normal(size=n), np.zeros((n, n))))
    fitted, receipt = fit_covariance_blocks(blocks[:-1])
    assert receipt['converged_starts'] > 0
    assert covariance_signature(blocks[:-1], fitted)['rank'] == 4
    for name in ('shared_sd_db', 'process_sd_db', 'nugget_sd_db', 'time_scale_s'):
        assert getattr(fitted, name) == pytest.approx(getattr(parameters, name), rel=.45)
    scores = held_out_scores(blocks[-1], fitted)
    assert scores['shared-ou']['mean_log_density'] > scores['iid']['mean_log_density']
    single = ResidualBlock(1, np.arange(8), np.zeros(8), np.zeros(8), np.zeros((8, 8)))
    audit = covariance_signature([single], parameters)
    assert audit['simultaneous_cross_beacon_pairs'] == 0 and audit['rank'] < 4
