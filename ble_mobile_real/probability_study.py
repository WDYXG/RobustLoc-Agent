"""Run and independently review one probability study on June 26 development only."""

import argparse
from dataclasses import asdict, replace
import json
from pathlib import Path
from time import perf_counter

import numpy as np

from v5.researcher.io import ROOT, canonical, check_hashes, file_hash, read, write_new
from . import hierarchical_review, hierarchical_study, joint_review, joint_study
from . import probability_estimator, probability_likelihood, probability_math, probability_review
from .probability_estimator import ProbabilityLocator, ProbabilityOptions
from .probability_likelihood import NoiseParameters, ProbabilityObservation
from .research import probability_proposal, round2_data
from .research.data import STAGE2


JOINT = STAGE2.parent / 'v5-ble-joint-001'
HIER = STAGE2.parent / 'v5-ble-hierarchical-001'
OPTIONS = ProbabilityOptions(grid_step_m=.50)
CONFIGS = {'base': (False, False, False, True), 'shared': (True, False, False, True),
           'ou-only': (False, True, False, True), 'shared-ou': (True, True, False, True),
           'robust': (True, True, True, True), 'independent-position': (True, True, True, False)}
CONFIG_KEYS = ('shared', 'temporal', 'robust', 'motion')


def source_dependencies():
    names = [Path(mod.__file__) for mod in (probability_estimator, probability_likelihood, probability_math,
             probability_review, probability_proposal, hierarchical_review, hierarchical_study, joint_study, round2_data)]
    names += [Path(__file__), STAGE2 / 'calibration.json', STAGE2 / 'manifest.json', JOINT / 'manifest.json',
              JOINT / 'calibration-uncertainty.json', JOINT / 'predictions.json.gz', HIER / 'run-lock.json',
              HIER / 'slot-01/predictions.json.gz']
    return {p.resolve().relative_to(ROOT).as_posix(): file_hash(p) for p in names}


def references():
    joint_review.replay(JOINT)
    grid, tracks, _ = hierarchical_study.replay(HIER)
    return grid, {name: tracks[name] for name in ('A', 'window-constant', 'B', 'Explore03')}


def expected_samples(frames):
    used = set()
    counts = []
    for task, t_s, batch in frames:
        keys = {(task, row.beacon_id, row.measurement_s) for row in batch if row.available_s <= t_s}
        fresh = sorted((key[2], key[1]) for key in keys - used)
        counts.append(fresh)
        used |= keys
    return counts


def check_samples(estimates, expected):
    for row, keys in zip(estimates, expected, strict=True):
        observed = sorted((r['measurement_s'], r['beacon_id']) for r in row['innovations'])
        if observed != [tuple(key) for key in keys]:
            raise ValueError(f"Fresh packet identities do not match at {row['task']}:{row['t_s']}")


def execute(mean, uncertainty, folds, frames, switches):
    shared, temporal, robust, use_motion = switches
    current = None
    out = []
    for task, tick, batch in frames:
        if current != task:
            fold = folds[str(task)]
            if {str(i) for i in fold['training_tasks']} != set(folds) - {str(task)}:
                raise ValueError('The scored task appears in the residual fit or training tasks changed')
            noise = NoiseParameters(**fold['parameters'])
            likelihood = ProbabilityObservation(mean['anchors_xyz_m'], mean['target_height_m'], mean['intercepts_dbm'],
                mean['slope_db_per_decade'], uncertainty, noise, shared=shared, temporal=temporal, robust=robust)
            locator = ProbabilityLocator(mean['anchors_xyz_m'], likelihood, replace(OPTIONS, motion=use_motion))
            current = task
        start = perf_counter()
        value = locator.step(tick, batch)
        out.append(dict(task=task, t_s=tick, elapsed_s=perf_counter() - start, **asdict(value)))
    result = json.loads(json.dumps(out, default=joint_study.serial_value, allow_nan=False))
    return asdict(locator.grid), result


def evaluate(bundle):
    grid, tracks, spatial_grid = bundle['grid'], bundle['tracks'], bundle['spatial_grid']
    metrics = {}
    for name, rows in tracks.items():
        if name in CONFIGS:
            check_samples(rows, bundle['expected_packets'])
            table = probability_review.review(grid, rows, spatial_grid)
            table['total_replay_compute_s'] = sum(row['elapsed_s'] for row in rows)
            table['tick_compute_s'] = probability_review.quantiles([row['elapsed_s'] for row in rows])
        else:
            table = hierarchical_review.evaluate(grid, rows)
        metrics[name] = table
    for name, table in metrics.items():
        for other in ('window-constant', 'Explore03'):
            paired = [(a, b) for a, b in zip(table['per_task'], metrics[other]['per_task'], strict=True)]
            if any(x['task'] != y['task'] or x['scoreable'] != y['scoreable'] for x, y in paired):
                raise ValueError('Paired task population changed')
            table[f'task_s5_deltas_vs_{other}'] = [dict(task=x['task'], scoreable=x['scoreable'],
                delta=x['success5'] - y['success5']) for x, y in paired]
    return metrics


