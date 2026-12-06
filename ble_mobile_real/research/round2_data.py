"""Round two development replay from one CSV and the frozen calibration model."""

from collections import Counter
import gzip
import json
from math import isclose

from v5.researcher.io import check_hashes, file_hash, read

from .. import audit, development as phase2
from ..observations import Packet
from .data import Development, LOCK, STAGE2, development_failures, predictor_tasks
from .verifier import baseline_metrics


def development_inputs(repo):
    manifest_path = STAGE2 / 'manifest.json'
    if file_hash(manifest_path) != LOCK['phase2_manifest_sha256']:
        raise ValueError('Frozen stage-2 manifest changed')
    manifest = read(manifest_path)
    # Phase one metadata is unnecessary here, including its other partitions.
    check_hashes({path: sha for path, sha in manifest['reference_sha256_by_path'].items()
                  if path != 'ble_mobile_real/data_manifest.json'})
    for name, sha in manifest['output_sha256'].items():
        if file_hash(STAGE2 / name) != sha:
            raise ValueError(f'Frozen stage-2 artifact changed: {name}')

    model = read(STAGE2 / 'calibration.json')
    development = manifest['inputs']['development']
    if (development['date'] != LOCK['dates']['development'] or manifest['dataset_commit'] != audit.COMMIT or
            model['date'] != LOCK['dates']['calibration'] or
            model['diagnostics']['packets'] != LOCK['calibration_packets']):
        raise ValueError('Development or calibration provenance mismatch')
    path = development['path']
    content = audit.git(repo, 'show', f'{audit.COMMIT}:{path}')
    if phase2.hash_bytes(content) != development['sha256']:
        raise ValueError('Development CSV digest mismatch')
    capture = audit.parse_capture(content, model['anchors_xyz_m'], path)
    if capture.TIMESTAMP.iat[0][:10] != development['date'] or len(capture) != development['packets']:
        raise ValueError('Development capture date or packet count mismatch')
    return manifest, model, capture


def check_archived_replay(replay, frozen):
    if len(replay) != len(frozen) or any(r['date'] != LOCK['dates']['development'] for r in frozen):
        raise ValueError('Frozen development grid mismatch')
    for actual, expected in zip(replay, frozen, strict=True):
        for name in ('task', 't_s', 'truth_xy_m', 'truth_reason', 'truth_speed_m_s', 'route', 'beacon_count'):
            if actual[name] != expected[name]:
                raise ValueError(f'Frozen development replay mismatch: {name}')
        # The historical JSON representation uses lists for tuples.
        if json.dumps(actual['observations'], sort_keys=True) != json.dumps(expected['observations'], sort_keys=True):
            raise ValueError('Frozen development replay mismatch: observations')
        for method in LOCK['controls']:
            a, b = actual['estimates'][method], expected['estimates'][method]
            if a['reason'] != b['reason'] or (a['position'] is None) != (b['position'] is None):
                raise ValueError(f'Frozen control action mismatch: {method}')
            if a['position'] is not None and any(not isclose(x, y, rel_tol=0, abs_tol=1e-8)
                                                  for x, y in zip(a['position'], b['position'], strict=True)):
                raise ValueError(f'Frozen control position mismatch: {method}')


def load_development(repo):
    manifest, model, capture = development_inputs(repo)
    anchors = model['anchors_xyz_m']
    width = LOCK['window_s']
    packets = tuple(Packet(int(t), str(beacon), float(rss)) for t, beacon, rss in
                    capture[['s', 'MAC_ADDRESS', 'RSSI']].itertuples(index=False, name=None))
    episodes = phase2.task_episodes(capture)
    cv, adaptive = phase2.frozen_configs()
    replay = list(phase2.replay(packets, episodes, anchors, model, width, cv, adaptive))
    phase2.attach_scores(replay, capture)
    with gzip.open(STAGE2 / 'predictions.jsonl.gz', 'rt', encoding='utf-8') as stream:
        rows = [row for line in stream if (row := json.loads(line))['width_s'] == width]
    check_archived_replay(replay, rows)

    grid = [dict(task=r['task'], t_s=r['t_s'], truth=r['truth_xy_m'], beacon_count=r['beacon_count'])
            for r in rows]
    positions = {method: [r['estimates'][method]['position'] for r in rows] for method in LOCK['controls']}
    frozen = read(STAGE2 / 'metrics.json')['windows_s'][str(width)]
    historical = frozen['methods']
    controls = baseline_metrics(grid, positions, historical)
    counts = dict(development_ticks=len(grid), development_tasks=len(episodes),
                  development_scoreable=sum(r['truth'] is not None for r in grid),
                  development_sparse_scoreable=sum(r['truth'] is not None and r['beacon_count'] < 3 for r in grid))
    if any(LOCK[key] != value for key, value in counts.items()) or any(
            not isclose(controls[name]['success5'], value, rel_tol=0, abs_tol=1e-12)
            for name, value in LOCK['development_s5'].items()):
        raise ValueError('Scoring contract changed')

    evidence = dict(dataset=counts, controls=controls, adaptive_vs_hold=frozen['paired'],
                    beacon_strata=frozen['beacons'], motion_strata=frozen['motion'],
                    development_failures=development_failures(rows),
                    actions=dict(Counter(r['estimates']['adaptive']['reason'] for r in rows)))
    setup = dict(anchors_xyz_m=anchors, target_z_m=model['target_height_m'], step_s=LOCK['step_s'],
                 window_s=width, calibration={key: model[key] for key in
                                               ('intercepts_dbm', 'slope_db_per_decade', 'sigma_r_db')})
    provenance = dict(inputs=manifest['inputs'], dataset_commit=audit.COMMIT,
                      stage2_manifest_sha256=LOCK['phase2_manifest_sha256'],
                      calibration_sha256=manifest['output_sha256']['calibration.json'],
                      raw_csv_reads=[manifest['inputs']['development']['path']])
    return Development(setup=setup, tasks=predictor_tasks(packets, rows, width), grid=grid, controls=controls,
                       control_positions=positions, historical_metrics=historical, evidence=evidence,
                       provenance=provenance)
