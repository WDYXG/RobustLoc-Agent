"""v5-BLE controller. An explicit development command is required to spend slots."""
import argparse
from copy import deepcopy
import gzip
import json
from pathlib import Path
import subprocess
import tempfile
from time import perf_counter

from v5.researcher import codex_client
from v5.researcher.io import ROOT, canonical, check_hashes, digest, file_hash, read, write_new
from .. import audit
from .data import HERE, INPUTS, LOCK, STAGE2, load_development
from .isolation import DockerRunner, IsolationError, PROBE
from .verifier import baseline_metrics, evaluate, point, shortlist


TEXT = {'type': 'string'}
CANDIDATE_FILE = 'candidate/candidate.py'
FROZEN_PARENTS = tuple(name for name in LOCK['controls'] if name != 'centre')
PROPOSAL_FIELDS = ('research_question', 'hypothesis', 'mechanism', 'verification_plan', 'failure_criterion')
API = """Implement Python source defining create(setup), returning a fresh object with step(frame).
step returns [x,y] in meters or None. One response per tick. Use Python's standard library.
setup always contains anchors_xyz_m, target_z_m, step_s and window_s and contains calibration
only if requested (intercepts_dbm, slope_db_per_decade, sigma_r_db).
frame always contains elapsed_s since the first grid tick of this task. Optional inputs:
- packet_updates: newly available observations (recorded_s, available_s, beacon_id, rssi_dbm).
  Both clocks are relative to this task's first grid tick and equal for this dataset. The archive
  has no separate delivery timestamp. At first tick these are the common window warm-up packets.
- window_ranges: common 10 s per-anchor summaries with beacon_id, packets, median_rssi_dbm,
  latest_age_s, median_age_s, slant_range_m and scale_m.
- current_fix: current 3D-slant Cauchy+MAD result (position, reason, age_s, position_sd).
- frozen_parent: the selected frozen ancestor's current output, in the same result format.
The controller starts a separate offline container per task. No filesystem data, secrets, network,
labels, absolute clock, future packets or code writes. Use deterministic computations.
"""


def object_schema(properties):
    return dict(type='object', properties=properties, required=list(properties), additionalProperties=False)


def proposal_schema(parents, evidence):
    return object_schema({key: TEXT for key in PROPOSAL_FIELDS} | dict(
        parent={'type': 'string', 'enum': list(parents)},
        failure_evidence={'type': 'array', 'items': {'type': 'string', 'enum': list(evidence)}},
        allowed_inputs={'type': 'array', 'items': {'type': 'string', 'enum': list(INPUTS)}}))


def check_proposal(proposal, parents, evidence):
    if not isinstance(proposal, dict) or set(proposal) != set(proposal_schema(parents, evidence)['required']):
        raise ValueError('Proposal must contain exactly the requested object fields')
    for key in PROPOSAL_FIELDS:
        if not isinstance(proposal[key], str) or not 0 < len(proposal[key].strip()) <= 4000:
            raise ValueError(f'Invalid proposal field: {key}')
    if not isinstance(proposal['parent'], str) or proposal['parent'] not in parents:
        raise ValueError('Unknown parent')
    for key, allowed in [('allowed_inputs', INPUTS), ('failure_evidence', evidence)]:
        values = proposal[key]
        if (not isinstance(values, list) or any(not isinstance(v, str) or v not in allowed for v in values)
                or len(set(values)) != len(values) or (key == 'failure_evidence' and not values)):
            raise ValueError(f'Invalid proposal field: {key}')


def model_call(path, prompt, schema, timeout):
    path.mkdir(exist_ok=False)
    write_new(path / 'schema.json', schema)
    with (path / 'prompt.txt').open('x', encoding='utf-8') as stream:
        stream.write(prompt)
    result, meta = codex_client.propose(prompt, path, path / 'schema.json', timeout)
    write_new(path / 'runtime.json', meta)
    try:
        codex_client.verify_receipt(path, result, meta)
    except (KeyError, TypeError, ValueError, OSError) as exc:
        write_new(path / 'receipt_rejected.json', dict(reason=str(exc)))
        raise ValueError('Provider receipt failed verification') from exc
    return result


