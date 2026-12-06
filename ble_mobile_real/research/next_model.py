"""Bounded development campaign grounded in an audit of the frozen sparse correction."""
import argparse
from contextlib import contextmanager
from copy import deepcopy
import gzip
import json
from math import dist
from pathlib import Path
import subprocess
import tempfile

from v5.researcher.io import ROOT, canonical, check_hashes, file_hash, read, write_new
from .. import audit
from . import confidence, round2, round2_diagnostics, runner, transport_v2
from .confidence_history import confidence_history
from .confidence_parent import bind_parent
from .data import LOCK, STAGE2
from .isolation import DockerRunner
from .round2_data import load_development
from .verifier import aggregate, paired_positions


BASE = 'confidence03'
PRIOR = STAGE2.parent / 'v5-ble-confidence-001'
PRIOR_HEAD = '8c9c1628f2acafe55617eaa1e23229241f93ecb2b512d95c7b9fa33412ae5a4b'
REFERENCE = ('hold_12s', 'adaptive', 'slot03', BASE)
BASE_SLOT = PRIOR / 'round-03'
AUDIT = Path(__file__).with_name('NEXT_MODEL_AUDIT.md')
CAMPAIGN = 'motion-confidence-development-v1'


def frozen_base():
    review = confidence.verify_run(PRIOR)
    if review['ledger_head'] != PRIOR_HEAD or review['candidates'] != ['round-01', 'round-03']:
        raise ValueError('Prior confidence campaign differs from the sealed version')
    event = read(BASE_SLOT / 'event.json')
    source = BASE_SLOT / runner.CANDIDATE_FILE
    spec = read(source.with_name('spec.json'))
    if (event['root_parent'] != 'slot03' or event['proposal']['parent'] != 'slot03' or spec['parent'] != 'slot03' or
            spec['source_sha256'] != file_hash(source) or not event['verdict']['slot03_comparison']['no_worse_all_metrics']):
        raise ValueError('The strongest balanced confidence parent did not reproduce')
    return dict(alias=BASE, path=source.relative_to(ROOT).as_posix(), source_sha256=spec['source_sha256'],
                parameters=spec['parameters'], event_sha256=event['event_sha256'])


def history():
    previous = confidence_history()
    for event in runner.audit_rounds(PRIOR):
        trial = event['verdict'].get('candidate', {})
        previous[f"confidence-{event['id']}"] = dict(
            proposal=event['proposal'], verdict=event['verdict']['status'], category=event['category'],
            event_sha256=event['event_sha256'], hypothesis=event['hypothesis'],
            metrics={k: trial.get(k) for k in confidence.METRIC_DIRECTION},
            parent_comparison=event['verdict'].get('slot03_comparison'),
            sparse=event['diagnostics']['sparse_lt3']['paired']['slot03'] if event['executed'] else None)
    return previous


def case_audit(grid, positions):
    parent, trial = positions['slot03'], positions[BASE]
    with gzip.open(STAGE2 / 'predictions.jsonl.gz', 'rt', encoding='utf-8') as stream:
        observations = [row for line in stream if (row := json.loads(line))['width_s'] == LOCK['window_s']]
    changed, gained, lost = 0, [], []
    sparse, eligible, nulls = 0, 0, 0
    for row, old, new, observed in zip(grid, parent, trial, observations, strict=True):
        if (row['task'], row['t_s']) != (observed['task'], observed['t_s']):
            raise ValueError('Development observations and audit grid do not align')
        if (old is None) != (new is None):
            raise ValueError('Frozen sparse method unexpectedly changes abstention')
        if row['truth'] is None:
            continue
        if row['beacon_count'] < 3:
            sparse += 1
            nulls += int(old is None)
        ages = [d['latest_age_s'] for d in observed['observations']]
        can_correct = old is not None and 1 <= row['beacon_count'] <= 2 and any(age < LOCK['step_s'] for age in ages)
        eligible += int(can_correct)
        if old == new:
            continue
        if not can_correct:
            raise ValueError('Frozen sparse correction changed an ineligible output')
        changed += 1
        before, after = (dist(row['truth'], point) for point in (old, new))
        item = dict(task=row['task'], t_s=row['t_s'], beacons=row['beacon_count'],
                    latest_ages_s=ages, frozen_parent_error_m=before, corrected_error_m=after,
                    move_m=dist(old, new))
        if after <= 5 < before:
            gained.append(item)
        if before <= 5 < after:
            lost.append(item)
    return dict(scoreable_lt3=sparse, eligible_scoreable=eligible, changed_scoreable=changed,
                sparse_parent_abstentions=nulls, gained_5m=gained, lost_5m=lost)


