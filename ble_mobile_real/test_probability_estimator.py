from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

from ble_mobile_real.joint_estimator import RSSIPacket
from ble_mobile_real.probability_estimator import ProbabilityLocator, ProbabilityOptions, PositionGrid


class GaussianRangeFixture:
    """Independent narrow Gaussian noise on a known calibrated RSSI curve."""

    def __init__(self, anchors, sd_db=.16):
        self.anchors = anchors
        self.sd_db = sd_db
        self.updates = []

    def rss(self, xy, key):
        anchor = np.asarray(self.anchors[key])
        d2 = np.sum((np.asarray(xy) - anchor[:2])**2, axis=-1) + anchor[2]**2
        return -50. - 10. * np.log10(d2)

    def evaluate(self, points, packets):
        mean = np.column_stack([self.rss(points, p.beacon_id) for p in packets])
        variance = self.sd_db**2
        residual = np.array([p.rssi_dbm for p in packets]) - mean
        return SimpleNamespace(log_density=-.5 * (np.sum(residual**2 / variance, axis=1)
                                                    + len(packets) * np.log(2 * np.pi * variance)),
                               conditional_mean=mean, conditional_covariance=np.broadcast_to(
                                   np.eye(len(packets)) * variance, (len(points), len(packets), len(packets))))

    def update(self, packets, points, posterior, evaluation):
        assert posterior.sum() == pytest.approx(1.) and np.all(posterior >= 0)
        self.updates.extend(packets)

    def packet(self, beacon_id, time, xy, available=None):
        return RSSIPacket(beacon_id, time, time if available is None else available, self.rss(xy, beacon_id))


OPTIONS = ProbabilityOptions(grid_step_m=.5, margin_m=4.)
ANCHORS = {'a': (-4., 0., 1.), 'b': (4., 0., 1.), 'c': (0., 4., 1.), 'd': (0., -4., 1.)}


def test_mirror_hypotheses_are_preserved_until_informative_packet():
    model = GaussianRangeFixture(ANCHORS)
    locator = ProbabilityLocator(ANCHORS, model, OPTIONS)
    xy = (.25, 2.25)
    tick = 5.
    symmetric = tuple(model.packet(key, tick, xy) for key in ('a', 'b'))
    first = locator.step(tick, symmetric)
    assert len(first.modes) == 2
    assert first.modes[0].probability == pytest.approx(first.modes[1].probability)
    assert locator.grid.contains(first.region_bits, xy)
    assert locator.grid.contains(first.region_bits, (xy[0], -xy[1]))
    next_packet = model.packet('c', 10., xy)
    second = locator.step(10., (*symmetric, next_packet))
    assert len(model.updates) == 3
    assert second.packets == 1 and second.window_packets == 3
    assert second.position == pytest.approx(xy)
    assert locator.grid.contains(second.region_bits, xy)
    assert not locator.grid.contains(second.region_bits, (xy[0], -xy[1]))


def test_future_delivery_and_overlapping_packets_are_not_looked_ahead_or_reused():
    xy = (.25, 2.25)
    model = GaussianRangeFixture(ANCHORS)
    locator = ProbabilityLocator(ANCHORS, model, OPTIONS)
    other = ProbabilityLocator(ANCHORS, GaussianRangeFixture(ANCHORS), OPTIONS)
    first = model.packet('a', 5., xy)
    delayed = model.packet('c', 4., xy, available=6.)
    delayed_same_epoch = model.packet('d', 5., xy, available=6.)
    future = model.packet('b', 7., xy)
    early = locator.step(5., (first, delayed, future, first))
    assert early == other.step(5., (first,))
    later = locator.step(10., (first, delayed, delayed_same_epoch, future))
    assert later.late_packets == 2 and later.window_packets == 4
    assert model.updates == [first, future]
    assert later.prediction_count == 1 and later.innovations[0].measurement_s == 7.


def test_uniform_reflecting_random_walk_conserves_mass_and_edge_symmetry():
    model = GaussianRangeFixture(ANCHORS, sd_db=20.)
    locator = ProbabilityLocator(ANCHORS, model, OPTIONS)
    locator.probabilities, locator.state_time = locator.prior.copy(), 4.
    out = locator._predict(24.)
    assert out.sum() == pytest.approx(1.)
    assert out == pytest.approx(locator.prior)


def test_no_motion_control_does_not_propagate_observation_after_its_tick():
    model = GaussianRangeFixture(ANCHORS)
    locator = ProbabilityLocator(ANCHORS, model, replace(OPTIONS, motion=False))
    packet = model.packet('a', 5., (.25, 2.25))
    first = locator.step(5., (packet,))
    assert first.position is not None
    missing = locator.step(10., (packet,))
    assert missing.position is None and missing.log_predictive_density is None
    assert missing.reason == 'no-fresh-packet-independent'


def test_cell_region_roundtrip_does_not_clip_outside_points_onto_boundary():
    grid = PositionGrid((0., 0.), (2, 3), .5)
    selected = np.r_[True, False, False, True, True, False]
    bits = np.packbits(selected).tobytes().hex()
    assert [grid.contains(bits, p) for p in grid.points] == list(selected)
    assert not grid.contains(bits, (-.01, .1))
    assert not grid.contains(bits, (1.5, .2))
