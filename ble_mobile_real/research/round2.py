"""Four-slot v5-BLE campaign with write-once transport and development-only input."""
import argparse
import ast
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import tempfile
from time import perf_counter

from v5.researcher.io import ROOT, canonical, check_hashes, digest, file_hash, read, write_new
from .. import audit
from . import runner, transport_v2
from .data import LOCK, STAGE2
from .isolation import DockerRunner, IsolationError
from .round2_data import load_development
from .round2_diagnostics import diagnose
from .round2_history import history
from .verifier import aggregate, baseline_metrics, evaluate, paired_positions, shortlist


BUDGET = 4
PRIOR = STAGE2.parent / 'v5-ble-dev-001-continuation'
SMOKE = ROOT.parent / '.v5ble-healthcheck-001'
TEXT = runner.TEXT
EXTRA = ('difference_from_parent', 'expected_effect', 'risk')
SCOPES = ('all', 'lt3', '3-5', '6+')
METRICS = ('success5', 'success10', 'cep50_m', 'cep90_m', 'rmse_m', 'planned_coverage')
REFERENCE = ('adaptive', 'hold_12s')
IMPLEMENTATION_SCHEMA = runner.object_schema({key: TEXT for key in
                                              ('source', 'parameters_json', 'implementation_notes')})
RECEIPT_NAMES = ('proposer', 'proposer-recovery', 'implementation')


def enum(values):
    return {'type': 'string', 'enum': list(values)}


def schema_for(state):
    base = runner.proposal_schema(state['parents'], state['evidence'])['properties']
    return runner.object_schema(base | {key: TEXT for key in EXTRA} | {
        'hypothesis_check': runner.object_schema(dict(scope=enum(SCOPES), metric=enum(METRICS),
            reference=enum(REFERENCE), direction=enum(('increase', 'decrease'))))})


def check_proposal(proposal, state):
    if not transport_v2.matches_schema(proposal, schema_for(state)):
        raise ValueError('Proposal shape is invalid')
    original = proposal.keys() - {*EXTRA, 'hypothesis_check'}
    runner.check_proposal({key: proposal[key] for key in original}, state['parents'], state['evidence'])
    if any(not 0 < len(proposal[key].strip()) <= 4000 for key in EXTRA):
        raise ValueError('Missing or overlong difference, expected effect, or risk')
    prior_proposals = [record.get('proposal') for record in state['evidence'].values()
                       if isinstance(record, dict)]
    if any(p is not None and p['mechanism'].strip() == proposal['mechanism'].strip() for p in prior_proposals):
        raise ValueError('Exact algorithm mechanism repeats a prior proposal')


def prompt_for(state):
    return runner.proposal_prompt(state) + (
        '\nState the concrete difference from the listed parent, expected effects and risks. '
        'The previous six slots include both infrastructure failures and controlled algorithm results. '
        'Explain any revisit of a tested mechanism using the prior failure evidence. '
        'Select one prospective directional hypothesis_check against a frozen reference on the full grid '
        'or common beacon stratum. It is diagnostic and separate from the unchanged promotion gates. '
        'In the hypothesis, state which trace pattern motivates this intervention. The controller checks '
        'the declared endpoint and all the common gates. Avoid changing numbers only or assuming the '
        'reference position or a recent residual is ground truth. Choose the next question yourself.')


def implementation_prompt(proposal, parent_source):
    return (runner.API + '\nImplement this verified proposal as one mechanism. Use only its declared inputs. '
        'Keep the frozen parent unchanged, and use frozen_parent where declared. '
        'For a previous candidate parent, use the supplied parent source as reference. '
        'The response schema uses source, parameters_json, implementation_notes. '
        'At module scope put a single Python literal assignment PARAMETERS = {...}. Put all algorithm '
        'settings in that mapping and consume them from the mapping. Return the same mapping serialized '
        'as a JSON object string in parameters_json, using string keys and JSON-compatible values. '
        'In implementation_notes explicitly map the one proposed mechanism, input fields, and fallback '
        'to the source. Preserve the parent behavior outside the proposed change. No extra experiment.\n'
        'Verified proposal:\n' + canonical(proposal) + '\nParent source, if any:\n' + (parent_source or ''))