def attach_base(dataset):
    dataset, slot03 = bind_parent(dataset)
    previous = read(PRIOR / 'scoring-input.json')
    if previous['grid'] != dataset.grid or previous['positions'] != dataset.control_positions:
        raise ValueError('Frozen confidence parent has a different grid or observation baseline')
    trial = paired_positions(dataset.grid, read(BASE_SLOT / 'predictions.json'))
    baseline = aggregate(dataset.grid, trial)
    if baseline != read(BASE_SLOT / 'event.json')['verdict']['candidate']:
        raise ValueError('Frozen confidence parent metrics differ from its archived verdict')
    dataset.control_positions[BASE], dataset.controls[BASE] = trial, baseline
    dataset.evidence['controls'] = dataset.controls
    confidence.register_previous_parent(dataset, BASE_SLOT, dict(id=BASE, root_parent='slot03'))
    return dataset, slot03


def frame_set(setup, frames, proposal, actual_parent):
    extra = 'confidence03_fix' in proposal['allowed_inputs']
    ordinary = proposal | {'allowed_inputs': [key for key in proposal['allowed_inputs'] if key != 'confidence03_fix']}
    visible_setup, visible = confidence.frame_set(setup, frames, ordinary, actual_parent)
    if extra:
        for frame, row in zip(frames, visible, strict=True):
            row['confidence03_fix'] = deepcopy(frame['control'][BASE])
    return visible_setup, visible


def prompt(state):
    return runner.proposal_prompt(state) + (
        '\nSelect the next model yourself. This campaign starts from the frozen Confidence Slot 03 '
        'position. Study how relative evidence from current geometry, temporal reliability, '
        'motion state, or 1–2-beacon observations should change a correction. The mathematical '
        'audit is evidence, not a prescribed order or candidate. State one mechanism and why '
        'the cited evidence motivates it. No hand-tuned sweep, retrospective threshold selection, '
        'or claim of calibration or independent generalization from June 26. Predeclare one '
        'paired directional endpoint and evaluate competing error scales. Comparator confidence03 '
        'is the full sparse-update parent. Optional adaptive_fix and slot03_fix supply earlier '
        'controls. Only observation-derived motion or uncertainty is allowed at execution.')


def implementation(proposal, parent_code):
    return confidence.implementation_prompt(proposal, parent_code) + (
        '\nThe actual declared parent arrives in frozen_parent. In this campaign the root is '
        'Confidence Slot 03, not the older Slot 03. Do not duplicate or skip its sparse correction. '
        'Optional confidence03_fix is the separate locked reference. Parent age and position_sd '
        'remain inherited Adaptive metadata, not ground truth or a fitted uncertainty for this pose.')


def scoring_origin(scoring, manifest):
    prior = {key: {name: value for name, value in scoring[key].items() if name != BASE}
             for key in ('positions', 'historical')}
    confidence.scoring_origin(dict(grid=scoring['grid'], **prior), manifest)
    if (paired_positions(scoring['grid'], read(BASE_SLOT / 'predictions.json')) != scoring['positions'][BASE] or
            read(BASE_SLOT / 'event.json')['verdict']['candidate'] != scoring['historical'][BASE]):
        raise ValueError('The frozen confidence reference changed')


def evaluate(grid, trace, controls, gates):
    verdict = confidence.evaluate(grid, trace, controls, gates)
    trial, parent = verdict['candidate'], controls[BASE]
    deltas = {name: None if trial[name] is None else trial[name] - parent[name]
              for name in confidence.METRIC_DIRECTION}
    safe = all(value is not None and value * confidence.METRIC_DIRECTION[name] >= 0
               for name, value in deltas.items())
    verdict['confidence03_comparison'] = dict(differences=deltas, no_worse_all_metrics=safe,
                                             higher_s5=deltas['success5'] > 0)
    return verdict


