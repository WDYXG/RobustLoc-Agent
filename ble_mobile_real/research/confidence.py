"""Four development-only Codex slots using the frozen Slot 03 position as parent."""
import argparse
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
import subprocess
import tempfile

from v5.researcher.io import ROOT, canonical, check_hashes, file_hash, read, write_new
from .. import audit
from . import round2, round2_diagnostics, runner, transport_v2
from .confidence_history import confidence_history
from .confidence_parent import bind_parent
from .data import LOCK, STAGE2
from .isolation import DockerRunner
from .round2_data import load_development
from .verifier import paired_positions


BASE = 'slot03'
DEVELOPMENT = STAGE2.parent / 'v5-ble-dev-002'
FINAL_LOCK = STAGE2.parent / 'v5-ble-validation-001' / 'FINAL_LOCK.json'
RUN_INPUTS = ('adaptive_fix', 'slot03_fix')
CAMPAIGN = 'confidence-development-v1'
PUBLISHED = DEVELOPMENT / 'round-03' / 'predictions.json'
METRIC_DIRECTION = {'success5': 1, 'success10': 1, 'planned_coverage': 1, 'cep90_m': -1, 'rmse_m': -1}

_previous_next_state = round2.next_state
_previous_prompt = round2.prompt_for
_previous_check = round2.check_proposal
_previous_implementation = round2.implementation_prompt
_previous_bodies = round2.previous_bodies
_frozen_frames = runner.frame_set
_frozen_scoring = runner.check_scoring_origin
_frozen_evaluate = round2.evaluate


def frame_set(setup, frames, proposal, actual_parent):
    extras = set(proposal['allowed_inputs']) & set(RUN_INPUTS)
    ordinary = proposal | {'allowed_inputs': [key for key in proposal['allowed_inputs'] if key not in extras]}
    visible_setup, visible = _frozen_frames(setup, frames, ordinary, actual_parent)
    for frame, row in zip(frames, visible, strict=True):
        for key in extras:
            name = {'adaptive_fix': 'adaptive', 'slot03_fix': BASE}[key]
            row[key] = deepcopy(frame['control'][name])
    return visible_setup, visible


def next_state(state, event):
    updated = _previous_next_state(state, event)
    if event['executed']:
        # Expose the actual previous candidate stream, never its frozen ancestor as a substitute.
        updated['parents'][event['id']] = event['id']
    return updated


def check_proposal(proposal, state):
    _previous_check(proposal, state)
    if 'frozen_parent' not in proposal['allowed_inputs']:
        raise ValueError('A confidence correction must consume the actual declared parent position')


def prompt_for(state):
    return _previous_prompt(state) + (
        '\nThis is the next development-only campaign. Study confidence-driven correction built on the '
        'locked Slot 03 tracker. Consider which observation or historical signal makes a correction '
        'trustworthy, and how evidence should affect its size or direction. Choose one mechanism and '
        'one prespecified paired test. Explicitly explain how the result could fail and any expected '
        'tradeoff among S5, S10, CEP90, RMSE and coverage. Previous failed corrections may motivate '
        'a different model, and no sequence of research topics is prescribed. The geometry, temporal '
        'and motion confidence signals are an open research space. Report any confidence quantity as '
        'a working score unless calibrated empirically. This uses only June 26 development; the two '
        'used holdouts are outside this campaign. Score improvements against Slot 03 directly.')


def implementation_prompt(proposal, parent_source):
    # The runner materializes the parent's actual stream before this implementation runs.
    return _previous_implementation(proposal, parent_source) + (
        '\nframe.frozen_parent is already the actual declared parent output. Use it directly for '
        'fallback and corrections; do not reconstruct or substitute the frozen Adaptive ancestor. '
        'The fix age, reason and position_sd annotations from Adaptive are inherited metadata, '
        'not independently calibrated confidence for the corrected position. On a null parent, '
        'output only according to the proposed model and eligible observations. Declared optional '
        'adaptive_fix and slot03_fix refer to those distinct named frozen methods.')


def no_duplicates(events):
    justified = _previous_bodies(events)
    return justified | {file_hash(folder / runner.CANDIDATE_FILE) for folder in DEVELOPMENT.glob('round-*')
                        if (folder / runner.CANDIDATE_FILE).is_file()}