def implementation_spec(proposal, built):
    source = built['source']
    if not 0 < len(source.encode('utf-8')) <= LOCK['budgets']['source_bytes']:
        raise ValueError('Candidate source violates the frozen size limit')
    tree = ast.parse(source)
    assignments = [node.value for node in tree.body if isinstance(node, ast.Assign) and
                   any(isinstance(target, ast.Name) and target.id == 'PARAMETERS' for target in node.targets)]
    if len(assignments) != 1:
        raise ValueError('A single top-level literal PARAMETERS mapping is required')
    declared = json.loads(built['parameters_json'])
    if not isinstance(declared, dict) or canonical(declared) != canonical(ast.literal_eval(assignments[0])):
        raise ValueError('Recorded and implemented parameters differ')
    if not built['implementation_notes'].strip():
        raise ValueError('The implementation must map the proposal to its code')
    return dict(parent=proposal['parent'], proposal_sha256=digest(proposal), parameters=declared,
                implementation_notes=built['implementation_notes'])


def run_call(directory, prompt, schema, timeout):
    result, meta = transport_v2.call(prompt, directory, schema, timeout)
    if not meta.get('pending'):
        transport_v2.verify_receipt(directory, result, meta)
    if result is not None:
        write_new(directory / 'verified_output.json', result)
    return result, meta


def incomplete_proposal(meta):
    return (meta['status'] == 'failed' and meta['returncode'] == 0 and
            meta['completed_turns'] == 1 and bool(meta['usage']) and not meta['unexpected_tool_items'] and
            (meta['error'].startswith('Final structured output') or
             meta['error'].startswith('Final output does not satisfy')))


def proposer(folder, state):
    inherited = state['infrastructure_recovery_used']
    for name in ('proposer', 'proposer-recovery'):
        result, meta = run_call(folder / name, prompt_for(state), schema_for(state), LOCK['budgets']['proposal_s'])
        if result is not None:
            return result, name, inherited, None
        if incomplete_proposal(meta):
            return None, None, inherited, dict(category='invalid-proposal', reason=meta['error'])
        if inherited or meta.get('pending') or meta['status'] == 'interrupted':
            kind = 'experiment-interrupted' if meta.get('pending') or meta['status'] == 'interrupted' else 'cli-infrastructure-failure'
            return None, None, inherited, dict(category=kind, reason=meta['error'])
        inherited = True
        print(f'{folder.name}: proposer infrastructure failure, using the single controlled recovery', flush=True)
    raise AssertionError('Unreachable recovery state')


def hypothesis_result(proposal, grid, trace, controls):
    check = proposal['hypothesis_check']
    full = paired_positions(grid, trace)
    scope = check['scope']
    if scope == 'all':
        indexes = range(len(grid))
    else:
        select = {'lt3': lambda n: n < 3, '3-5': lambda n: 3 <= n <= 5, '6+': lambda n: n >= 6}[scope]
        indexes = [i for i, row in enumerate(grid) if row['truth'] is not None and select(row['beacon_count'])]
    sample = [grid[i] for i in indexes]
    metric = check['metric']
    if sample:
        baseline = aggregate(sample, [controls[check['reference']][i] for i in indexes])[metric]
        candidate = aggregate(sample, [full[i] for i in indexes])[metric]
    else:
        baseline = candidate = None
    improvement = None if baseline is None or candidate is None else (
        candidate - baseline if check['direction'] == 'increase' else baseline - candidate)
    return dict(check=check, candidate=candidate, baseline=baseline, directional_gain=improvement,
                scoreable_ticks=sum(row['truth'] is not None for row in sample),
                status='unresolved' if improvement is None else 'supported' if improvement > 0 else 'not-supported')


def costs(folder):
    calls = []
    for role in RECEIPT_NAMES:
        path = folder / role
        if not (path / 'invocation.json').exists():
            continue
        invocation = read(path / 'invocation.json')
        if (path / 'runtime.json').exists():
            meta = read(path / 'runtime.json')
            result = read(path / 'verified_output.json') if (path / 'verified_output.json').exists() else None
            # A controller interrupt may occur between transport sealing and verified-output materialization.
            if result is None and meta['status'] == 'completed':
                result = read(path / 'model_output.json')
            transport_v2.verify_receipt(path, result, meta)
        else:
            meta = dict(status='interrupted', wall_seconds=None, usage=[], dollar_cost=None)
        calls.append(dict(role=role, call_id=invocation['call_id'], status=meta['status'],
                          wall_seconds=meta['wall_seconds'], usage=meta['usage'], dollar_cost=meta['dollar_cost']))
    return calls


