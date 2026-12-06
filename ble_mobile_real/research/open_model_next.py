"""Run the next V5-BLE open-model campaign with a pre-submission repair gate."""
import argparse
from contextlib import contextmanager
from pathlib import Path
import subprocess
import tempfile

from v5.researcher.io import ROOT, canonical, check_hashes, file_hash, read, write_new
from .. import audit
from . import next_continuation, next_model, open_model, open_model_inputs, open_model_next_history
from . import open_model_strata, open_proposal_precheck, round2, runner, transport_v2
from .data import LOCK, STAGE2
from .isolation import DockerRunner
from .round2_data import load_development
from .verifier import paired_positions


CAMPAIGN = 'open-ble-model-discovery-v2'
BUDGET = 4
BRANCH = 'rssifit-001'
ARCHIVED_BRANCH = open_model_next_history.OPEN_RUN / 'round-02'
PROJECTION_PARENT = 'round-99'
PRECHECK_RULE = 'one format-only revision before submission; one campaign-wide infrastructure recovery'
_write_event = round2.write_event
_diagnose = round2.diagnose
_parent_file = round2.parent_file


def input_proposal(proposal):
    return proposal | {'parent': PROJECTION_PARENT} if proposal['parent'] == BRANCH else proposal


def frames_for(setup, frames, proposal, parent):
    if parent != proposal['parent']:
        raise ValueError('Executed parent differs from the declaration')
    if parent != BRANCH:
        return open_model_inputs.frame_set(setup, frames, proposal, parent)
    projected = [frame | {'candidate_control': {PROJECTION_PARENT: frame['candidate_control'][BRANCH]}}
                 for frame in frames]
    return open_model_inputs.frame_set(setup, projected, input_proposal(proposal), PROJECTION_PARENT)


def check_proposal(proposal, state):
    open_model._check_proposal(proposal, state)
    open_model_inputs.check_inputs(input_proposal(proposal))


def state_after(state, event):
    result = open_model.next_state(state, event)
    result['evidence'][event['id']]['research_outcome'] = event['research_outcome']
    result['evidence'][event['id']]['precheck'] = event['precheck']
    return result


def scientific_outcome(event):
    if not event['executed']:
        return dict(process=event['category'], hypothesis=None, scope=None,
                    result='no-experiment', failed_historical_gates=[])
    verdict = event['verdict']
    hypothesis = event['hypothesis']
    comparison = verdict['confidence03_comparison']
    failures = sorted(name for name, check in verdict['checks'].items() if not check['passed'])
    passes = not failures and comparison['higher_s5'] and comparison['no_worse_all_metrics']
    result = 'hypothesis-unresolved'
    if passes:
        result = 'development-gates-passed'
    elif hypothesis['status'] == 'not-supported':
        result = 'hypothesis-not-supported'
    elif hypothesis['status'] == 'supported':
        result = ('local-support-overall-insufficient' if hypothesis['check']['scope'] != 'all' else
                  'overall-hypothesis-supported-gates-failed')
    return dict(process='experiment-completed', hypothesis=hypothesis['status'], scope=hypothesis['check']['scope'],
                result=result, failed_historical_gates=failures, beats_confidence03_s5=comparison['higher_s5'],
                all_protections_respected=comparison['no_worse_all_metrics'])


def write_event(folder, state, event):
    event['precheck'] = open_proposal_precheck.replay(folder, state, event)
    event['research_outcome'] = scientific_outcome(event)
    _write_event(folder, state, event)


def prompt(state):
    base = open_model.proposal_prompt(state).replace('already executed candidate in this campaign',
        'executed candidate declared in the parent enum')
    return ('Return structured prose only. Never include source code or code fences. Keep each text field '
            'below 4,000 characters. A single format repair may be offered before submission.\n' + base +
            '\nDirect RSSI inference, incomplete observation recovery, and stability across beacon layouts '
            'or motion regimes are open questions, with no prescribed order or mechanism. '
            'Choose your own model and one operational hypothesis. Review what made earlier mechanisms fail. '
            'The rssifit-001 parent is the archived standalone RSSI model, available as an optional '
            'research branch rather than a promotion baseline. Historical Adaptive and both archived Slot 03 '
            'controls are score-only. If you choose a geometry or motion subgroup, use its published '
            'definition. This campaign observes one development site. Specify a registered paired endpoint '
            'and any score-only secondary analysis using the same predictions; implementation receives one '
            'candidate per slot. If asking for a second implementation arm, declare it as a possible later '
            'experiment, not as evidence supplied by the present one.')


def candidate_source(parent, output):
    return ARCHIVED_BRANCH / runner.CANDIDATE_FILE if parent == BRANCH else _parent_file(parent, output)


def past_bodies(events):
    return open_model.previous_bodies(events) | {file_hash(source) for source in
        open_model_next_history.OPEN_RUN.glob(f'round-*/{runner.CANDIDATE_FILE}')}


