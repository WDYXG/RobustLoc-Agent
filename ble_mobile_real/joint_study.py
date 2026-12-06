"""Run the locked raw-packet estimator and one-factor ablations on development only."""

import argparse
from bisect import bisect_right
from dataclasses import asdict, replace
from functools import partial
import gzip
import json
from pathlib import Path
import subprocess
import tempfile
from time import perf_counter

import numpy as np

from v5.researcher.io import ROOT, canonical, file_hash, read, write_new
from . import audit, joint_estimator, joint_noise, joint_review
from .joint_estimator import JointOptions, JointRSSIEstimator, RSSIPacket
from .research import decision_inputs, joint_proposal, round2_data, verifier
from .research.data import LOCK, STAGE2


PRIMARY = JointOptions()
CONFIGURATIONS = {'joint': PRIMARY,
                  'fixed-calibration': replace(PRIMARY, calibration=False),
                  'independent-noise': replace(PRIMARY, temporal=False),
                  'constant-position': replace(PRIMARY, motion=False),
                  'gaussian-nugget': replace(PRIMARY, robust=False)}
ARCHIVE_NAMES = ('rssifit-001', 'explore03')
CONTROLS = (*ARCHIVE_NAMES, *LOCK['controls'])
FAMILY = 'ou'


def archived_references():
    with gzip.open(STAGE2 / 'predictions.jsonl.gz', 'rt', encoding='utf-8') as stream:
        rows = [row for line in stream if (row := json.loads(line))['width_s'] == PRIMARY.window_s]
    grid = [dict(task=row['task'], t_s=row['t_s'], truth=row['truth_xy_m'], beacon_count=row['beacon_count'])
            for row in rows]
    if ((len(grid), sum(r['truth'] is not None for r in grid), len({r['task'] for r in grid})) !=
            tuple(LOCK[key] for key in ('development_ticks', 'development_scoreable', 'development_tasks')) or
            any(row['date'] != LOCK['dates']['development'] for row in rows)):
        raise ValueError('Frozen scheduled development grid changed')
    positions = {name: [row['estimates'][name]['position'] for row in rows] for name in CONTROLS
                 if name not in ARCHIVE_NAMES}
    baseline = read(STAGE2 / 'metrics.json')['windows_s'][str(int(PRIMARY.window_s))]['methods']
    verifier.baseline_metrics(grid, positions, baseline)
    positions.update({name: decision_inputs.archive_positions(name, grid) for name in ARCHIVE_NAMES})
    tracks = {name: [dict(task=row['task'], t_s=row['t_s'], position=position)
                     for row, position in zip(grid, points, strict=True)] for name, points in positions.items()}
    return grid, tracks


def observation_frames(capture, grid):
    """The archive records one integer clock. Release only same-task packets in (t-W,t]."""
    grouped = {}
    for task, part in capture.groupby('task', sort=False):
        packets = tuple(RSSIPacket(str(beacon), int(t), int(t), float(rssi)) for t, beacon, rssi in
                        part[['s', 'MAC_ADDRESS', 'RSSI']].itertuples(index=False, name=None))
        grouped[int(task)] = ([p.available_s for p in packets], packets)
    frames = []
    for row in grid:
        task, tick = row['task'], row['t_s']
        time, packets = grouped[task]
        start, end = bisect_right(time, tick - PRIMARY.window_s), bisect_right(time, tick)
        frames.append((task, tick, packets[start:end]))
    return frames


def serial_value(value):
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, np.generic):
        return value.item()
    raise TypeError(type(value).__name__)


def replay_method(frames, mean, uncertainty, residuals, options):
    out, current_task = [], None
    covariance = np.array(uncertainty['covariance_for_signed_slope'])
    for task, tick, window in frames:
        if task != current_task:
            fold = residuals['folds'][str(task)]
            if {str(t) for t in fold['training_tasks']} != set(residuals['folds']) - {str(task)}:
                raise ValueError(f'Noise fit does not exclude task {task}')
            fit = joint_noise.TemporalNoise(**fold['fitted'][FAMILY]['parameters'])
            locator = JointRSSIEstimator(mean['anchors_xyz_m'], mean['target_height_m'], mean['intercepts_dbm'],
                                         mean['slope_db_per_decade'], covariance,
                                         partial(joint_noise.process_covariance, noise=fit), fit.nugget_sd_db, options)
            current_task = task
        start = perf_counter()
        result = locator.step(tick, window)
        latency = perf_counter() - start
        if result.packets != len(window) or result.beacons != len({p.beacon_id for p in window}):
            raise ValueError(f'Input mismatch at task {task} time {tick}')
        out.append(dict(task=task, t_s=tick, latency_s=latency, **asdict(result)))
    return json.loads(json.dumps(out, default=serial_value, allow_nan=False))