def scoring_origin(scoring, manifest):
    controls = scoring['positions']
    old = {key: values for key, values in controls.items() if key != BASE}
    history = {key: values for key, values in scoring['historical'].items() if key != BASE}
    _frozen_scoring(dict(grid=scoring['grid'], positions=old, historical=history), manifest)
    parent = read(PUBLISHED)
    if paired_positions(scoring['grid'], parent) != controls[BASE]:
        raise ValueError('Slot 03 reference differs from archived predictions')
    parent_metrics = read(PUBLISHED.parent / 'event.json')['verdict']['candidate']
    if parent_metrics != scoring['historical'][BASE]:
        raise ValueError('Slot 03 metric baseline differs from the archived verdict')


def evaluate(grid, prediction, controls, gates):
    verdict = _frozen_evaluate(grid, prediction, controls, gates)
    baseline, trial = controls[BASE], verdict['candidate']
    differences = {key: None if trial[key] is None else trial[key] - baseline[key]
                   for key in METRIC_DIRECTION}
    directions = [None if delta is None else delta * METRIC_DIRECTION[key]
                  for key, delta in differences.items()]
    verdicted = verdict['status'] == 'accepted-development'
    complete = all(value is not None for value in directions)
    verdict['slot03_comparison'] = dict(
        differences=differences, above_slot03_s5=trial['success5'] > baseline['success5'],
        no_worse_all_metrics=complete and all(value >= 0 for value in directions),
        development_evidence_only=True, original_six_gates_passed=verdicted)
    return verdict


@contextmanager
def engine():
    # Archived controller bytes stay frozen. Narrow integration points are confined to this process.
    api = runner.API.replace('the selected frozen ancestor\'s current output', 'the actual declared parent\'s current output')
    api += ('Optional adaptive_fix and slot03_fix carry the named frozen methods in the same format. '
            'For any derived position, age, reason and position_sd remain inherited evidence, not a '
            'calibrated confidence for the derived position. A null pose has no inherited age or scale.\n')
    bindings = ((runner, 'INPUTS', runner.INPUTS + RUN_INPUTS), (runner, 'API', api),
                (runner, 'FROZEN_PARENTS', (BASE,)), (runner, 'frame_set', frame_set),
                (runner, 'check_scoring_origin', scoring_origin),
                (round2, 'REFERENCE', ('adaptive', 'hold_12s', BASE)),
                (round2_diagnostics, 'REFERENCES', ('hold_12s', 'adaptive', BASE)),
                (round2, 'next_state', next_state), (round2, 'prompt_for', prompt_for),
                (round2, 'check_proposal', check_proposal), (round2, 'implementation_prompt', implementation_prompt),
                (round2, 'previous_bodies', no_duplicates), (round2, 'evaluate', evaluate))
    previous = [(module, name, getattr(module, name)) for module, name, _ in bindings]
    try:
        for module, name, value in bindings:
            setattr(module, name, value)
        yield
    finally:
        for module, name, value in reversed(previous):
            setattr(module, name, value)


def register_previous_parent(dataset, folder, event):
    positions = paired_positions(dataset.grid, read(folder / 'predictions.json'))
    keyed = {(row['task'], row['t_s']): point for row, point in zip(dataset.grid, positions, strict=True)}
    for task, frames in dataset.tasks:
        for frame in frames:
            inherited = deepcopy(frame['control'][event['root_parent']])
            inherited['position'] = keyed[task, frame['t_s']]
            if inherited['position'] is None:
                inherited.update(age_s=None, position_sd=None, reason='candidate-abstained')
            frame['control'][event['id']] = inherited


def check_parent_chain(output):
    for event in runner.audit_rounds(output):
        if not event['executed']:
            continue
        declared = event['proposal']['parent']
        if event['root_parent'] != declared or 'frozen_parent' not in event['proposal']['allowed_inputs']:
            raise ValueError('Executed candidate did not receive its declared parent')
        if declared != BASE and not (output / declared / 'predictions.json').is_file():
            raise ValueError('Executed candidate used an unavailable parent')


def verify_run(output):
    manifest = read(output / 'manifest.json')
    if manifest['campaign'] != CAMPAIGN or manifest['provenance']['raw_csv_reads'] != [
            read(STAGE2 / 'manifest.json')['inputs']['development']['path']]:
        raise ValueError('Campaign or data scope changed')
    parent_sha = file_hash(FINAL_LOCK)
    if manifest['slot03_final_lock_sha256'] != parent_sha:
        raise ValueError('Published Slot 03 lock changed')
    check_parent_chain(output)
    with engine():
        return round2.verify_run(output)