@contextmanager
def engine(output, groups):
    def hypothesis(proposal, grid, trace, controls):
        check = proposal['hypothesis_check']
        name = check['reference']
        if name not in controls:
            directory = ARCHIVED_BRANCH if name == BRANCH else output / name
            reference = paired_positions(grid, read(directory / 'predictions.json'))
        else:
            reference = controls[name]
        if check['scope'] in groups:
            return open_model_strata.challenge_result(proposal, grid, trace, reference, groups[check['scope']])
        return open_model._hypothesis_result(proposal, grid, trace, controls | {name: reference})

    def diagnose(grid, trace, controls):
        result = _diagnose(grid, trace, controls)
        points = paired_positions(grid, trace)
        result['fixed_geometry_motion_strata'] = open_model_strata.summaries(grid,
            {'candidate': points, 'confidence03': controls[next_model.BASE]}, groups)
        return result

    with open_model.engine(output):
        values = ((runner, 'API', open_model_inputs.API.replace('executed candidate in this campaign',
                    'executed candidate authorized in the parent enum')),
                  (runner, 'frame_set', frames_for), (round2, 'BUDGET', BUDGET),
                  (round2, 'SCOPES', (*round2.SCOPES, *(name for name, indexes in groups.items() if indexes))),
                  (round2, 'check_proposal', check_proposal), (round2, 'prompt_for', prompt),
                  (round2, 'proposer', open_proposal_precheck.prepare),
                  (round2, 'RECEIPT_NAMES', open_proposal_precheck.RECEIPT_NAMES),
                  (round2, 'write_event', write_event), (round2, 'next_state', state_after),
                  (round2, 'parent_file', candidate_source), (round2, 'previous_bodies', past_bodies),
                  (round2, 'diagnose', diagnose), (round2, 'hypothesis_result', hypothesis))
        original = [(module, name, getattr(module, name)) for module, name, _ in values]
        try:
            for module, name, value in values:
                setattr(module, name, value)
            yield
        finally:
            for module, name, value in reversed(original):
                setattr(module, name, value)


def chosen(output, summary, events):
    selection = next_model.selected(output, summary)
    if not selection['candidate']:
        return selection
    by_name = {event['id']: event for event in events}
    lineage = []
    name = selection['candidate']
    while name != open_model.BASE:
        is_branch = name == BRANCH
        event = read(ARCHIVED_BRANCH / 'event.json') if is_branch else by_name[name]
        source = candidate_source(name, output)
        lineage.append(dict(candidate=name, parent=event['root_parent'], event_sha256=event['event_sha256'],
            source=source.resolve().relative_to(ROOT).as_posix(), source_sha256=file_hash(source),
            spec_sha256=file_hash(source.with_name('spec.json'))))
        name = event['root_parent']
    selection['lineage'] = list(reversed(lineage))
    return selection


def verify(output):
    manifest = read(output / 'manifest.json')
    targets = read(STAGE2 / 'manifest.json')['inputs']['development']['path']
    if (manifest['campaign'] != CAMPAIGN or manifest['provenance']['raw_csv_reads'] != [targets]
            or manifest['precheck_policy'] != PRECHECK_RULE or manifest['selection'] != open_model.SELECTION
            or manifest['prediction_inputs'] != list(open_model_inputs.INPUTS)
            or manifest['branch_event_sha256'] != read(ARCHIVED_BRANCH / 'event.json')['event_sha256']
            or manifest['strata_sha256'] != file_hash(output / 'scoring-strata.json')):
        raise ValueError('Campaign scope, API, selection, or locked branch changed')
    scoring = read(output / 'scoring-input.json')
    groups = open_model_strata.subsets(scoring['grid'])
    if read(output / 'scoring-strata.json') != groups:
        raise ValueError('Scorer strata did not reproduce')
    events = runner.audit_rounds(output)
    with engine(output, groups):
        summary = round2.verify_run(output)
        for event in events:
            directory = output / event['id']
            state = read(directory / 'state.json')
            if (open_proposal_precheck.replay(directory, state, event) != event['precheck'] or
                    scientific_outcome(event) != event['research_outcome']):
                raise ValueError('Process or research outcome did not independently reproduce')
            if event['counted'] and event['root_parent'] != state['parents'][event['proposal']['parent']]:
                raise ValueError('Declared research parent was not used')
    decision = chosen(output, summary, events)
    for filename in ('DEVELOPMENT_SELECTION.json', 'DEVELOPMENT_LOCK.json'):
        path = output / filename
        if path.exists() and (read(path) != decision or (filename.endswith('LOCK.json') and not decision['candidate'])):
            raise ValueError('Saved development decision differs from verified selection')
    return summary | {'development_selection': decision,
                      'replayed': sum(event['executed'] for event in events),
                      'research_outcomes': {event['id']: event['research_outcome']['result'] for event in events}}