def proposal_prompt(state):
    return ("Select the next research question about real moving BLE localization from this development "
            "state. Propose one falsifiable hypothesis with one substantive algorithmic mechanism and "
            "one parent. Cite available evidence keys, describe the paired test and explain what result "
            "would disconfirm the hypothesis. You may revise any earlier hypothesis using the recorded "
            "outcomes. There is no preselected task sequence. Avoid threshold sweeps. Propose only, do "
            "not implement or claim a verdict. Use the JSON schema.\n\n" + API + '\n' + canonical(state))


def implementation_prompt(proposal, parent_code):
    return ("Implement this one mechanism and return only the JSON source field. Preserve the parent's "
            "other mechanisms. No parameter sweep. The source is data until the controller saves it as "
            "candidate.py and executes it in the restricted runner. Use only the selected inputs. "
            "You do not have access to the experiment or verifier. For an older candidate parent, reuse "
            "its code below; for a frozen parent use its unmodified per-frame output via frozen_parent "
            "if declared, or document from the proposal how the component is replaced.\n\n" + API +
            '\nVerified proposal:\n' + canonical(proposal) + '\nParent source, if any:\n' + (parent_code or ''))


def frame_set(setup, frames, proposal, root_parent):
    selected = set(proposal['allowed_inputs'])
    public_setup = {k: deepcopy(v) for k, v in setup.items() if k != 'calibration' or k in selected}
    public_frames = []
    for frame in frames:
        public = {'elapsed_s': frame['elapsed_s']}
        for name in selected - {'calibration', 'frozen_parent'}:
            public[name] = frame[name]
        if 'frozen_parent' in selected:
            public['frozen_parent'] = frame['control'][root_parent]
        public_frames.append(deepcopy(public))
    return public_setup, public_frames


