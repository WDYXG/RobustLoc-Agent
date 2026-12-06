"""Use V5 to select and test open BLE models on the frozen development replay."""
import argparse
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
import subprocess
import tempfile

from v5.researcher.io import ROOT, canonical, check_hashes, file_hash, read, write_new
from .. import audit
from . import next_continuation, next_model, open_model_history, open_model_inputs, round2
from . import round2_diagnostics, runner, transport_v2
from .data import LOCK, STAGE2
from .isolation import DockerRunner
from .round2_data import load_development
from .verifier import paired_positions


CAMPAIGN = 'open-ble-model-discovery-v1'
BUDGET = 4
BASE = 'standalone'
REFERENCES = (*LOCK['controls'], 'slot03', next_model.BASE)
SELECTION = 'historical gates; higher S5 without regression on S10, coverage, CEP90 or RMSE versus confidence03'


def proposal_prompt(state):
    return ('Select the next unresolved question in indoor BLE localization from the evidence below. '
            'Propose one falsifiable mathematical modeling hypothesis and one coherent mechanism. '
            'You decide the observation model, estimator, solver and temporal state if relevant. '
            'No research topic or sequence has been assigned. Start from the BLE observations or '
            'select an already executed candidate in this campaign if you can isolate a causal change. '
            'Archived estimators are score-only references. State the modeling assumptions, '
            'the operational prediction, the concrete paired experiment using the frozen task grid, '
            'and an observation that would disconfirm your hypothesis. Cite the specific evidence keys '
            'including failed hypotheses when relevant. Declare the primary scope, metric, reference '
            'and direction via hypothesis_check. All 5 m and 10 m misses include abstentions. '
            'Separate numerical development support from proof and generalization. An infrastructure '
            'failure does not count as an experiment. Your role ends at the structured proposal.\n\n'
            + runner.API + '\n\n' + canonical(state))


def implementation_prompt(proposal, parent_source):
    return (runner.API + '\nImplement the one declared mechanism. Build its own estimator from declared '
            'observations if standalone. For a derived candidate, the optional candidate_parent value '
            'is the named new candidate position on this tick. Only the controller runs experiments. '
            'Return the source, parameters_json and implementation_notes. Declare all model settings '
            'with one literal top-level PARAMETERS dictionary and give the identical JSON object in '
            'parameters_json. Notes must connect the objective, state transition, observation contract '
            'and fallback, as relevant, to the source. Respect the declared experiment and prohibit '
            'tuning against scores, embedding coordinates inferred from labels, or inspecting files.\n'
            'Verified proposal:\n' + canonical(proposal) + '\nDeclared new parent source, if any:\n'
            + (parent_source or ''))


_check_proposal = round2.check_proposal
_schema_for = round2.schema_for
_hypothesis_result = round2.hypothesis_result


def schema_for(state):
    schema = _schema_for(state)
    references = schema['properties']['hypothesis_check']['properties']['reference']['enum']
    references.extend(parent for parent in state['parents'] if parent != BASE)
    return schema


def check_proposal(proposal, state):
    _check_proposal(proposal, state)
    open_model_inputs.check_inputs(proposal)


def next_state(state, event):
    updated = deepcopy(state)
    metrics = event['verdict'].get('candidate', {})
    evidence = dict(proposal=event['proposal'], category=event['category'], verdict=event['verdict']['status'],
                    hypothesis_outcome=event['hypothesis'], failure=event['verdict'].get('reason'),
                    metrics={key: metrics[key] for key in round2.METRICS if key in metrics})
    if event['executed']:
        diagnostics = event['diagnostics']
        evidence.update(
            parent=event['root_parent'],
            comparison=event['verdict']['confidence03_comparison'],
            paired_at_5m=diagnostics['overall'][next_model.BASE]['at_5m'],
            task_s5_deltas={str(row['task']): row['references'][next_model.BASE]['delta_s5']
                           for row in diagnostics['per_task']},
            sparse=diagnostics['sparse_lt3']['paired'][next_model.BASE])
        updated['parents'][event['id']] = event['id']
    updated['evidence'][event['id']] = evidence
    updated['slots_remaining_including_current'] -= int(event['counted'])
    updated['infrastructure_recovery_used'] = event['infrastructure_recovery_used']
    return updated


