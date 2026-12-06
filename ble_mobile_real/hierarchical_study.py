"""Execute and reproduce the four development-only hierarchical filter slots."""

import argparse
from dataclasses import asdict, replace
import gzip
import json
from pathlib import Path
from time import perf_counter

import numpy as np

from v5.researcher.io import ROOT, canonical, check_hashes, file_hash, read, write_new
from . import hierarchical_filter, hierarchical_observations, hierarchical_review, joint_review, joint_study
from .hierarchical_filter import HierarchicalOptions, HierarchicalRSSIFilter
from .joint_noise import TemporalNoise
from .research import hierarchical_protocol as protocol, round2_data, transport_v2
from .research.data import STAGE2


PRIOR = STAGE2.parent / 'v5-ble-joint-001'
DEFAULT = HierarchicalOptions()
ARCHIVE = {'joint': 'A', 'constant-position': 'window-constant', 'explore03': 'Explore03',
           'adaptive': 'Adaptive', 'hold_12s': 'Hold-12s'}


def load(path):
    with gzip.open(path, 'rt', encoding='utf-8') as stream:
        return json.load(stream)


def save(path, data):
    with path.open('xb') as target, gzip.GzipFile(filename='', mode='wb', mtime=0, fileobj=target) as compressed:
        compressed.write(canonical(data).encode('utf-8'))


def paired_data():
    source = load(PRIOR / 'predictions.json.gz')
    with gzip.open(STAGE2 / 'predictions.jsonl.gz', 'rt', encoding='utf-8') as stream:
        speeds = {(r['task'], r['t_s']): r['truth_speed_m_s'] for line in stream
                  if (r := json.loads(line))['width_s'] == DEFAULT.window_s}
    grid = [r | {'truth_speed_m_s': speeds[r['task'], r['t_s']]} for r in source['grid']]
    return grid, {name: source['tracks'][key] for key, name in ARCHIVE.items()}


def slot_folder(run, name):
    return run / f'slot-{protocol.SLOTS.index(name) + 1:02d}'


def configurations(run, slot, choice):
    if slot == 'B':
        return {'B': DEFAULT}, 'B', 'window-constant'
    if slot == 'C':
        return {'C': replace(DEFAULT, within_window_motion=True,
                             motion_gain=float(choice.removeprefix('gain-')))}, 'C', 'B'
    if slot == 'D':
        parent, beam = choice.split('-')
        parent_settings = HierarchicalOptions(**read(slot_folder(run, parent) / 'configurations.json')[parent])
        return {'D': replace(parent_settings, max_modes=int(beam.removesuffix('modes')))}, 'D', parent
    parent_settings = HierarchicalOptions(**read(slot_folder(run, choice) / 'configurations.json')[choice])
    return {'IID': replace(parent_settings, temporal=False),
            'OU-Gaussian': replace(parent_settings, robust=False),
            'IID-Gaussian': replace(parent_settings, temporal=False, robust=False)}, choice, 'IID'


def setup(run):
    joint_review.replay(PRIOR)
    sources = [__file__, hierarchical_filter.__file__, hierarchical_observations.__file__,
               hierarchical_review.__file__, protocol.__file__, PRIOR / 'manifest.json',
               PRIOR / 'residual-models.json', PRIOR / 'calibration-uncertainty.json',
               PRIOR / 'predictions.json.gz', STAGE2 / 'predictions.jsonl.gz', STAGE2 / 'manifest.json']
    doc = dict(sources={Path(p).resolve().relative_to(ROOT).as_posix(): file_hash(p) for p in sources},
               development_only=True, primary_noise='OU fit on other six tasks, frozen previous run',
               observe_only='same task, archive seconds used as replay availability proxy',
               modes=protocol.TASKS, settings=asdict(DEFAULT), slots=protocol.SLOTS,
               score='all 992 labelled ticks, 7 tasks equally weighted, scheduled coverage over 1010 ticks',
               calibration='July 3 frozen 17-parameter mean and HAC30 covariance, no refit')
    write_new(run / 'run-lock.json', doc)
    return read(run / 'run-lock.json')


def predictions(mean, calibration, noise_fit, frames, options):
    uncertainty = np.asarray(calibration['covariance_for_signed_slope'])
    if calibration['parameter_order'][:-1] != sorted(mean['anchors_xyz_m']):
        raise ValueError('Calibration parameter order changed')
    result, task_id = [], None
    for task, tick, raw in frames:
        if task_id != task:
            fit = noise_fit['folds'][str(task)]
            if {str(t) for t in fit['training_tasks']} != set(noise_fit['folds']) - {str(task)}:
                raise ValueError('Cross-validation noise fit used the held task')
            noise = TemporalNoise(**fit['fitted']['ou']['parameters'])
            locator = HierarchicalRSSIFilter(mean['anchors_xyz_m'], mean['target_height_m'], mean['intercepts_dbm'],
                mean['slope_db_per_decade'], uncertainty, noise, options)
            task_id = task
        value = locator.step(tick, raw)
        shift = None if value.full_state_mean is None else value.full_state_mean[4:4 + len(uncertainty)]
        result.append(dict(task=task, t_s=tick, calibration_deviation=shift, **asdict(value)))
    return json.loads(json.dumps(result, default=joint_study.serial_value, allow_nan=False))


