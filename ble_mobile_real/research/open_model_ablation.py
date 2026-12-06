"""Replay the equal-age-weight arm predeclared by the open campaign's second proposal."""
import argparse
import ast
from collections import defaultdict
import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from v5.researcher.io import ROOT, canonical, check_hashes, digest, file_hash, read, write_new
from . import open_model, runner
from .data import LOCK, STAGE2
from .isolation import DockerRunner
from .verifier import aggregate, paired_positions


def equal_weight_source(source, expected):
    assignments = [node.value for node in ast.parse(source).body if isinstance(node, ast.Assign) and
                   any(isinstance(name, ast.Name) and name.id == 'PARAMETERS' for name in node.targets)]
    parameters, = assignments
    if ast.literal_eval(parameters) != expected or expected['age_weight'] != 1:
        raise ValueError('The ablation requires the archived age-weighted parameter mapping')
    value, = [v for k, v in zip(parameters.keys, parameters.values, strict=True) if ast.literal_eval(k) == 'age_weight']
    previous = ast.get_source_segment(source, value)
    lines = source.splitlines(keepends=True)
    if previous != '1' or value.lineno != value.end_lineno:
        raise ValueError('The only allowed change is the age_weight literal from 1 to 0')
    line = lines[value.lineno - 1].encode('utf-8')
    lines[value.lineno - 1] = (line[:value.col_offset] + b'0' + line[value.end_col_offset:]).decode('utf-8')
    return ''.join(lines)


def observation_archive(grid):
    model = read(STAGE2 / 'calibration.json')
    setup = dict(anchors_xyz_m=model['anchors_xyz_m'], target_z_m=model['target_height_m'],
                 step_s=LOCK['step_s'], window_s=LOCK['window_s'], calibration={
                     k: model[k] for k in ('intercepts_dbm', 'slope_db_per_decade', 'sigma_r_db')})
    starts, tasks = {}, defaultdict(list)
    with gzip.open(STAGE2 / 'predictions.jsonl.gz', 'rt', encoding='utf-8') as inp:
        records = (row for line in inp if (row := json.loads(line))['width_s'] == LOCK['window_s'])
        for score, row in zip(grid, records, strict=True):
            task, now = row['task'], row['t_s']
            if (task, now) != (score['task'], score['t_s']):
                raise ValueError('Archived observations do not align with the scorer grid')
            starts.setdefault(task, now)
            tasks[task].append(dict(t_s=now, elapsed_s=now-starts[task], window_ranges=row['observations']))
    return SimpleNamespace(setup=setup, tasks=tuple(tasks.items()))


def run(campaign, output, scratch, sandbox):
    if output.exists():
        raise FileExistsError('Use a new matched-control output directory')
    manifest = read(campaign / 'manifest.json')
    check_hashes(manifest['protected'])
    scoring = read(campaign / 'scoring-input.json')
    if file_hash(campaign / 'scoring-input.json') != manifest['scoring_sha256']:
        raise ValueError('Archived scorer input changed')
    open_model.next_model.scoring_origin(scoring, manifest)
    trial = campaign / 'round-02'
    event = read(trial / 'event.json')
    claimed = {key: value for key, value in event.items() if key != 'event_sha256'}
    proposal = event['proposal']
    if (event['event_sha256'] != digest(claimed) or event['artifacts'] != runner.hashes(trial, ('event.json',))
            or not event['executed'] or proposal['parent'] != open_model.BASE
            or set(proposal['allowed_inputs']) != {'window_ranges', 'calibration'}
            or 'matched' not in proposal['verification_plan'].lower()
            or 'equal-weight' not in proposal['failure_criterion'].lower()):
        raise ValueError('Selected experiment lacks the sealed predeclared matching condition')
    source = trial / runner.CANDIDATE_FILE
    baseline = read(trial / 'predictions.json')
    settings = read(source.with_name('spec.json'))['parameters']
    equal = equal_weight_source(source.read_text(encoding='utf-8'), settings)
    dataset = observation_archive(scoring['grid'])
    runtime = runner.preflight(sandbox, scratch)
    output.mkdir(parents=True, exist_ok=False)
    path = output / 'equal_weight.py'
    with path.open('xb') as stream:
        stream.write(equal.encode('utf-8'))
    with open_model.engine(campaign):
        traces, receipts = runner.execute(sandbox, dataset, path, proposal, open_model.BASE)
    archived = read(trial / 'execution.json')
    if [r['input_sha256'] for r in receipts] != [r['input_sha256'] for r in archived]:
        raise ValueError('Matched arm received different causal inputs')
    grid = scoring['grid']
    equal_positions = paired_positions(grid, traces)
    evaluation = proposal | {'hypothesis_check': proposal['hypothesis_check'] | {'reference': 'equal_weight'}}
    matched = open_model._hypothesis_result(evaluation, grid, baseline, {'equal_weight': equal_positions})
    write_new(output / 'predictions.json', traces)
    write_new(output / 'execution.json', receipts)
    write_new(output / 'review.json', dict(development_only=True, proposal_event_sha256=event['event_sha256'],
        unchanged_scoring_sha256=manifest['scoring_sha256'], source_sha256=file_hash(source),
        equal_weight_source_sha256=file_hash(path), equal_weight_parameters=settings | {'age_weight': 0},
        control_metrics=aggregate(grid, equal_positions), hypothesis_weighted_vs_equal=matched, runtime=runtime,
        analyzer_sha256=file_hash(Path(__file__)), origin=trial.resolve().relative_to(ROOT).as_posix()))
    check_hashes(manifest['protected'])
    return matched


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ('campaign', 'output'):
        parser.add_argument('--' + option, type=Path, required=True)
    for option in ('docker-exe', 'docker-endpoint', 'image-id'):
        parser.add_argument('--' + option, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(prefix='v5ble-matched-arm-') as tmp:
        scratch = Path(tmp)
        config = scratch / 'docker'
        config.mkdir()
        sandbox = DockerRunner(args.docker_exe, config, args.docker_endpoint, args.image_id, LOCK['budgets'])
        print(canonical(run(args.campaign, args.output, scratch, sandbox)))


if __name__ == '__main__':
    main()