def initial_state(dataset, prior):
    evidence = dataset.evidence | {f'prior-{name}': value for name, value in prior.items() if name.startswith('round-')}
    source = {name: value for name, value in prior.items() if not name.startswith('round-')}
    return dict(evidence=evidence, prior=source,
                parents={name: name for name in runner.FROZEN_PARENTS} |
                        {'prior-round-05': 'adaptive', 'prior-round-06': 'adaptive'},
                slots_remaining_including_current=BUDGET, infrastructure_recovery_used=False,
                gates=LOCK['gates'], primary='task-equal S5; null output fails; recorded task grid is fixed')


def entry_from(event):
    return {key: event[key] for key in ('proposal', 'verdict', 'hypothesis', 'diagnostics', 'category')}


def next_state(state, event):
    updated = deepcopy(state)
    updated['evidence'][event['id']] = entry_from(event)
    if event['executed']:
        updated['parents'][event['id']] = event['root_parent']
    updated['slots_remaining_including_current'] -= int(event['counted'])
    updated['infrastructure_recovery_used'] = event['infrastructure_recovery_used']
    return updated


def parent_file(name, output):
    return (PRIOR / name.removeprefix('prior-') if name.startswith('prior-') else output / name) / runner.CANDIDATE_FILE


def previous_bodies(events):
    return {event['artifacts'].get(runner.CANDIDATE_FILE) for event in events} | {
        file_hash(parent_file(name, PRIOR)) for name in ('prior-round-05', 'prior-round-06')}


def write_event(folder, state, event):
    write_new(folder / 'state_after.json', next_state(state, event))
    event['artifacts'] = runner.hashes(folder)
    event['event_sha256'] = digest(event)
    write_new(folder / 'event.json', event)


def run_slot(output, slot, events, state, dataset, sandbox, protected):
    folder = output / f'round-{slot:02d}'
    folder.mkdir(exist_ok=False)
    write_new(folder / 'state.json', state)
    start = perf_counter()
    event = dict(slot=slot, id=folder.name, previous=events[-1]['event_sha256'] if events else None,
                 counted=False, executed=False, proposal=None, proposer_role=None, root_parent=None,
                 diagnostics=None, hypothesis=None, infrastructure_recovery_used=state['infrastructure_recovery_used'])
    stage = 'proposer'
    try:
        proposal, role, recovery_used, failure = proposer(folder, state)
        event.update(proposal=proposal, counted=proposal is not None, proposer_role=role,
                     infrastructure_recovery_used=recovery_used)
        if failure:
            event.update(category=failure['category'], verdict=dict(status='slot-paused', **failure))
        else:
            stage = 'proposal-validation'
            check_proposal(proposal, state)
            parent = proposal['parent']
            event['root_parent'] = state['parents'][parent]
            parent_source = None if parent in runner.FROZEN_PARENTS else parent_file(parent, output).read_text(encoding='utf-8')
            stage = 'implementation'
            built, meta = run_call(folder / 'implementation', implementation_prompt(proposal, parent_source),
                                  IMPLEMENTATION_SCHEMA, LOCK['budgets']['implementation_s'])
            if built is None:
                raise ValueError(meta['error'])
            candidate = folder / runner.CANDIDATE_FILE
            candidate.parent.mkdir()
            with candidate.open('xb') as stream:
                stream.write(built['source'].encode('utf-8'))
            spec = implementation_spec(proposal, built)
            code_hash = file_hash(candidate)
            write_new(candidate.parent / 'spec.json', spec | {'source_sha256': code_hash})
            if code_hash in previous_bodies(events):
                raise ValueError('Candidate duplicates previously saved source bytes')
            check_hashes(protected)
            runner.audit_rounds_before(output, events, folder)
            stage = 'paired-execution'
            trace, receipts = runner.execute(sandbox, dataset, candidate, proposal, event['root_parent'])
            write_new(folder / 'predictions.json', trace)
            write_new(folder / 'execution.json', receipts)
            stage = 'independent-verification'
            event['verdict'] = evaluate(dataset.grid, trace, dataset.controls, LOCK['gates'])
            event['diagnostics'] = diagnose(dataset.grid, trace, dataset.control_positions)
            event['hypothesis'] = hypothesis_result(proposal, dataset.grid, trace, dataset.control_positions)
            event['executed'] = True
            event['category'] = ('gate-passed' if event['verdict']['status'] == 'accepted-development' else
                                 'hypothesis-not-supported' if event['hypothesis']['status'] == 'not-supported' else
                                 'no-qualifying-development-gain')
    except KeyboardInterrupt:
        if stage == 'proposer' and not event['counted']:
            for role in ('proposer', 'proposer-recovery'):
                path = folder / role
                if not (path / 'termination.json').is_file():
                    continue
                submitted, _ = transport_v2.recover(path)
                if submitted is not None:
                    if not (path / 'verified_output.json').exists():
                        write_new(path / 'verified_output.json', submitted)
                    event.update(proposal=submitted, counted=True, proposer_role=role)
                    break
            if (folder / 'proposer-recovery').is_dir():
                event['infrastructure_recovery_used'] = True
        event.update(category='experiment-interrupted', verdict=dict(status='slot-interrupted', stage=stage,
                       reason='Controller interrupted; raw CLI evidence preserved'))
    except (IsolationError, OSError, ValueError, SyntaxError, OverflowError) as exc:
        category = {'proposer': 'cli-infrastructure-failure', 'proposal-validation': 'invalid-proposal',
                    'implementation': 'implementation-failure', 'paired-execution': 'experiment-failure',
                    'independent-verification': 'experiment-failure'}[stage]
        event.update(category=category, verdict=dict(status='slot-failed', stage=stage, reason=str(exc)))
    check_hashes(protected)
    runner.audit_rounds_before(output, events, folder)
    event['infrastructure_recovery_used'] = (state['infrastructure_recovery_used'] or
                                            (folder / 'proposer-recovery').is_dir())
    event.update(calls=costs(folder), wall_seconds=perf_counter() - start)
    write_event(folder, state, event)
    print(canonical(dict(slot=slot, counted=event['counted'], category=event['category'],
                         verdict=event['verdict']['status'], success5=event['verdict'].get('candidate', {}).get('success5'))),
          flush=True)
    return event