def _proposal(folder, slot):
    path = folder / 'codex' / 'verified_output.json'
    if not path.is_file():
        return None
    value = read(path)
    transport_v2.verify_receipt(path.parent, value, read(path.parent / 'runtime.json'))
    if not protocol.valid(slot, value) or value['configuration'] not in read(folder / 'research-state.json')['allowed_configurations']:
        return None
    return value


def _paired_packets(tracks, names):
    keys = ('task', 't_s', 'prediction_count', 'packets', 'beacons')
    counts = [[tuple(row.get(key) for key in keys) for row in tracks[name]] for name in names]
    if any(count != counts[0] for count in counts[1:]):
        raise ValueError('Configurations received different observable packet samples')


def replay(run):
    lock = read(run / 'run-lock.json')
    check_hashes(lock['sources'])
    grid, tracks = paired_data()
    table = {name: hierarchical_review.evaluate(grid, rows) for name, rows in tracks.items()}
    for slot in protocol.SLOTS:
        folder = slot_folder(run, slot)
        verdict_path = folder / 'verdict.json'
        if not verdict_path.is_file():
            break
        recorded = read(verdict_path)
        proposal = _proposal(folder, slot)
        if not recorded['executed']:
            if proposal is not None:
                raise ValueError(f'{slot} has a valid proposal but no archived execution')
            continue
        if proposal is None:
            raise ValueError(f'{slot} has no verified proposal receipt')
        options, model, reference = configurations(run, slot, proposal['configuration'])
        if {name: asdict(o) for name, o in options.items()} != read(folder / 'configurations.json'):
            raise ValueError('Archived parameters do not match the proposal')
        path = folder / 'predictions.json.gz'
        if file_hash(path) != recorded['predictions_sha256']:
            raise ValueError('Archived prediction bytes changed')
        new = load(path)
        if set(new) != set(options):
            raise ValueError('Prediction methods do not match the configuration')
        tracks.update(new)
        if slot != 'B':
            _paired_packets(tracks, (model, reference, *new))
        subtable = {name: hierarchical_review.evaluate(grid, values) for name, values in new.items()}
        table.update(subtable)
        decision = hierarchical_review.verdict(slot, proposal, model, reference, table, grid, tracks)
        if decision != {key: recorded[key] for key in decision} or subtable != read(folder / 'metrics.json'):
            raise ValueError(f'{slot} verdict or metrics do not independently reproduce')
    return grid, tracks, table


def run_slot(run, slot, repo):
    folder = slot_folder(run, slot)
    if (folder / 'verdict.json').exists():
        raise FileExistsError('A V5 slot can be executed only once')
    if not (run / 'run-lock.json').exists():
        setup(run)
    grid, tracks, table = replay(run)
    proposal = _proposal(folder, slot)
    if proposal is None:
        verdict = dict(slot=slot, executed=False, status='missing-or-invalid-model-receipt')
        write_new(folder / 'verdict.json', verdict)
        print(canonical(verdict))
        return
    options, model, reference = configurations(run, slot, proposal['configuration'])
    write_new(folder / 'configurations.json', {name: asdict(o) for name, o in options.items()})
    _, mean, capture = round2_data.development_inputs(repo)
    calibration = read(PRIOR / 'calibration-uncertainty.json')
    fit = read(PRIOR / 'residual-models.json')
    frames = joint_study.observation_frames(capture, grid)
    start = perf_counter()
    new = {name: predictions(mean, calibration, fit, frames, parameters) for name, parameters in options.items()}
    elapsed = perf_counter() - start
    tracks.update(new)
    if slot != 'B':
        _paired_packets(tracks, (model, reference, *new))
    subtable = {name: hierarchical_review.evaluate(grid, values) for name, values in new.items()}
    table.update(subtable)
    write_new(folder / 'metrics.json', subtable)
    path = folder / 'predictions.json.gz'
    save(path, new)
    verdict = hierarchical_review.verdict(slot, proposal, model, reference, table, grid, tracks)
    verdict.update(predictions_sha256=file_hash(path), localization_wall_s=elapsed)
    write_new(folder / 'verdict.json', verdict)
    print(canonical(verdict))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('run', 'review'))
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--source-repo', type=Path)
    parser.add_argument('--slot', choices=protocol.SLOTS)
    args = parser.parse_args()
    if args.action == 'review':
        _, _, table = replay(args.output)
        print(canonical(dict(review='passed', models=list(table))))
    elif args.slot and args.source_repo:
        run_slot(args.output, args.slot, args.source_repo)
    else:
        parser.error('run needs --slot and the pinned --source-repo')


if __name__ == '__main__':
    main()
