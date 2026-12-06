"""Development-only provider and separation of prediction and scoring data."""
from collections import Counter
from dataclasses import dataclass
import gzip
import json
from math import isclose
from pathlib import Path

from v5.researcher.io import check_hashes, file_hash, read
from .. import audit, development as phase2
from ..observations import Packet
from .verifier import baseline_metrics


HERE = Path(__file__).resolve().parent
STAGE2 = HERE.parent / 'runs/development-001'
LOCK = read(HERE / 'LOCK.json')
INPUTS = ('packet_updates', 'window_ranges', 'current_fix', 'frozen_parent', 'calibration')


@dataclass
class Development:
    setup: dict
    tasks: tuple
    grid: list
    controls: dict
    control_positions: dict
    historical_metrics: dict
    evidence: dict
    provenance: dict


def development_failures(rows):
    """Deterministically retain one example per task and failure type from phase 2."""
    examples = {}
    for row in rows:
        if row['truth_xy_m'] is None:
            continue
        adaptive, hold = (row['estimates'][m] for m in ('adaptive', 'hold_12s'))
        a, h = adaptive['error_m'], hold['error_m']
        if a is not None and a <= 5 and h is not None and h <= 5:
            continue
        if a is None or h is None:
            kind = 'no-output'
        elif a <= 5:
            kind = 'hold-misses-5m'
        elif h <= 5:
            kind = 'adaptive-misses-5m'
        else:
            kind = 'both-miss-5m'
        key = row['task'], kind
        example = dict(task=row['task'], kind=kind, tick_s=row['t_s'], beacons=row['beacon_count'],
                       rssi_age_s=[o['median_age_s'] for o in row['observations']],
                       adaptive_state=row['motion'], adaptive_action=adaptive['reason'],
                       adaptive_error_m=a, hold_error_m=h, reference_speed_m_s=row['truth_speed_m_s'])
        examples.setdefault(key, example)
    return list(examples.values())


def predictor_tasks(packets, rows, window_s):
    """Only current/past packets are released. Each task starts with common-window warm-up."""
    task = None
    cursor = 0
    tick_groups = []
    for row in rows:
        t = row['t_s']
        if task != row['task']:
            task, start = row['task'], t
            tick_groups.append((task, []))
            while cursor < len(packets) and packets[cursor].timestamp_s <= t - window_s:
                cursor += 1
            # File-level windows can include previous-task packets. Replay the
            # warm-up interval even if the prior process already received it.
            while cursor and packets[cursor - 1].timestamp_s > t - window_s:
                cursor -= 1
        updates = []
        while cursor < len(packets) and packets[cursor].timestamp_s <= t:
            packet = packets[cursor]
            s = packet.timestamp_s - start
            updates.append(dict(recorded_s=s, available_s=s, beacon_id=packet.beacon_id,
                                rssi_dbm=packet.rssi_dbm))
            cursor += 1
        observed = [dict(beacon_id=o['beacon_id'], packets=o['packets'],
                         median_rssi_dbm=o['median_rssi_dbm'], latest_age_s=o['latest_age_s'],
                         median_age_s=o['median_age_s'], slant_range_m=o['slant_range_m'],
                         scale_m=o['scale_m']) for o in row['observations']]
        control = {name: {key: row['estimates'][name][key]
                          for key in ('position', 'reason', 'age_s', 'position_sd')}
                   for name in LOCK['controls'] if name != 'centre'}
        tick_groups[-1][1].append(dict(t_s=t, elapsed_s=t - start, packet_updates=updates,
                                      window_ranges=observed, current_fix=control['cauchy'],
                                      control=control))
    return tuple(tick_groups)