def register_candidate(dataset, output, event):
    trace = read(output / event['id'] / 'predictions.json')
    positions = paired_positions(dataset.grid, trace)
    keyed = {(row['task'], row['t_s']): point for row, point in zip(dataset.grid, positions, strict=True)}
    for task, frames in dataset.tasks:
        for frame in frames:
            frame.setdefault('candidate_control', {})[event['id']] = keyed[task, frame['t_s']]


def previous_bodies(events):
    return {event['artifacts'].get(runner.CANDIDATE_FILE) for event in events} | {
        file_hash(path) for folder in open_model_history.protected_history_paths()
        for path in folder.glob(f'round-*/{runner.CANDIDATE_FILE}')}


@contextmanager
def engine(output):
    def hypothesis_result(proposal, grid, trace, controls):
        reference = proposal['hypothesis_check']['reference']
        if reference in REFERENCES:
            return _hypothesis_result(proposal, grid, trace, controls)
        archived = paired_positions(grid, read(output / reference / 'predictions.json'))
        return _hypothesis_result(proposal, grid, trace, controls | {reference: archived})

    bindings = ((runner, 'INPUTS', open_model_inputs.INPUTS), (runner, 'API', open_model_inputs.API),
                (runner, 'FROZEN_PARENTS', (BASE,)), (runner, 'frame_set', open_model_inputs.frame_set),
                (runner, 'check_scoring_origin', next_model.scoring_origin), (round2, 'BUDGET', BUDGET),
                (round2, 'REFERENCE', REFERENCES), (round2_diagnostics, 'REFERENCES', REFERENCES),
                (round2, 'prompt_for', proposal_prompt), (round2, 'check_proposal', check_proposal),
                (round2, 'schema_for', schema_for), (round2, 'hypothesis_result', hypothesis_result),
                (round2, 'implementation_prompt', implementation_prompt), (round2, 'next_state', next_state),
                (round2, 'previous_bodies', previous_bodies), (round2, 'evaluate', next_model.evaluate))
    originals = [(module, attr, getattr(module, attr)) for module, attr, _ in bindings]
    try:
        for module, attr, value in bindings:
            setattr(module, attr, value)
        yield
    finally:
        for module, attr, value in reversed(originals):
            setattr(module, attr, value)


def decision(output, summary):
    selected = next_model.selected(output, summary)
    if selected['candidate']:
        by_name = {event['id']: event for event in runner.audit_rounds(output)}
        lineage = []
        name = selected['candidate']
        while name != BASE:
            event = by_name[name]
            source = output / name / runner.CANDIDATE_FILE
            spec = source.with_name('spec.json')
            lineage.append(dict(candidate=name, parent=event['root_parent'], event_sha256=event['event_sha256'],
                source=source.resolve().relative_to(ROOT).as_posix(), source_sha256=file_hash(source),
                spec_sha256=file_hash(spec)))
            name = event['root_parent']
        selected['lineage'] = list(reversed(lineage))
    return selected


def inspect_events(output):
    allowed = {BASE}
    executed = []
    for event in runner.audit_rounds(output):
        if event['executed']:
            parent = event['proposal']['parent']
            if parent not in allowed or parent != event['root_parent']:
                raise ValueError('Archived execution did not use its declared root or earlier candidate')
            if 'frozen_parent' in event['proposal']['allowed_inputs']:
                raise ValueError('A historical baseline was exposed to the predictor')
            allowed.add(event['id'])
            executed.append(event)
    return dict(replayed=len(executed), standalone_experiments=sum(e['root_parent'] == BASE for e in executed),
                supported_hypotheses=sum(e['hypothesis']['status'] == 'supported' for e in executed))


def verify(output):
    manifest = read(output / 'manifest.json')
    dev = read(STAGE2 / 'manifest.json')['inputs']['development']['path']
    if (manifest['campaign'] != CAMPAIGN or manifest['provenance']['raw_csv_reads'] != [dev]
            or manifest['selection'] != SELECTION or manifest['prediction_inputs'] != list(open_model_inputs.INPUTS)):
        raise ValueError('Campaign scope, selection, or observation contract changed')
    diagnostics = inspect_events(output)
    with engine(output):
        summary = round2.verify_run(output)
    outcome = decision(output, summary)
    for name in ('DEVELOPMENT_SELECTION.json', 'DEVELOPMENT_LOCK.json'):
        path = output / name
        if path.exists() and (read(path) != outcome or (name == 'DEVELOPMENT_LOCK.json' and not outcome['candidate'])):
            raise ValueError('Archived development decision or lock does not reproduce')
    return summary | {'development_selection': outcome, **diagnostics}


