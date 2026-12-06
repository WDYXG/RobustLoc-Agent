"""Complete the two unspent slots without reopening the sealed quota interruption."""
import argparse
from contextlib import contextmanager
from pathlib import Path
import subprocess
import tempfile

from v5.researcher.io import ROOT, canonical, check_hashes, file_hash, read, write_new
from .. import audit
from . import confidence, next_model, round2, runner, transport_v2
from .data import LOCK, STAGE2
from .isolation import DockerRunner
from .round2_data import load_development


CHECKPOINT = STAGE2.parent / 'v5-ble-next-model-001'
CHECKPOINT_HEAD = 'f4987f26d35ef917145b806b37a9e89b24f9742257757e586e96b49c44177244'
HEALTH = ROOT.parent / '.v5ble-next-model-resume-health-001'


def continuation_state():
    review = next_model.verify(CHECKPOINT)
    if review['status'] != 'paused' or review['ledger_head'] != CHECKPOINT_HEAD or review['slots'] != 2:
        raise ValueError('Continuation requires the sealed two-slot quota checkpoint')
    first, second, paused = runner.audit_rounds(CHECKPOINT)
    if (not first['executed'] or first['verdict']['status'] != 'rejected-development' or
            not second['counted'] or second['executed'] or paused['counted'] or
            not paused['infrastructure_recovery_used']):
        raise ValueError('The checkpoint does not support appending the planned two slots')
    old = read(CHECKPOINT / 'initial-state.json')
    prior = old['evidence']
    evidence = {key: prior[key] for key in ('dataset', 'sparse-archived-flips', 'locked-confidence-parent',
                'confidence-evidence-boundary', 'development-history-provenance')}
    evidence['controls'] = {name: {metric: values[metric] for metric in confidence.METRIC_DIRECTION}
                            for name, values in prior['controls'].items()}
    evidence['archive_mechanisms'] = {
        key: dict(mechanism=value['proposal']['mechanism'], verdict=value.get('numeric_verdict', value.get('verdict')),
                  contrasts=value.get('parent_comparison', value.get('relative_s5_pp')))
        for key, value in prior.items() if isinstance(value, dict) and value.get('proposal') is not None}
    evidence['sparse-mathematical-audit'] = ('The archived 1–2-Anchor correction ridge-fits clipped standardized slant '
        'residuals linearized at its parent. A latest packet age <5 s gates use of the 10 s window median, '
        'which can be older. One Beacon constrains the radial direction only, and the correction length is at '
        'most half its range scale. Freshness and reduced range residual do not establish true position gain. '
        'The previous correction requires an output from its parent and cannot initialize a pose.')
    evidence['checkpoint-motion-extrapolation'] = dict(proposal=first['proposal'], hypothesis=first['hypothesis'],
        parent_comparison=first['verdict']['confidence03_comparison'], paired=first['diagnostics']['overall']['confidence03'],
        verdict=first['verdict']['status'], event_sha256=first['event_sha256'])
    evidence['checkpoint-geometry-blend'] = dict(proposal=second['proposal'], verdict='implementation-blocked-by-codex-quota',
        event_sha256=second['event_sha256'], interpretation='No experimental result for this hypothesis.')
    evidence['checkpoint-budget'] = dict(ledger_head=CHECKPOINT_HEAD, submitted=review['slots'],
        previous_automatic_recovery_used=True, next_global_slot=3, remaining=2)
    return dict(evidence=evidence, parents={next_model.BASE: next_model.BASE},
                slots_remaining_including_current=2, infrastructure_recovery_used=False,
                gates=LOCK['gates'], primary=old['primary'])


def propose_once(folder, state):
    result, meta = round2.run_call(folder / 'proposer', round2.prompt_for(state),
                                   round2.schema_for(state), LOCK['budgets']['proposal_s'])
    if result is not None:
        return result, 'proposer', False, None
    category = 'cli-infrastructure-failure'
    if round2.incomplete_proposal(meta):
        category = 'invalid-proposal'
    if meta.get('pending') or meta['status'] == 'interrupted':
        category = 'experiment-interrupted'
    return None, None, False, dict(category=category, reason=meta['error'])


def prior_sources(events):
    return next_model.previous_bodies(events) | {file_hash(directory / runner.CANDIDATE_FILE)
        for directory in CHECKPOINT.glob('round-*') if (directory / runner.CANDIDATE_FILE).is_file()}


@contextmanager
def engine():
    original = round2.BUDGET, round2.proposer, round2.previous_bodies
    try:
        round2.BUDGET, round2.proposer, round2.previous_bodies = 2, propose_once, prior_sources
        yield
    finally:
        round2.BUDGET, round2.proposer, round2.previous_bodies = original