def preparation(repo, output, manifest, mean, capture):
    paths = [output / 'calibration-uncertainty.json', output / 'residual-models.json']
    if paths[0].is_file():
        uncertainty = read(paths[0])
    else:
        start = perf_counter()
        uncertainty = joint_noise.calibration_uncertainty(repo, manifest, mean)
        uncertainty['elapsed_s'] = perf_counter() - start
        write_new(paths[0], uncertainty)
    if paths[1].is_file():
        residuals = read(paths[1])
    else:
        start = perf_counter()
        residuals = joint_noise.fit_residual_models(capture, mean)
        residuals['elapsed_s'] = perf_counter() - start
        write_new(paths[1], residuals)
    expected_order = [*sorted(mean['anchors_xyz_m']), 'beta_db_per_decade']
    if (uncertainty['parameter_order'] != expected_order or uncertainty['dataset_commit'] != audit.COMMIT or
            uncertainty['calibration_csv'] != manifest['inputs']['calibration'] or len(capture) != residuals['packets'] or
            residuals['has_channel_column'] or residuals['separately_measured_arrival_timestamp']):
        raise ValueError('Prepared statistical inputs do not match the frozen source')
    return uncertainty, residuals, paths


def study(repo, output):
    if (output / 'run-lock.json').exists():
        raise FileExistsError('Choose a new immutable run directory')
    output.mkdir(parents=True, exist_ok=True)
    manifest, mean, capture = round2_data.development_inputs(repo)
    grid, controls = archived_references()
    uncertainty, residuals, prepared = preparation(repo, output, manifest, mean, capture)
    frames = observation_frames(capture, grid)
    files = [Path(__file__), Path(joint_estimator.__file__), Path(joint_noise.__file__), Path(joint_review.__file__),
             Path(joint_proposal.__file__), Path(verifier.__file__), Path(decision_inputs.__file__),
             Path(round2_data.__file__), STAGE2 / 'manifest.json', STAGE2 / 'predictions.jsonl.gz']
    sources = {path.resolve().relative_to(ROOT).as_posix(): file_hash(path) for path in files}
    provenance = dict(commit=audit.COMMIT, raw_csv_reads=manifest['inputs'],
        calibration_distribution='July 3 fixed OLS mean, full HAC30 covariance',
        crossfit_family=FAMILY, crossfit_fits='training on the other six complete tasks, using fixed calibration residuals',
        timestamp_policy='integer archive recording timestamp serves as both measured and available; no arrival or channel field',
        same_task_packets_only=True, scheduled=len(grid), scored=sum(row['truth'] is not None for row in grid),
        exact_input_mismatch_with_legacy_beacon_count_ticks=sum(
            len({p.beacon_id for p in packets}) != row['beacon_count'] for (_, _, packets), row in zip(frames, grid)),
        configurations={name: asdict(o) for name, o in CONFIGURATIONS.items()}, source_sha256=sources,
        proposal_sha256=file_hash(output / 'research/codex/verified_output.json')
            if (output / 'research/codex/verified_output.json').is_file() else None,
        prepared_sha256={path.name: file_hash(path) for path in prepared},
        reference_prediction_sha256={name: file_hash(decision_inputs.ARCHIVE[name] / 'predictions.json')
                                     for name in ARCHIVE_NAMES})
    write_new(output / 'run-lock.json', provenance)
    start = perf_counter()
    for name, options in CONFIGURATIONS.items():
        controls[name] = replay_method(frames, mean, uncertainty, residuals, options)
        print(name, round(sum(row['latency_s'] for row in controls[name]), 3), flush=True)
    compute_elapsed = perf_counter() - start
    with (output / 'predictions.json.gz').open('xb') as target:
        with gzip.GzipFile(filename='', mode='wb', mtime=0, fileobj=target) as compressed:
            compressed.write(canonical(dict(grid=grid, tracks=controls)).encode('utf-8'))
    table = joint_review.score(grid, controls)
    write_new(output / 'metrics.json', table)
    write_new(output / 'research-verdict.json', joint_proposal.judge(output / 'research', table))
    outputs = [*prepared, *output.glob('*.json'), output / 'predictions.json.gz',
               *(p for p in (output / 'research').rglob('*') if p.is_file())]
    write_new(output / 'manifest.json', dict(development_only=True, localization_compute_elapsed_s=compute_elapsed,
        sources=sources,
        outputs={path.relative_to(output).as_posix(): file_hash(path) for path in outputs}))
    return joint_review.replay(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('run', 'review'))
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--source-repo', type=Path)
    args = parser.parse_args()
    if args.action == 'review':
        result = joint_review.replay(args.output)
    elif args.source_repo:
        result = study(args.source_repo, args.output)
    else:
        with tempfile.TemporaryDirectory(prefix='v5-joint-capture-') as scratch:
            repo = Path(scratch)
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            audit.git(repo, 'remote', 'add', 'origin', audit.REMOTE + '.git')
            audit.git(repo, 'config', 'remote.origin.promisor', 'true')
            audit.git(repo, 'config', 'remote.origin.partialclonefilter', 'blob:none')
            audit.git(repo, 'fetch', '--quiet', '--depth=1', '--filter=blob:none', 'origin', audit.COMMIT)
            result = study(repo, args.output)
    print(canonical(result))


if __name__ == '__main__':
    main()