def verify_run(output):
    manifest = read(output / 'manifest.json')
    check_hashes(manifest['protected'])
    scoring_path = output / 'scoring-input.json'
    if (manifest['budget'] != BUDGET or manifest['lock'] != LOCK or
            manifest['scoring_sha256'] != file_hash(scoring_path) or
            manifest['initial_state_sha256'] != file_hash(output / 'initial-state.json')):
        raise ValueError('Campaign input or specification changed')
    scoring = read(scoring_path)
    runner.check_scoring_origin(scoring, manifest)
    grid, positions = scoring['grid'], scoring['positions']
    controls = baseline_metrics(grid, positions, scoring['historical'])
    state = read(output / 'initial-state.json')
    events = runner.audit_rounds(output)
    submitted = 0
    recoveries = 0
    ids = set()
    for index, event in enumerate(events):
        folder = output / event['id']
        if ((not event['counted'] or event['category'] == 'experiment-interrupted') and index != len(events) - 1):
            raise ValueError('Paused campaign must not dispatch a later slot')
        if read(folder / 'state.json') != state or event['calls'] != costs(folder):
            raise ValueError('Research-state chain or provider receipts disagree')
        receipts = {record['role']: record for record in event['calls']}
        recoveries += int((folder / 'proposer-recovery').is_dir())
        if recoveries > 1 or event['infrastructure_recovery_used'] != bool(recoveries):
            raise ValueError('Campaign exceeded its single infrastructure recovery')
        for receipt in event['calls']:
            if receipt['call_id'] in ids:
                raise ValueError('Duplicate CLI call ID')
            ids.add(receipt['call_id'])
        submitted += int(event['counted'])
        result_role = event['proposer_role']
        if event['counted'] != bool(result_role) or (result_role and
                (receipts.get(result_role, {}).get('status') != 'completed' or
                 read(folder / result_role / 'verified_output.json') != event['proposal'])):
            raise ValueError('Slot count is inconsistent with a submitted structured proposal')
        if event['executed']:
            if receipts.get('implementation', {}).get('status') != 'completed':
                raise ValueError('Executed candidate requires a complete implementation receipt')
            proposal = event['proposal']
            check_proposal(proposal, state)
            built = read(folder / 'implementation/verified_output.json')
            source = folder / runner.CANDIDATE_FILE
            if (source.read_bytes() != built['source'].encode('utf-8') or
                    read(source.parent / 'spec.json') != implementation_spec(proposal, built) |
                    {'source_sha256': file_hash(source)}):
                raise ValueError('Candidate differs from archived implementation evidence')
            trace = read(folder / 'predictions.json')
            runner.check_execution(trace, read(folder / 'execution.json'))
            if (canonical(evaluate(grid, trace, controls, LOCK['gates'])) != canonical(event['verdict']) or
                    canonical(diagnose(grid, trace, positions)) != canonical(event['diagnostics']) or
                    canonical(hypothesis_result(proposal, grid, trace, positions)) != canonical(event['hypothesis'])):
                raise ValueError('Independent candidate metrics or verdict differ')
        elif event['verdict']['status'] in ('accepted-development', 'rejected-development'):
            raise ValueError('A scientific verdict requires a complete execution')
        state = next_state(state, event)
        if canonical(state) != canonical(read(folder / 'state_after.json')):
            raise ValueError('Slot is missing its updated Research State')
    if not submitted <= BUDGET or len(events) > BUDGET:
        raise ValueError('Campaign budget exceeded')
    completed = submitted == BUDGET and events[-1]['category'] != 'experiment-interrupted'
    chosen = shortlist(events, LOCK['shortlist_limit']) if completed else []
    result = dict(status='completed' if completed else 'paused', slots=submitted, candidates=chosen,
                  ledger_head=events[-1]['event_sha256'] if events else None)
    if (output / 'shortlist.json').exists() and read(output / 'shortlist.json') != result:
        raise ValueError('Saved shortlist differs from independent verification')
    return result