def execute(runner, data, candidate, proposal, root_parent):
    trace = []
    receipts = []
    for task, frames in data.tasks:
        setup, visible = frame_set(data.setup, frames, proposal, root_parent)
        for frame in visible:
            if any(packet['available_s'] > frame['elapsed_s'] or packet['recorded_s'] > packet['available_s']
                   for packet in frame.get('packet_updates', ())):
                raise ValueError('Observation availability exceeds the current output time')
        start = perf_counter()
        result = runner.run_task(candidate, setup, visible)
        # The second execution is a predeclared integrity check on the same prefix.
        prefix = max(1, len(visible) // 2)
        replay = runner.run_task(candidate, setup, visible[:prefix])
        if replay != result[:prefix]:
            raise IsolationError('Candidate failed fresh-process prefix reproducibility')
        trace.extend(dict(task=task, t_s=frame['t_s'], position=point(xy))
                     for frame, xy in zip(frames, result, strict=True))
        receipts.append(dict(task=task, count=len(frames), prefix=prefix,
                             input_sha256=digest(dict(setup=setup, frames=visible)),
                             prefix_output_sha256=digest(replay), wall_seconds=perf_counter() - start))
    return trace, receipts


def hashes(path, exclude=()):
    return {p.relative_to(path).as_posix(): file_hash(p) for p in sorted(path.rglob('*'))
            if p.is_file() and p.name not in exclude and '__pycache__' not in p.parts}


def source_hashes():
    files = [p for p in HERE.iterdir() if p.is_file() and p.suffix in {'.py', '.md', '.json'}]
    files += [ROOT / 'v5/researcher' / name for name in ('io.py', 'codex_client.py')]
    files += [STAGE2 / name for name in ('manifest.json', 'calibration.json', 'metrics.json', 'predictions.jsonl.gz')]
    return {p.relative_to(ROOT).as_posix(): file_hash(p) for p in files}


def audit_rounds(output):
    events, previous = [], None
    for slot, folder in enumerate(sorted(output.glob('round-*')), 1):
        if folder.name != f'round-{slot:02d}' or slot > LOCK['rounds']:
            raise ValueError('Unexpected round directory')
        event = read(folder / 'event.json')
        claimed = dict(event)
        chain = claimed.pop('event_sha256')
        if (event['slot'] != slot or event['id'] != folder.name or event['previous'] != previous or
                chain != digest(claimed) or event['artifacts'] != hashes(folder, ('event.json',))):
            raise ValueError(f'Round integrity mismatch: {folder.name}')
        events.append(event)
        previous = chain
    return events


def check_scoring_origin(scoring, manifest):
    """Independently match saved scoring inputs to the pinned stage-2 artifacts."""
    if file_hash(STAGE2 / 'manifest.json') != LOCK['phase2_manifest_sha256']:
        raise ValueError('Frozen stage-2 manifest changed')
    phase2_manifest = read(STAGE2 / 'manifest.json')
    for name, expected in phase2_manifest['output_sha256'].items():
        if file_hash(STAGE2 / name) != expected:
            raise ValueError(f'Frozen stage-2 artifact changed: {name}')
    if (manifest['provenance']['inputs'] != phase2_manifest['inputs'] or
            manifest['provenance']['dataset_commit'] != phase2_manifest['dataset_commit'] or
            manifest['provenance']['calibration_sha256'] != phase2_manifest['output_sha256']['calibration.json']):
        raise ValueError('Scoring provenance disagrees with stage 2')
    with gzip.open(STAGE2 / 'predictions.jsonl.gz', 'rt', encoding='utf-8') as stream:
        archived = [r for line in stream if (r := json.loads(line))['width_s'] == LOCK['window_s']]
    if len(archived) != len(scoring['grid']) or set(scoring['positions']) != set(LOCK['controls']):
        raise ValueError('Scoring grid or comparison set differs from stage 2')
    for index, (actual, expected) in enumerate(zip(scoring['grid'], archived, strict=True)):
        if expected['date'] != LOCK['dates']['development'] or actual != dict(
                task=expected['task'], t_s=expected['t_s'], truth=expected['truth_xy_m'],
                beacon_count=expected['beacon_count']):
            raise ValueError('Scoring reference does not match the archived development grid')
        if any(scoring['positions'][name][index] != expected['estimates'][name]['position']
               for name in LOCK['controls']):
            raise ValueError('Scoring control position differs from stage 2')
    if scoring['historical'] != read(STAGE2 / 'metrics.json')['windows_s'][str(LOCK['window_s'])]['methods']:
        raise ValueError('Scoring control metrics differ from stage 2')


def check_execution(trace, receipts):
    index = 0
    seen = set()
    for receipt in receipts:
        task, count, prefix = (receipt[key] for key in ('task', 'count', 'prefix'))
        slice_ = trace[index:index + count]
        if (task in seen or len(slice_) != count or not count or prefix != max(1, count // 2) or
                any(r['task'] != task for r in slice_) or
                digest([r['position'] for r in slice_[:prefix]]) != receipt['prefix_output_sha256']):
            raise ValueError('Execution receipt does not cover the task or match the saved prefix')
        seen.add(task)
        index += count
    if index != len(trace):
        raise ValueError('Execution receipt does not cover the entire prediction grid')


def review_run(output):
    manifest = read(output / 'manifest.json')
    check_hashes(manifest['protected'])
    if manifest['lock'] != LOCK or file_hash(output / 'scoring-input.json') != manifest['scoring_sha256']:
        raise ValueError('Experiment lock or scoring evidence changed')
    scoring = read(output / 'scoring-input.json')
    check_scoring_origin(scoring, manifest)
    controls = baseline_metrics(scoring['grid'], scoring['positions'], scoring['historical'])
    events = audit_rounds(output)
    for event in events:
        folder = output / event['id']
        receipts = {}
        for role in ('proposer', 'implementation'):
            path = folder / role
            if (path / 'runtime.json').is_file() and not (path / 'receipt_rejected.json').is_file():
                value = read(path / 'verified_output.json') if (path / 'verified_output.json').is_file() else None
                codex_client.verify_receipt(path, value, read(path / 'runtime.json'))
                receipts[role] = value
        if (folder / 'predictions.json').is_file():
            if (not receipts.get('proposer') or receipts['proposer'] != event['proposal'] or
                    not receipts.get('implementation') or
                    (folder / CANDIDATE_FILE).read_bytes() != receipts['implementation']['source'].encode('utf-8')):
                raise ValueError('Candidate execution is missing matching provider receipts')
            trace = read(folder / 'predictions.json')
            check_execution(trace, read(folder / 'execution.json'))
            verdict = evaluate(scoring['grid'], trace, controls, LOCK['gates'])
            if verdict != event['verdict']:
                raise ValueError(f'Verdict does not follow from paired predictions: {event["id"]}')
        elif event['verdict']['status'] in {'accepted-development', 'rejected-development'}:
            raise ValueError('A scientific verdict requires a prediction trace')
    result = dict(slots=len(events), candidates=shortlist(events, LOCK['shortlist_limit']),
                  ledger_head=events[-1]['event_sha256'] if events else None)
    if (output / 'shortlist.json').is_file() and (len(events) != LOCK['rounds'] or
                                                read(output / 'shortlist.json') != result):
        raise ValueError('Final shortlist disagrees with the ledger')
    return result


def run_round(output, slot, events, data, sandbox, protected):
    round_id = f'round-{slot:02d}'
    folder = output / round_id
    folder.mkdir(exist_ok=False)
    parents = {name: name for name in FROZEN_PARENTS}
    parents.update({e['id']: e['root_parent'] for e in events if e['executed']})
    evidence = data.evidence | {e['id']: {k: e[k] for k in ('proposal', 'verdict')} for e in events}
    state = dict(evidence=evidence, parents=parents, slots_remaining_including_current=LOCK['rounds'] - slot + 1,
                 gates=LOCK['gates'], primary='task-equal S5; null output fails; task boundaries are fixed')
    write_new(folder / 'state.json', state)
    proposal = root_parent = None
    executed = False
    stage = 'proposer'
    start = perf_counter()
    try:
        proposer = folder / 'proposer'
        proposal = model_call(proposer, proposal_prompt(state), proposal_schema(parents, evidence),
                              LOCK['budgets']['proposal_s'])
        if proposal is None:
            raise ValueError('No verified CLI proposal')
        write_new(proposer / 'verified_output.json', proposal)
        stage = 'proposal-validation'
        check_proposal(proposal, parents, evidence)
        if any(e['proposal'] == proposal for e in events):
            raise ValueError('Exact proposal duplicates an earlier slot')
        root_parent = parents[proposal['parent']]
        parent_path = output / proposal['parent'] / CANDIDATE_FILE
        parent_code = parent_path.read_text(encoding='utf-8') if proposal['parent'] not in FROZEN_PARENTS else None
        stage = 'implementation'
        implementation = folder / 'implementation'
        built = model_call(implementation, implementation_prompt(proposal, parent_code),
                           object_schema({'source': TEXT}), LOCK['budgets']['implementation_s'])
        if built is None:
            raise ValueError('No verified implementation receipt')
        write_new(implementation / 'verified_output.json', built)
        source = built.get('source') if isinstance(built, dict) and set(built) == {'source'} else None
        if not isinstance(source, str) or not 0 < len(source.encode('utf-8')) <= LOCK['budgets']['source_bytes']:
            raise ValueError('Invalid source payload')
        candidate = folder / CANDIDATE_FILE
        candidate.parent.mkdir()
        with candidate.open('x', encoding='utf-8', newline='') as stream:
            stream.write(source)
        if any(e['artifacts'].get(CANDIDATE_FILE) == file_hash(candidate) for e in events):
            raise ValueError('Candidate source duplicates an earlier slot')
        check_hashes(protected)
        audit_rounds_before(output, events, folder)
        stage = 'execution'
        predictions, receipts = execute(sandbox, data, candidate, proposal, root_parent)
        stage = 'verification'
        check_execution(predictions, receipts)
        verdict = evaluate(data.grid, predictions, data.controls, LOCK['gates'])
        write_new(folder / 'predictions.json', predictions)
        write_new(folder / 'execution.json', receipts)
        executed = True
    except (IsolationError, ValueError, OSError, OverflowError) as exc:
        verdict = dict(status='slot-failed', stage=stage, reason=str(exc))
    check_hashes(protected)
    audit_rounds_before(output, events, folder)
    event = dict(slot=slot, id=round_id, previous=events[-1]['event_sha256'] if events else None,
                 artifacts=hashes(folder), proposal=proposal, root_parent=root_parent, executed=executed,
                 verdict=verdict, wall_seconds=perf_counter() - start)
    event['event_sha256'] = digest(event)
    write_new(folder / 'event.json', event)
    return event


def audit_rounds_before(output, events, current):
    expected = {output / e['id'] for e in events} | {current}
    if set(output.glob('round-*')) != expected:
        raise ValueError('Round directories changed')
    for event in events:
        folder = output / event['id']
        if event != read(folder / 'event.json') or event['artifacts'] != hashes(folder, ('event.json',)):
            raise ValueError('Previous round contents changed')


def preflight(sandbox, scratch):
    probe = scratch / 'probe.py'
    with probe.open('x', encoding='utf-8', newline='\n') as stream:
        stream.write(PROBE)
    return sandbox.preflight(probe)


def start_development(args, scratch, sandbox):
    if args.output.exists():
        raise FileExistsError('Development requires a new run directory; a slot may never be replayed')
    isolation_receipt = preflight(sandbox, scratch)
    cli = codex_client.preflight()
    if not cli['authenticated']:
        raise RuntimeError('No authenticated Codex CLI; no research slots were opened')
    protected = source_hashes() | read(STAGE2 / 'manifest.json')['reference_sha256_by_path']
    check_hashes(protected)
    if args.source_repo:
        repo = args.source_repo
    else:
        repo = scratch / 'source'
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        audit.git(repo, 'remote', 'add', 'origin', audit.REMOTE + '.git')
        audit.git(repo, 'config', 'remote.origin.promisor', 'true')
        audit.git(repo, 'config', 'remote.origin.partialclonefilter', 'blob:none')
        audit.git(repo, 'fetch', '--quiet', '--depth=1', '--filter=blob:none', 'origin', audit.COMMIT)
    data = load_development(repo)
    args.output.mkdir(parents=True, exist_ok=False)
    scoring = args.output / 'scoring-input.json'
    write_new(scoring, dict(grid=data.grid, positions=data.control_positions, historical=data.historical_metrics))
    write_new(args.output / 'manifest.json', dict(lock=LOCK, protected=protected,
              scoring_sha256=file_hash(scoring), provenance=data.provenance, runtime=isolation_receipt,
              cli_version=cli['cli_version']))
    events = []
    for slot in range(1, LOCK['rounds'] + 1):
        if read(args.output / 'manifest.json')['scoring_sha256'] != file_hash(scoring):
            raise RuntimeError('Run scoring evidence changed')
        events.append(run_round(args.output, slot, events, data, sandbox, protected))
    result = review_run(args.output)
    write_new(args.output / 'shortlist.json', result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('show-lock', help='Display the frozen protocol without models or data')
    review = commands.add_parser('review', help='Recompute verdicts from saved evidence only')
    review.add_argument('--output', type=Path, required=True)
    for command in ('check-isolation', 'start-development'):
        runtime = commands.add_parser(command)
        runtime.add_argument('--docker-exe', required=True)
        runtime.add_argument('--docker-endpoint', required=True)
        runtime.add_argument('--image-id', required=True)
        if command == 'start-development':
            runtime.add_argument('--source-repo', type=Path)
            runtime.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.command == 'show-lock':
        print(canonical(LOCK))
    elif args.command == 'review':
        print(canonical(review_run(args.output)))
    else:
        with tempfile.TemporaryDirectory(prefix='v5ble-') as temp:
            scratch = Path(temp)
            docker_config = scratch / 'docker'
            docker_config.mkdir()
            sandbox = DockerRunner(args.docker_exe, docker_config, args.docker_endpoint,
                                   args.image_id, LOCK['budgets'])
            result = preflight(sandbox, scratch) if args.command == 'check-isolation' else (
                start_development(args, scratch, sandbox))
            print(canonical(result))


if __name__ == '__main__':
    main()
