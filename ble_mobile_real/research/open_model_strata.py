"""Fixed development-only strata for the open-model verifier."""
from collections import defaultdict
import gzip
import json
from math import hypot

from v5.researcher.io import read
from .data import LOCK, STAGE2
from .verifier import aggregate, paired_positions


GEOMETRY_CUTOFF = 0.20
STOP_SPEED_M_S = 0.10
LOW_SPEED_M_S = 0.60
DEFINITIONS = {
    'geometry-narrow': 'At least 3 common-window beacons; XY beacon covariance eigenvalue ratio <= 0.20.',
    'geometry-spread': 'At least 3 common-window beacons; XY beacon covariance eigenvalue ratio > 0.20.',
    'motion-still': 'Retrospective reference speed < 0.10 m/s.',
    'motion-low': 'Retrospective reference speed >= 0.10 and < 0.60 m/s.',
    'motion-faster': 'Retrospective reference speed >= 0.60 m/s.',
}


def beacon_ratio(points):
    x = sum(p[0] for p in points) / len(points)
    y = sum(p[1] for p in points) / len(points)
    xx = sum((p[0] - x) ** 2 for p in points)
    yy = sum((p[1] - y) ** 2 for p in points)
    xy = sum((p[0] - x) * (p[1] - y) for p in points)
    gap = hypot(xx - yy, 2 * xy)
    total = xx + yy + gap
    return max(0., (xx + yy - gap) / total) if total else 0.


def subsets(grid):
    anchors = read(STAGE2 / 'calibration.json')['anchors_xyz_m']
    results = {key: [] for key in DEFINITIONS}
    with gzip.open(STAGE2 / 'predictions.jsonl.gz', 'rt', encoding='utf-8') as stream:
        observations = (row for line in stream if (row := json.loads(line))['width_s'] == LOCK['window_s'])
        for index, (expected, row) in enumerate(zip(grid, observations, strict=True)):
            if ((expected['task'], expected['t_s'], expected['truth'], expected['beacon_count']) !=
                    (row['task'], row['t_s'], row['truth_xy_m'], row['beacon_count'])):
                raise ValueError('Strata must use exactly the predeclared development scoring grid')
            if expected['truth'] is None:
                continue
            if row['beacon_count'] >= 3:
                points = [anchors[beacon['beacon_id']] for beacon in row['observations']]
                geometry = 'geometry-narrow' if beacon_ratio(points) <= GEOMETRY_CUTOFF else 'geometry-spread'
                results[geometry].append(index)
            speed = row['truth_speed_m_s']
            if speed is not None:
                motion = ('motion-still' if speed < STOP_SPEED_M_S else
                          'motion-low' if speed < LOW_SPEED_M_S else 'motion-faster')
                results[motion].append(index)
    return results


def slice_metrics(grid, positions, indexes):
    if not indexes:
        return None
    values = aggregate([grid[i] for i in indexes], [positions[i] for i in indexes])
    return {name: value for name, value in values.items() if name != 'per_task'}


def summaries(grid, positions, groups):
    stats = {}
    for name, indexes in groups.items():
        stats[name] = dict(definition=DEFINITIONS[name], scoreable_ticks=len(indexes),
            tasks=len({grid[i]['task'] for i in indexes}),
            metrics={model: slice_metrics(grid, points, indexes) for model, points in positions.items()})
    return stats


def challenge_result(proposal, grid, predictions, reference, indexes):
    check = proposal['hypothesis_check']
    name = check['metric']
    candidate = slice_metrics(grid, paired_positions(grid, predictions), indexes)
    baseline = slice_metrics(grid, reference, indexes)
    actual = candidate[name] if candidate else None
    expected = baseline[name] if baseline else None
    gain = None if actual is None or expected is None else (
        actual - expected if check['direction'] == 'increase' else expected - actual)
    return dict(check=check, candidate=actual, baseline=expected, directional_gain=gain,
                scoreable_ticks=len(indexes),
                status='unresolved' if gain is None else 'supported' if gain > 0 else 'not-supported')