def load_development(repo):
    """Prepared only by the trusted controller after the runtime preflight (Task B)."""
    manifest_path = STAGE2 / 'manifest.json'
    if file_hash(manifest_path) != LOCK['phase2_manifest_sha256']:
        raise ValueError('Frozen stage-2 manifest changed')
    manifest = read(manifest_path)
    check_hashes(manifest['reference_sha256_by_path'])
    for name, digest in manifest['output_sha256'].items():
        if file_hash(STAGE2 / name) != digest:
            raise ValueError(f'Frozen stage-2 artifact changed: {name}')
    expected = {split: LOCK['dates'][split] for split in ('calibration', 'development')}
    if phase2.PHASE2_DATES != expected or audit.COMMIT != manifest['dataset_commit']:
        raise ValueError('Development loader exceeds the locked data boundary')
    captures, anchors, inputs = phase2.load_phase2(repo, read(phase2.AUDIT_MANIFEST))
    model = read(STAGE2 / 'calibration.json')
    if (inputs != manifest['inputs'] or model['date'] != expected['calibration'] or
            model['diagnostics']['packets'] != LOCK['calibration_packets'] or
            len(captures['calibration']) != LOCK['calibration_packets'] or
            model['anchors_xyz_m'] != anchors):
        raise ValueError('Input or frozen calibration provenance mismatch')
    capture = captures['development']
    packets = tuple(Packet(int(t), str(beacon), float(rss)) for t, beacon, rss in
                    capture[['s', 'MAC_ADDRESS', 'RSSI']].itertuples(index=False, name=None))
    by_date = phase2.task_episodes(capture)
    cv, adaptive = phase2.frozen_configs()
    width = LOCK['window_s']
    replay = list(phase2.replay(packets, by_date, anchors, model, width, cv, adaptive))
    phase2.attach_scores(replay, capture)
    with gzip.open(STAGE2 / 'predictions.jsonl.gz', 'rt', encoding='utf-8') as stream:
        historical_rows = [row for line in stream if (row := json.loads(line))['width_s'] == width]
    if len(replay) != len(historical_rows) or any(row['date'] != expected['development']
                                                for row in historical_rows):
        raise ValueError('Frozen development grid mismatch')
    for actual, frozen in zip(replay, historical_rows, strict=True):
        for name in ('truth_xy_m', 't_s', 'task'):
            if actual[name] != frozen[name]:
                raise ValueError(f'Frozen development replay mismatch: {name}')
        # Histories round-trip through JSON, converting tuples to lists.
        if json.dumps(actual['observations'], sort_keys=True) != json.dumps(frozen['observations'], sort_keys=True):
            raise ValueError('Frozen development replay mismatch: observations')
        for method in LOCK['controls']:
            a, b = actual['estimates'][method], frozen['estimates'][method]
            if a['reason'] != b['reason'] or (a['position'] is None) != (b['position'] is None):
                raise ValueError(f'Frozen control action mismatch: {method}')
            if a['position'] is not None and any(not isclose(x, y, rel_tol=0, abs_tol=1e-8)
                                                  for x, y in zip(a['position'], b['position'], strict=True)):
                raise ValueError(f'Frozen control position mismatch: {method}')
    # Use the identical archived reference and control positions for the gate.
    grid = [dict(task=row['task'], t_s=row['t_s'], truth=row['truth_xy_m'],
                 beacon_count=row['beacon_count']) for row in historical_rows]
    positions = {name: [r['estimates'][name]['position'] for r in historical_rows]
                 for name in LOCK['controls']}
    frozen_window = read(STAGE2 / 'metrics.json')['windows_s'][str(width)]
    controls = baseline_metrics(grid, positions, frozen_window['methods'])
    counts = dict(development_ticks=len(grid), development_tasks=len(by_date),
                  development_scoreable=sum(r['truth'] is not None for r in grid),
                  development_sparse_scoreable=sum(r['truth'] is not None and r['beacon_count'] < 3 for r in grid))
    if any(LOCK[key] != value for key, value in counts.items()) or any(
            not isclose(controls[name]['success5'], value, rel_tol=0, abs_tol=1e-12)
            for name, value in LOCK['development_s5'].items()):
        raise ValueError('Scoring contract changed')
    evidence = {'dataset': counts, 'controls': controls, 'adaptive_vs_hold': frozen_window['paired'],
                'beacon_strata': frozen_window['beacons'], 'motion_strata': frozen_window['motion'],
                'development_failures': development_failures(historical_rows),
                'actions': dict(Counter(r['estimates']['adaptive']['reason'] for r in historical_rows))}
    setup = dict(anchors_xyz_m=anchors, target_z_m=model['target_height_m'], step_s=LOCK['step_s'],
                 window_s=width, calibration={k: model[k] for k in
                                               ('intercepts_dbm', 'slope_db_per_decade', 'sigma_r_db')})
    return Development(setup, predictor_tasks(packets, historical_rows, width), grid, controls,
                       positions, frozen_window['methods'], evidence,
                       dict(inputs=inputs, dataset_commit=audit.COMMIT,
                                      stage2_manifest_sha256=LOCK['phase2_manifest_sha256'],
                                      calibration_sha256=manifest['output_sha256']['calibration.json']))