def start(args, scratch, sandbox):
    output = args.output
    if output.exists():
        raise FileExistsError('Use a new campaign output directory')
    health, health_meta = transport_v2.recover(SMOKE)
    if health != {'result': 'ok'}:
        raise ValueError('Requires the previously passed health check')
    transport_v2.verify_receipt(SMOKE, health, health_meta)
    cli = runner.codex_client.preflight()
    if not cli['authenticated']:
        raise RuntimeError('Authenticated Codex CLI is required before opening any slots')
    isolation = runner.preflight(sandbox, scratch)
    prior = history(PRIOR)
    references = read(STAGE2 / 'manifest.json')['reference_sha256_by_path']
    protected = runner.source_hashes() | {path: h for path, h in references.items()
                                         if path != 'ble_mobile_real/data_manifest.json'}
    for path in (PRIOR, PRIOR.with_name('v5-ble-dev-001')):
        protected.update({(path / name).relative_to(ROOT).as_posix(): h for name, h in runner.hashes(path).items()})
    check_hashes(protected)
    repo = scratch / 'source'
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    audit.git(repo, 'remote', 'add', 'origin', audit.REMOTE + '.git')
    audit.git(repo, 'config', 'remote.origin.promisor', 'true')
    audit.git(repo, 'config', 'remote.origin.partialclonefilter', 'blob:none')
    audit.git(repo, 'fetch', '--quiet', '--depth=1', '--filter=blob:none', 'origin', audit.COMMIT)
    dataset = load_development(repo)
    output.mkdir(parents=True, exist_ok=False)
    state = initial_state(dataset, prior)
    write_new(output / 'initial-state.json', state)
    scoring = output / 'scoring-input.json'
    write_new(scoring, dict(grid=dataset.grid, positions=dataset.control_positions, historical=dataset.historical_metrics))
    write_new(output / 'manifest.json', dict(lock=LOCK, budget=BUDGET, protected=protected,
              scoring_sha256=file_hash(scoring), initial_state_sha256=file_hash(output / 'initial-state.json'),
              provenance=dataset.provenance, runtime=isolation, cli_version=cli['cli_version'],
              healthcheck_call_id=health_meta['call_id']))
    events = []
    print('Preflight complete; frozen controls reproduced; four development slots available.', flush=True)
    for slot in range(1, BUDGET + 1):
        event = run_slot(output, slot, events, state, dataset, sandbox, protected)
        events = runner.audit_rounds(output)
        state = read(output / event['id'] / 'state_after.json')
        if not event['counted'] or event['category'] == 'experiment-interrupted':
            break
    summary = verify_run(output)
    write_new(output / 'shortlist.json', summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    review = sub.add_parser('review')
    review.add_argument('--output', type=Path, required=True)
    launch = sub.add_parser('start')
    launch.add_argument('--output', type=Path, required=True)
    for flag in ('docker-exe', 'docker-endpoint', 'image-id'):
        launch.add_argument(f'--{flag}', required=True)
    args = parser.parse_args()
    if args.command == 'review':
        print(canonical(verify_run(args.output)))
    else:
        with tempfile.TemporaryDirectory(prefix='v5ble-round2-') as tmp:
            scratch = Path(tmp)
            config = scratch / 'docker'
            config.mkdir()
            sandbox = DockerRunner(args.docker_exe, config, args.docker_endpoint, args.image_id, LOCK['budgets'])
            print(canonical(start(args, scratch, sandbox)))


if __name__ == '__main__':
    main()