def verify(output):
    initial = continuation_state()
    manifest = read(output / 'manifest.json')
    if (manifest['checkpoint_head'] != CHECKPOINT_HEAD or manifest['global_slot_offset'] != 2 or
            manifest['additional_recovery_allowed'] or read(output / 'initial-state.json') != initial or
            read(output / 'scoring-input.json') != read(CHECKPOINT / 'scoring-input.json') or
            any((directory / 'proposer-recovery').exists() for directory in output.glob('round-*'))):
        raise ValueError('Continuation changed its checkpoint, recovery allowance, or paired grid')
    with engine():
        review = next_model.verify(output)
    return review | {'total_submitted': 2 + review['slots'], 'checkpoint_head': CHECKPOINT_HEAD}


def start(output, scratch, sandbox):
    if output.exists():
        raise FileExistsError('Continuation must use a new archive directory')
    state = continuation_state()
    result, health = transport_v2.recover(HEALTH)
    if result != {'result': 'ok'}:
        raise ValueError('The post-quota health check must pass before continuing')
    transport_v2.verify_receipt(HEALTH, result, health)
    cli = runner.codex_client.preflight()
    if not cli['authenticated']:
        raise RuntimeError('Codex must be authenticated before opening the continuation')
    isolation = runner.preflight(sandbox, scratch)
    previous = read(CHECKPOINT / 'manifest.json')
    protected = previous['protected'] | runner.source_hashes()
    protected.update({(CHECKPOINT / name).relative_to(ROOT).as_posix(): digest
                      for name, digest in runner.hashes(CHECKPOINT).items()})
    check_hashes(protected)
    repo = scratch / 'source'
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    audit.git(repo, 'remote', 'add', 'origin', audit.REMOTE + '.git')
    audit.git(repo, 'config', 'remote.origin.promisor', 'true')
    audit.git(repo, 'config', 'remote.origin.partialclonefilter', 'blob:none')
    audit.git(repo, 'fetch', '--quiet', '--depth=1', '--filter=blob:none', 'origin', audit.COMMIT)
    dataset, _ = next_model.attach_base(load_development(repo))
    historical = dataset.historical_metrics | {name: dataset.controls[name] for name in ('slot03', next_model.BASE)}
    scoring = dict(grid=dataset.grid, positions=dataset.control_positions, historical=historical)
    if scoring != read(CHECKPOINT / 'scoring-input.json'):
        raise ValueError('Development replay differs from the frozen checkpoint')
    output.mkdir(parents=True, exist_ok=False)
    write_new(output / 'initial-state.json', state)
    write_new(output / 'scoring-input.json', scoring)
    write_new(output / 'manifest.json', previous | dict(budget=2, protected=protected, runtime=isolation,
        cli_version=cli['cli_version'], healthcheck_call_id=health['call_id'], checkpoint_head=CHECKPOINT_HEAD,
        global_slot_offset=2, additional_recovery_allowed=False, provenance=dataset.provenance,
        initial_state_sha256=file_hash(output / 'initial-state.json'), scoring_sha256=file_hash(output / 'scoring-input.json')))
    print('Checkpoint and exact pairing verified. Two remaining slots, no added automatic retry.', flush=True)
    events = []
    with next_model.engine(), engine():
        for slot in range(1, 3):
            event = round2.run_slot(output, slot, events, state, dataset, sandbox, protected)
            events = runner.audit_rounds(output)
            state = read(output / event['id'] / 'state_after.json')
            if not event['counted'] or event['category'] == 'experiment-interrupted':
                break
            if event['executed']:
                confidence.register_previous_parent(dataset, output / event['id'], event)
    summary = verify(output)
    decision = summary['development_selection']
    write_new(output / 'DEVELOPMENT_SELECTION.json', decision)
    if decision['candidate']:
        write_new(output / 'DEVELOPMENT_LOCK.json', decision)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('start', 'review'))
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--docker-exe')
    parser.add_argument('--docker-endpoint')
    parser.add_argument('--image-id')
    args = parser.parse_args()
    if args.command == 'review':
        print(canonical(verify(args.output)))
        return
    if not all((args.docker_exe, args.docker_endpoint, args.image_id)):
        parser.error('start requires Docker executable, endpoint and pinned image ID')
    with tempfile.TemporaryDirectory(prefix='v5ble-next-continuation-') as tmp:
        scratch = Path(tmp)
        config = scratch / 'docker'
        config.mkdir()
        sandbox = DockerRunner(args.docker_exe, config, args.docker_endpoint, args.image_id, LOCK['budgets'])
        print(canonical(start(args.output, scratch, sandbox)))


if __name__ == '__main__':
    main()