def previous_bodies(events):
    return confidence.no_duplicates(events) | {file_hash(directory / runner.CANDIDATE_FILE)
        for directory in PRIOR.glob('round-*') if (directory / runner.CANDIDATE_FILE).is_file()}


@contextmanager
def engine():
    with confidence.engine():
        changes = ((runner, 'INPUTS', runner.INPUTS + ('confidence03_fix',)),
                   (runner, 'API', runner.API + '\nOptional confidence03_fix is the locked sparse-updated parent.'),
                   (runner, 'FROZEN_PARENTS', (BASE,)), (runner, 'frame_set', frame_set),
                   (runner, 'check_scoring_origin', scoring_origin), (round2, 'REFERENCE', REFERENCE),
                   (round2_diagnostics, 'REFERENCES', REFERENCE), (round2, 'prompt_for', prompt),
                   (round2, 'implementation_prompt', implementation), (round2, 'previous_bodies', previous_bodies),
                   (round2, 'evaluate', evaluate))
        originals = [(module, attr, getattr(module, attr)) for module, attr, _ in changes]
        try:
            for module, attr, value in changes:
                setattr(module, attr, value)
            yield
        finally:
            for module, attr, value in reversed(originals):
                setattr(module, attr, value)


def selected(output, summary):
    if summary['status'] != 'completed':
        return dict(status='paused', candidate=None)
    passing = []
    for event in runner.audit_rounds(output):
        if event['executed'] and event['verdict']['status'] == 'accepted-development':
            comparison = event['verdict']['confidence03_comparison']
            if comparison['no_worse_all_metrics'] and comparison['higher_s5']:
                candidate = event['verdict']['candidate']
                passing.append((event, (-candidate['success5'], candidate['cep90_m'], candidate['rmse_m'], event['slot'])))
    if not passing:
        return dict(status='no-balanced-development-candidate', candidate=None)
    event = min(passing, key=lambda item: item[1])[0]
    source = (output / event['id'] / runner.CANDIDATE_FILE).resolve()
    spec = read(source.with_name('spec.json'))
    return dict(status='development-candidate-frozen', candidate=event['id'], parent=event['root_parent'],
                source=source.relative_to(ROOT).as_posix(), spec=spec, source_sha256=file_hash(source),
                candidate_event_sha256=event['event_sha256'], development_only=True)


def verify(output):
    manifest = read(output / 'manifest.json')
    if (manifest['campaign'] != CAMPAIGN or manifest['provenance']['raw_csv_reads'] != [
            read(STAGE2 / 'manifest.json')['inputs']['development']['path']] or
            manifest['audit_sha256'] != file_hash(AUDIT)):
        raise ValueError('Data scope or mathematical audit changed')
    available = {BASE}
    for event in runner.audit_rounds(output):
        if event['executed']:
            declared = event['proposal']['parent']
            if declared not in available or event['root_parent'] != declared:
                raise ValueError('Executed candidate did not receive the declared parent')
            available.add(event['id'])
    with engine():
        summary = round2.verify_run(output)
    decision = selected(output, summary)
    if (output / 'DEVELOPMENT_SELECTION.json').exists() and read(output / 'DEVELOPMENT_SELECTION.json') != decision:
        raise ValueError('Saved development selection does not reproduce')
    lock = output / 'DEVELOPMENT_LOCK.json'
    if lock.exists() and (not decision['candidate'] or read(lock) != decision):
        raise ValueError('Saved development candidate lock does not reproduce')
    return summary | {'development_selection': decision}


