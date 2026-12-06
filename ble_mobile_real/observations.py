"""Shared causal BLE observations and slant-range adapters for frozen methods."""
from collections import defaultdict
from dataclasses import dataclass
from math import log

import numpy as np
from scipy.optimize import least_squares

from ble_mobile.adaptive.tracker import AdaptiveTracker, MAX_GAP, Ranges
from ble_mobile.tracker import Tracker, Update, WINDOW_CONFIGS
from robustloc.optimizer import Solution

from .audit import TARGET_Z, WIDTHS, output_grid, window_indices

METHODS = ("cauchy", "cv_coast", "hold_12s", "adaptive", "centre")
# Same fixed consumer policies as locate(), Ranges.from_window(), and replay().
WINDOW_SCALE_FLOOR = .05
ADAPTIVE_SCALE_FLOOR = 1.
HOLD_SECONDS = 12.


@dataclass(frozen=True)
class Packet:
    timestamp_s: int
    beacon_id: str
    rssi_dbm: float


@dataclass(frozen=True)
class BeaconReading:
    beacon_id: str
    median_rssi_dbm: float
    packets: int
    latest_s: int
    median_source_times_s: tuple[int, ...]
    median_effective_s: float
    latest_age_s: int
    median_age_s: float


@dataclass(frozen=True)
class Window:
    t: int
    readings: tuple[BeaconReading, ...]


@dataclass(frozen=True)
class SlantObservation:
    xyz: np.ndarray
    slant_range_m: np.ndarray
    scale_m: np.ndarray
    target_z: float = TARGET_Z

    def geometry(self, xy, zero_guard=1e-10):
        delta = xy - self.xyz[:, :2]
        height = self.target_z - self.xyz[:, 2]
        predicted = np.sqrt(np.square(delta).sum(axis=1) + height**2)
        # Frozen optimizer's zero-distance safeguard, relevant for the 2D regression.
        jacobian = delta / np.maximum(predicted, zero_guard)[:, None]
        return predicted, jacobian

    def adaptive_ranges(self):
        return SlantRanges(self.xyz[:, :2], self.slant_range_m,
                           np.maximum(ADAPTIVE_SCALE_FLOOR, self.scale_m), self)


@dataclass(frozen=True)
class SlantRanges(Ranges):
    observation: SlantObservation

    def linearize(self, point):
        predicted, jacobian = self.observation.geometry(point, zero_guard=.1)
        return jacobian, self.values - predicted


def causal_windows(packets, width):
    """Aggregate the exact phase-1 file-wide grid and open-left window."""
    if width not in WIDTHS:
        raise ValueError("Unsupported window width")
    times = np.array([packet.timestamp_s for packet in packets], dtype=int)
    if not len(times) or np.any(np.diff(times) < 0):
        raise ValueError("A capture must contain time-ordered packets")
    grid = output_grid(times)
    lo, hi = window_indices(times, grid, width)
    for t, left, right in zip(grid, lo, hi, strict=True):
        groups = defaultdict(list)
        for packet in packets[left:right]:
            groups[packet.beacon_id].append(packet)
        readings = []
        for beacon, group in sorted(groups.items()):
            # Order statistically by RSSI, break RSSI ties by arrival time.
            ordered = sorted(group, key=lambda packet: (packet.rssi_dbm, packet.timestamp_s))
            middle = len(ordered) // 2
            sources = ordered[middle:middle+1] if len(ordered) % 2 else ordered[middle-1:middle+1]
            median = sum(packet.rssi_dbm for packet in sources) / len(sources)
            source_times = tuple(packet.timestamp_s for packet in sources)
            effective = sum(source_times) / len(source_times)
            latest = group[-1].timestamp_s
            readings.append(BeaconReading(beacon, median, len(group), latest, source_times,
                                          effective, int(t)-latest, float(t)-effective))
        yield Window(int(t), tuple(readings))


def calibrate_window(window, anchor_xyz, model):
    ids = [reading.beacon_id for reading in window.readings]
    rss = np.array([reading.median_rssi_dbm for reading in window.readings])
    intercepts = np.array([model["intercepts_dbm"][key] for key in ids])
    slope = model["slope_db_per_decade"]
    values = np.power(10., (rss-intercepts)/slope)
    sigma = values * log(10.) * model["sigma_r_db"] / abs(slope)
    xyz = np.array([anchor_xyz[key] for key in ids], dtype=float).reshape(-1, 3)
    # A range below the vertical difference is retained in this representation.
    return SlantObservation(xyz, values, sigma)


def cauchy_window(obs):
    """Port the frozen two-pass Cauchy+MAD geometry without editing old code."""
    if len(obs.slant_range_m) < 3:
        return None, "insufficient-beacons"
    config = WINDOW_CONFIGS["cauchy"]
    if config != {"loss": "cauchy", "threshold": 1., "uncertainty": True,
                  "confidence": False, "multistart": False, "adaptive": True}:
        raise ValueError("Frozen Cauchy config no longer matches the geometry adapter")

    def solve(scale):
        weight = 1 / np.maximum(scale, WINDOW_SCALE_FLOOR)
        centre = np.average(obs.xyz[:, :2], axis=0, weights=weight**2)

        def residual(x):
            return (obs.geometry(x)[0] - obs.slant_range_m) * weight

        def jacobian(x):
            return obs.geometry(x)[1] * weight[:, None]

        try:
            res = least_squares(residual, centre, jac=jacobian, loss=config["loss"],
                                f_scale=config["threshold"], max_nfev=150)
            if res.success and np.isfinite(res.x).all():
                return Solution(res.x, True, str(res.message), int(res.nfev))
        except (ValueError, FloatingPointError, np.linalg.LinAlgError):
            pass
        return Solution(centre, False, "fallback")

    scale = np.maximum(WINDOW_SCALE_FLOOR, obs.scale_m)
    first = solve(scale)
    residual = (obs.geometry(first.position)[0] - obs.slant_range_m) / scale
    mad = 1.4826 * np.median(np.abs(residual - np.median(residual)))
    final = solve(scale * max(1., float(mad)))
    return (final.position, "window") if final.success else (None, "optimizer-failed")


class Hold12:
    def __init__(self):
        self.prior = self.last_fix = None

    def step(self, t, current):
        # Same assignment, ages and <=12 boundary as ble_mobile.evaluate.replay.
        if current is not None:
            self.prior, self.last_fix = current, t
        age = None if self.last_fix is None else t-self.last_fix
        held = self.prior if age is not None and age <= HOLD_SECONDS else None
        return Update(held, None, "held" if held is not None else "no-fix", age, None)


class Trackers:
    """One triplet of independent tracking states for a single replayed task."""
    def __init__(self, cv_config, adaptive_config, centre):
        self.cv = Tracker(cv_config)
        self.adaptive = AdaptiveTracker(adaptive_config, kalman=cv_config)
        self.hold = Hold12()
        self.centre = centre

    def step(self, t, observed):
        current, reason = cauchy_window(observed)
        baseline = Update(current, None, reason, 0. if current is not None else None, None)
        cv = self.cv.step(t, current)
        hold = self.hold.step(t, current)
        ranges = observed.adaptive_ranges()
        last = self.adaptive.last
        partial_attempt = (current is None and 0 < len(ranges.values) <= 2 and last is not None
                           and t-last.t <= MAX_GAP and self.adaptive.config["partial"])
        adaptive = self.adaptive.step(t, current, ranges)
        centre = Update(self.centre, None, "fixed-centre", None, None)
        return (dict(zip(METHODS, (baseline, cv, hold, adaptive, centre), strict=True)),
                self.adaptive.motion, partial_attempt)