def start(output, scratch, sandbox):
    if output.exists():
        raise FileExistsError('Use a new, write-once campaign directory')
    outcome, health = transport_v2.recover(next_continuation.HEALTH)
    if outcome != {'result': 'ok'}:
        raise ValueError('The real CLI health receipt is missing')
    transport_v2.verify_receipt(next_continuation.HEALTH, outcome, health)
    cli = runner.codex_client.preflight()
    if not cli['authenticated']:
        raise RuntimeError('Codex CLI authentication is required')
    runtime = runner.preflight(sandbox, scratch)
    old = read(open_model_next_history.OPEN_RUN / 'manifest.json')
    check_hashes(old['protected'])
    protected = old['protected'] | runner.source_hashes()
    for archive in open_model_next_history.protected_history_paths():
        protected.update({(archive / name).relative_to(ROOT).as_posix(): digest
                          for name, digest in runner.hashes(archive).items()})
    check_hashes(protected)
    repo = scratch / 'source'
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    audit.git(repo, 'remote', 'add', 'origin', audit.REMOTE + '.git')
    audit.git(repo, 'config', 'remote.origin.promisor', 'true')
    audit.git(repo, 'config', 'remote.origin.partialclonefilter', 'blob:none')
    audit.git(repo, 'fetch', '--quiet', '--depth=1', '--filter=blob:none', 'origin', audit.COMMIT)
    dataset, _ = next_model.attach_base(load_development(repo))
    scoring = dict(grid=dataset.grid, positions=dataset.control_positions, historical=dataset.historical_metrics |
                   {name: dataset.controls[name] for name in ('slot03', next_model.BASE)})
    next_model.scoring_origin(scoring, dict(provenance=dataset.provenance))
    evidence = open_model_next_history.build_evidence(dataset)
    groups = open_model_strata.subsets(dataset.grid)
    source = read(ARCHIVED_BRANCH / 'event.json')
    if not source['executed'] or source['root_parent'] != open_model.BASE:
        raise ValueError('Only the previously executed standalone RSSI branch can be loaded')
    open_model.register_candidate(dataset, ARCHIVED_BRANCH.parent, source)
    for _, frames in dataset.tasks:
        for frame in frames:
            frame['candidate_control'][BRANCH] = frame['candidate_control'].pop(source['id'])
    evidence['score-only-layout-motion-strata'] = open_model_strata.summaries(dataset.grid,
        {'adaptive': dataset.control_positions['adaptive'], 'confidence03': dataset.control_positions[next_model.BASE]}, groups)
    state = dict(evidence=evidence, parents={open_model.BASE: open_model.BASE, BRANCH: BRANCH},
                 slots_remaining_including_current=BUDGET, infrastructure_recovery_used=False, gates=LOCK['gates'],
                 primary='Task-equal S5 with abstentions as misses and a registered paired directional hypothesis.')
    output.mkdir(parents=True, exist_ok=False)
    write_new(output / 'initial-state.json', state)
    write_new(output / 'scoring-input.json', scoring)
    write_new(output / 'scoring-strata.json', groups)
    write_new(output / 'manifest.json', dict(campaign=CAMPAIGN, budget=BUDGET, lock=LOCK, protected=protected,
        scoring_sha256=file_hash(output / 'scoring-input.json'), initial_state_sha256=file_hash(output / 'initial-state.json'),
        strata_sha256=file_hash(output / 'scoring-strata.json'), selection=open_model.SELECTION, precheck_policy=PRECHECK_RULE,
        branch_event_sha256=source['event_sha256'], runtime=runtime, cli_version=cli['cli_version'],
        healthcheck_call_id=health['call_id'], prediction_inputs=list(open_model_inputs.INPUTS), provenance=dataset.provenance))
    print('Four valid proposal slots. One pre-submission format revision, open model and score-only strata.', flush=True)
    events = []
    with engine(output, groups):
        for slot in range(1, BUDGET + 1):
            event = round2.run_slot(output, slot, events, state, dataset, sandbox, protected)
            events = runner.audit_rounds(output)
            state = read(output / event['id'] / 'state_after.json')
            if not event['counted'] or event['category'] == 'experiment-interrupted':
                break
            if event['executed']:
                open_model.register_candidate(dataset, output, event)
    summary = verify(output)
    decision = summary['development_selection']
    write_new(output / 'DEVELOPMENT_SELECTION.json', decision)
    if decision['candidate']:
        write_new(output / 'DEVELOPMENT_LOCK.json', decision)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    start_parser, review_parser = sub.add_parser('start'), sub.add_parser('review')
    for command in (start_parser, review_parser):
        command.add_argument('--output', type=Path, required=True)
    for name in ('docker-exe', 'docker-endpoint', 'image-id'):
        start_parser.add_argument(f'--{name}', required=True)
    args = parser.parse_args()
    if args.command == 'review':
        print(canonical(verify(args.output)))
        return
    with tempfile.TemporaryDirectory(prefix='v5ble-open-next-') as tmp:
        scratch = Path(tmp)
        config = scratch / 'docker'
        config.mkdir()
        sandbox = DockerRunner(args.docker_exe, config, args.docker_endpoint, args.image_id, LOCK['budgets'])
        print(canonical(start(args.output, scratch, sandbox)))


if __name__ == '__main__':
    main()