def start(output, scratch, sandbox):
    if output.exists():
        raise FileExistsError('Use a new development run directory')
    health, meta = transport_v2.recover(round2.SMOKE)
    if health != {'result': 'ok'}:
        raise ValueError('Requires the saved real CLI health receipt')
    transport_v2.verify_receipt(round2.SMOKE, health, meta)
    cli = runner.codex_client.preflight()
    if not cli['authenticated']:
        raise RuntimeError('Codex CLI authentication is required')
    isolation = runner.preflight(sandbox, scratch)
    base = frozen_base()
    prior = history()
    protected = runner.source_hashes() | {name: sha for name, sha in
        read(STAGE2 / 'manifest.json')['reference_sha256_by_path'].items() if name != 'ble_mobile_real/data_manifest.json'}
    for path in (PRIOR, confidence.DEVELOPMENT, round2.PRIOR, round2.PRIOR.with_name('v5-ble-dev-001')):
        protected.update({(path / name).relative_to(ROOT).as_posix(): h for name, h in runner.hashes(path).items()})
    protected[confidence.FINAL_LOCK.relative_to(ROOT).as_posix()] = file_hash(confidence.FINAL_LOCK)
    check_hashes(protected)
    repo = scratch / 'source'
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    audit.git(repo, 'remote', 'add', 'origin', audit.REMOTE + '.git')
    audit.git(repo, 'config', 'remote.origin.promisor', 'true')
    audit.git(repo, 'config', 'remote.origin.partialclonefilter', 'blob:none')
    audit.git(repo, 'fetch', '--quiet', '--depth=1', '--filter=blob:none', 'origin', audit.COMMIT)
    dataset, slot03 = attach_base(load_development(repo))
    case = case_audit(dataset.grid, dataset.control_positions)
    state = dict(evidence=dataset.evidence | prior | {'sparse-mathematical-audit': AUDIT.read_text(encoding='utf-8'),
                 'sparse-archived-flips': case, 'locked-confidence-parent': base}, parents={BASE: BASE},
                 slots_remaining_including_current=round2.BUDGET, infrastructure_recovery_used=False,
                 gates=LOCK['gates'], primary='Task-equal S5 against the locked Confidence Slot 03, null counts as failure.')
    output.mkdir(parents=True, exist_ok=False)
    initial = output / 'initial-state.json'
    scoring = output / 'scoring-input.json'
    write_new(initial, state)
    write_new(scoring, dict(grid=dataset.grid, positions=dataset.control_positions, historical=dataset.historical_metrics |
                           {name: dataset.controls[name] for name in ('slot03', BASE)}))
    scoring_origin(read(scoring), dict(provenance=dataset.provenance))
    write_new(output / 'manifest.json', dict(campaign=CAMPAIGN, budget=round2.BUDGET, lock=LOCK,
              protected=protected, scoring_sha256=file_hash(scoring), initial_state_sha256=file_hash(initial),
              provenance=dataset.provenance, runtime=isolation, cli_version=cli['cli_version'],
              confidence_parent=base, slot03_parent=slot03, audit_sha256=file_hash(AUDIT),
              healthcheck_call_id=meta['call_id'],
              development_selection_rule='old gates plus strictly better S5 and no loss on four other metrics versus Confidence Slot 03'))
    print('Mathematical audit and frozen parents verified; four development-only slots.', flush=True)
    events = []
    with engine():
        for slot in range(1, round2.BUDGET + 1):
            event = round2.run_slot(output, slot, events, state, dataset, sandbox, protected)
            events = runner.audit_rounds(output)
            state = read(output / event['id'] / 'state_after.json')
            if not event['counted'] or event['category'] == 'experiment-interrupted':
                break
            if event['executed']:
                confidence.register_previous_parent(dataset, output / event['id'], event)
    summary = verify(output)
    write_new(output / 'DEVELOPMENT_SELECTION.json', summary['development_selection'])
    if summary['development_selection']['candidate']:
        write_new(output / 'DEVELOPMENT_LOCK.json', summary['development_selection'])
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    start_parser, review_parser = sub.add_parser('start'), sub.add_parser('review')
    for command in (start_parser, review_parser):
        command.add_argument('--output', type=Path, required=True)
    for option in ('docker-exe', 'docker-endpoint', 'image-id'):
        start_parser.add_argument(f'--{option}', required=True)
    args = parser.parse_args()
    if args.command == 'review':
        print(canonical(verify(args.output)))
        return
    with tempfile.TemporaryDirectory(prefix='v5ble-next-model-') as tmp:
        scratch = Path(tmp)
        config = scratch / 'docker'
        config.mkdir()
        sandbox = DockerRunner(args.docker_exe, config, args.docker_endpoint, args.image_id, LOCK['budgets'])
        print(canonical(start(args.output, scratch, sandbox)))


if __name__ == '__main__':
    main()