def start(args, scratch, sandbox):
    output = args.output
    if output.exists():
        raise FileExistsError('Use a new independent development run directory')
    health, meta = transport_v2.recover(round2.SMOKE)
    if health != {'result': 'ok'}:
        raise ValueError('Requires the authentic CLI health receipt')
    transport_v2.verify_receipt(round2.SMOKE, health, meta)
    cli = runner.codex_client.preflight()
    if not cli['authenticated']:
        raise RuntimeError('Authenticated Codex CLI is required')
    isolation = runner.preflight(sandbox, scratch)
    history = confidence_history()
    references = read(STAGE2 / 'manifest.json')['reference_sha256_by_path']
    protected = runner.source_hashes() | {path: h for path, h in references.items()
                                         if path != 'ble_mobile_real/data_manifest.json'}
    for path in (DEVELOPMENT, round2.PRIOR, round2.PRIOR.with_name('v5-ble-dev-001')):
        protected.update({(path / name).relative_to(ROOT).as_posix(): sha for name, sha in runner.hashes(path).items()})
    protected[FINAL_LOCK.relative_to(ROOT).as_posix()] = file_hash(FINAL_LOCK)
    check_hashes(protected)
    repo = scratch / 'source'
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    audit.git(repo, 'remote', 'add', 'origin', audit.REMOTE + '.git')
    audit.git(repo, 'config', 'remote.origin.promisor', 'true')
    audit.git(repo, 'config', 'remote.origin.partialclonefilter', 'blob:none')
    audit.git(repo, 'fetch', '--quiet', '--depth=1', '--filter=blob:none', 'origin', audit.COMMIT)
    dataset, parent = bind_parent(load_development(repo))
    output.mkdir(parents=True, exist_ok=False)
    state = dict(evidence=dataset.evidence | history | {'slot03-parent': parent}, parents={BASE: BASE},
                 slots_remaining_including_current=round2.BUDGET, infrastructure_recovery_used=False,
                 gates=LOCK['gates'], primary='Task-equal 5 m, null counts as failure; compare Slot 03 and all safeguards.',
                 research_focus='confidence-driven fusion and the error tradeoffs of correction decisions')
    write_new(output / 'initial-state.json', state)
    scoring = output / 'scoring-input.json'
    scoring_metrics = dataset.historical_metrics | {BASE: read(PUBLISHED.parent / 'event.json')['verdict']['candidate']}
    write_new(scoring, dict(grid=dataset.grid, positions=dataset.control_positions, historical=scoring_metrics))
    scoring_origin(read(scoring), dict(provenance=dataset.provenance))
    write_new(output / 'manifest.json', dict(campaign=CAMPAIGN, lock=LOCK, budget=round2.BUDGET,
              protected=protected, scoring_sha256=file_hash(scoring), slot03_parent=parent,
              slot03_final_lock_sha256=file_hash(FINAL_LOCK), initial_state_sha256=file_hash(output / 'initial-state.json'),
              provenance=dataset.provenance, runtime=isolation, cli_version=cli['cli_version'], healthcheck_call_id=meta['call_id']))
    events = []
    print('Preflight complete; Slot 03 and legacy controls reproduced; four development-only slots.', flush=True)
    with engine():
        for slot in range(1, round2.BUDGET + 1):
            event = round2.run_slot(output, slot, events, state, dataset, sandbox, protected)
            events = runner.audit_rounds(output)
            state = read(output / event['id'] / 'state_after.json')
            if not event['counted'] or event['category'] == 'experiment-interrupted':
                break
            if event['executed']:
                register_previous_parent(dataset, output / event['id'], event)
    summary = verify_run(output)
    write_new(output / 'shortlist.json', summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('start', 'review'):
        command = commands.add_parser(name)
        command.add_argument('--output', type=Path, required=True)
        if name == 'start':
            for flag in ('docker-exe', 'docker-endpoint', 'image-id'):
                command.add_argument(f'--{flag}', required=True)
    args = parser.parse_args()
    if args.command == 'review':
        print(canonical(verify_run(args.output)))
    else:
        with tempfile.TemporaryDirectory(prefix='v5ble-confidence-') as tmp:
            scratch = Path(tmp)
            config = scratch / 'docker'
            config.mkdir()
            sandbox = DockerRunner(args.docker_exe, config, args.docker_endpoint, args.image_id, LOCK['budgets'])
            print(canonical(start(args, scratch, sandbox)))


if __name__ == '__main__':
    main()