def run(repo, output):
    if (output / 'run-lock.json').exists():
        raise FileExistsError('Choose a fresh immutable run')
    grid, tracks = references()
    manifest, mean, capture = round2_data.development_inputs(repo)
    calibration = read(JOINT / 'calibration-uncertainty.json')
    uncertainty = np.asarray(calibration['covariance_for_signed_slope'])
    noise_path = output / 'noise-fit.json'
    if not noise_path.exists():
        fitted = probability_likelihood.fit_noise_models(capture, mean, uncertainty)
        write_new(noise_path, fitted)
    noise = read(noise_path)
    math_path = output / 'math-verify.json'
    if not math_path.exists():
        write_new(math_path, dict(synthetic=probability_math.synthetic_checks(),
                                  real_design=probability_math.audit_design(capture, mean, calibration, grid=grid)))
    locks = dict(sources=source_dependencies(), development_csv=manifest['inputs']['development'],
                 calibration_source=manifest['inputs']['calibration'], noise_sha256=file_hash(noise_path),
                 math_sha256=file_hash(math_path), proposal=probability_proposal.verified_proposal(output / 'research'),
                 review_inputs='fresh June 26 packets only, archived truth used in evaluator, no other date',
                 settings=asdict(OPTIONS), model_options={name: dict(zip(CONFIG_KEYS, cfg, strict=True)) for name, cfg in CONFIGS.items()})
    write_new(output / 'run-lock.json', locks)
    ticks = [{key: row[key] for key in ('task', 't_s')} for row in grid]
    frames = joint_study.observation_frames(capture, ticks)
    expected = expected_samples(frames)
    if sum(map(len, expected)) != len(capture):
        raise ValueError('The frozen scoring grid does not consume the entire development stream')
    spatial_grid = None
    for name, cfg in CONFIGS.items():
        layout, estimates = execute(mean, uncertainty, noise['folds'], frames, cfg)
        if spatial_grid is not None and spatial_grid != layout:
            raise ValueError('Spatial support differs across configurations')
        spatial_grid = layout
        tracks[name] = estimates
        check_samples(estimates, expected)
        print(name, round(sum(row['elapsed_s'] for row in estimates), 3), flush=True)
    bundle = dict(grid=grid, tracks=tracks, expected_packets=expected, spatial_grid=spatial_grid)
    path = output / 'predictions.json.gz'
    hierarchical_study.save(path, bundle)
    # Score the JSON representation the verifier actually reads.
    table = evaluate(hierarchical_study.load(path))
    write_new(output / 'metrics.json', table)
    verdict = probability_proposal.verdict(output / 'research', table)
    write_new(output / 'research-verdict.json', verdict)
    names = ['run-lock.json', 'noise-fit.json', 'math-verify.json', 'predictions.json.gz', 'metrics.json', 'research-verdict.json']
    names += [p.relative_to(output).as_posix() for p in (output / 'research').rglob('*') if p.is_file()]
    write_new(output / 'manifest.json', {name: file_hash(output / name) for name in names})
    return replay(output)


def replay(output):
    locked = read(output / 'run-lock.json')
    check_hashes(locked['sources'])
    for name, expected in read(output / 'manifest.json').items():
        if file_hash(output / name) != expected:
            raise ValueError(f'Archived output changed: {name}')
    archive = hierarchical_study.load(output / 'predictions.json.gz')
    grid, tracks = references()
    if archive['grid'] != grid or any(archive['tracks'][name] != stream for name, stream in tracks.items()):
        raise ValueError('Frozen grid or historical comparators changed')
    table = evaluate(archive)
    decision = probability_proposal.verdict(output / 'research', table)
    if table != read(output / 'metrics.json') or decision != read(output / 'research-verdict.json'):
        raise ValueError('Independent metric or prospective verdict does not reproduce')
    return dict(review='passed', methods=len(table), ticks=len(grid), scored=sum(r['truth'] is not None for r in grid),
                packets=sum(map(len, archive['expected_packets'])), v5_verdict=decision['status'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('run', 'review'))
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--source-repo', type=Path)
    args = parser.parse_args()
    if args.action == 'review':
        outcome = replay(args.output)
    elif args.source_repo is not None:
        outcome = run(args.source_repo, args.output)
    else:
        parser.error('run requires the pinned source Git cache')
    print(canonical(outcome))