def start(output, scratch, sandbox):
    if output.exists():
        raise FileExistsError('Choose a new write-once run directory')
    result, health = transport_v2.recover(next_continuation.HEALTH)
    if result != {'result': 'ok'}:
        raise ValueError('Requires the real CLI health receipt')
    transport_v2.verify_receipt(next_continuation.HEALTH, result, health)
    cli = runner.codex_client.preflight()
    if not cli['authenticated']:
        raise RuntimeError('Codex CLI authentication is required')
    runtime = runner.preflight(sandbox, scratch)
    next_model.frozen_base()
    prior = read(next_continuation.CHECKPOINT / 'manifest.json')
    protected = prior['protected'] | runner.source_hashes()
    for folder in open_model_history.protected_history_paths():
        protected.update({(folder / name).relative_to(ROOT).as_posix(): digest
                          for name, digest in runner.hashes(folder).items()})
    check_hashes(protected)
    repo = scratch / 'source'
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    audit.git(repo, 'remote', 'add', 'origin', audit.REMOTE + '.git')
    audit.git(repo, 'config', 'remote.origin.promisor', 'true')
    audit.git(repo, 'config', 'remote.origin.partialclonefilter', 'blob:none')
    audit.git(repo, 'fetch', '--quiet', '--depth=1', '--filter=blob:none', 'origin', audit.COMMIT)
    dataset, _ = next_model.attach_base(load_development(repo))
    state = dict(evidence=open_model_history.build_evidence(dataset), parents={BASE: BASE},
                 gates=LOCK['gates'], slots_remaining_including_current=BUDGET, infrastructure_recovery_used=False,
                 primary='Task-equal 5 m success, plus the prespecified paired directional test of each hypothesis.')
    scoring = dict(grid=dataset.grid, positions=dataset.control_positions, historical=dataset.historical_metrics |
                   {name: dataset.controls[name] for name in ('slot03', next_model.BASE)})
    next_model.scoring_origin(scoring, dict(provenance=dataset.provenance))
    output.mkdir(parents=True, exist_ok=False)
    write_new(output / 'initial-state.json', state)
    write_new(output / 'scoring-input.json', scoring)
    write_new(output / 'manifest.json', dict(campaign=CAMPAIGN, budget=BUDGET, lock=LOCK, protected=protected,
              scoring_sha256=file_hash(output / 'scoring-input.json'), initial_state_sha256=file_hash(output / 'initial-state.json'),
              selection=SELECTION, runtime=runtime, cli_version=cli['cli_version'], healthcheck_call_id=health['call_id'],
              prediction_inputs=list(open_model_inputs.INPUTS), provenance=dataset.provenance))
    print('Open model campaign ready. Four development slots. Historical estimators are score-only.', flush=True)
    events = []
    with engine(output):
        for slot in range(1, BUDGET + 1):
            event = round2.run_slot(output, slot, events, state, dataset, sandbox, protected)
            events = runner.audit_rounds(output)
            state = read(output / event['id'] / 'state_after.json')
            if not event['counted'] or event['category'] == 'experiment-interrupted':
                break
            if event['executed']:
                register_candidate(dataset, output, event)
    summary = verify(output)
    outcome = summary['development_selection']
    write_new(output / 'DEVELOPMENT_SELECTION.json', outcome)
    if outcome['candidate']:
        write_new(output / 'DEVELOPMENT_LOCK.json', outcome)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest='command', required=True)
    start_parser = subcommands.add_parser('start')
    review_parser = subcommands.add_parser('review')
    for command in (start_parser, review_parser):
        command.add_argument('--output', type=Path, required=True)
    for name in ('docker-exe', 'docker-endpoint', 'image-id'):
        start_parser.add_argument(f'--{name}', required=True)
    args = parser.parse_args()
    if args.command == 'review':
        print(canonical(verify(args.output)))
        return
    with tempfile.TemporaryDirectory(prefix='v5ble-open-model-') as tmp:
        scratch = Path(tmp)
        config = scratch / 'docker'
        config.mkdir()
        sandbox = DockerRunner(args.docker_exe, config, args.docker_endpoint, args.image_id, LOCK['budgets'])
        print(canonical(start(args.output, scratch, sandbox)))


if __name__ == '__main__':
    main()
