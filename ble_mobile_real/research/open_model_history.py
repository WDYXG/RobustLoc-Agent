"""Verified development evidence for a fresh BLE model research campaign."""

from v5.researcher.io import ROOT, check_hashes, file_hash, read

from . import confidence, next_continuation, next_model, runner
from .confidence_history import DEVELOPMENT, PRIOR, compact_proposal, confidence_history
from .data import LOCK, STAGE2


NEXT_RUN = next_continuation.CHECKPOINT.with_name('v5-ble-next-model-001-continuation')
NEXT_HEAD = '51cbd31eb72e7939872be2be723df4c8fae6bd020b6e9330f7917cfa694503d5'
V5_REPLAY = ROOT / 'v5/runs/comparison-v3-001'
V5_HASHES = 'b14f4aaebd46ad2faef5e51b34f0de0db5bc14c834b9128c3fcfbc71c5f713ea'
SCORE_FIELDS = ('scoreable_ticks', 'scoreable_outputs', 'success5', 'success10',
                'planned_coverage', 'cep90_m', 'rmse_m')


def protected_history_paths():
    """Only archived development inputs and the verified v5 mathematical run comparison."""
    return (STAGE2, PRIOR.with_name('v5-ble-dev-001'), PRIOR, DEVELOPMENT,
            next_model.PRIOR, next_continuation.CHECKPOINT, NEXT_RUN, V5_REPLAY)


def path_ref(path):
    return dict(path=path.relative_to(ROOT).as_posix(), sha256=file_hash(path))


def metrics(values):
    return {name: values[name] for name in SCORE_FIELDS if name in values}


def mathematical_research():
    hashes_path = V5_REPLAY / 'output_hashes.json'
    if file_hash(hashes_path) != V5_HASHES:
        raise ValueError('The original V5 mathematical comparison has changed')
    check_hashes({(V5_REPLAY / name).relative_to(ROOT).as_posix(): sha
                  for name, sha in read(hashes_path).items()})
    manifest = read(V5_REPLAY / 'manifest.json')
    check_hashes(manifest['inputs'] | manifest['sources'])
    comparison = read(V5_REPLAY / 'comparison.json')
    audits = read(V5_REPLAY / 'replay_audits.json')
    if not comparison['comparison_complete'] or not all(audits[name]['passed'] for name in ('codex', 'scripted')):
        raise ValueError('The original V5 mathematical replay is incomplete')
    fields = ('rounds', 'outcomes', 'productive_steps_operational', 'successful_post_rejection_corrections')
    return {name: {key: comparison[name][key] for key in fields} for name in ('codex', 'scripted')} | dict(
        sources=[path_ref(V5_REPLAY / name) for name in ('comparison.json', 'replay_audits.json')],
        interpretation='One original V5 research trajectory per policy. A deterministic verifier judged formal '
        'evidence, including failed certificates and counterexamples. Those aggregate results describe the '
        'research process, not a BLE estimator or an independent proof of Codex superiority.')


def archived_trials(folder, reference, extra_survival=None):
    trials = {}
    for event in runner.audit_rounds(folder):
        verdict = event['verdict']
        entry = dict(event=path_ref(folder / event['id'] / 'event.json'), event_sha256=event['event_sha256'],
                     proposal=compact_proposal(event['proposal']), disposition=verdict['status'],
                     category=event['category'], counted=event['counted'], executed=event['executed'])
        if event['executed']:
            diagnostic = event['diagnostics']
            entry.update(metrics=metrics(verdict['candidate']), hypothesis=event['hypothesis'],
                         paired=diagnostic['overall'][reference],
                         sparse_lt3=diagnostic['sparse_lt3']['paired'][reference], reference=reference)
            if extra_survival:
                entry['comparison_to_reference'] = verdict[extra_survival]
        else:
            entry.update(process_failure=verdict.get('reason'),
                         interpretation='No executed experiment and no evidence for or against the mechanism.')
        trials[event['id']] = entry
    return trials


def build_evidence(dataset):
    """Return historical and scoring-side evidence, separate from candidate frames."""
    prior_trials = confidence_history()
    prior_trials['confidence-evidence-boundary']['interpretation'] = (
        'Scope of the earlier confidence study. Its historical methods and parent fixes explain recorded '
        'outcomes. The current predictor contract separately defines which causal measurements are visible.')
    confidence_control = next_model.frozen_base()
    recent = next_continuation.verify(NEXT_RUN)
    if recent['status'] != 'completed' or recent['total_submitted'] != 4 or recent['ledger_head'] != NEXT_HEAD:
        raise ValueError('The previous two-part campaign has not reproduced')
    paused = read(next_continuation.CHECKPOINT / 'initial-state.json')['evidence']
    controls = {name: metrics(values) for name, values in dataset.controls.items()}
    archived = read(NEXT_RUN / 'scoring-input.json')
    if dataset.grid != archived['grid'] or dataset.control_positions != archived['positions']:
        raise ValueError('The historical evidence and current development replay are not paired')
    stats = dataset.evidence
    strata = {name: {method: metrics(values) for method, values in by_method.items()
                     if method in {'cauchy', 'hold_12s', 'adaptive'}}
              for name, by_method in stats['beacon_strata'].items()}
    phases = {name: dict(ticks=values['ticks'], no_full_fix=values['no_full_fix'],
                         reference_speed_bins=values['speed_bins'], historical_adaptive=metrics(values['adaptive']))
              for name, values in stats['motion_strata'].items()}
    failures = [{key: row[key] for key in ('task', 'kind', 'beacons', 'rssi_age_s', 'adaptive_state',
                 'adaptive_action', 'adaptive_error_m', 'hold_error_m', 'reference_speed_m_s')}
                for row in stats['development_failures']]
    confidence_trials = archived_trials(next_model.PRIOR, 'slot03', 'slot03_comparison')
    checkpoint_trials = archived_trials(next_continuation.CHECKPOINT, next_model.BASE, 'confidence03_comparison')
    continuation_trials = archived_trials(NEXT_RUN, next_model.BASE, 'confidence03_comparison')
    evidence = {
        'dev-observation-contract': dict(
            dataset=stats['dataset'], development_date=LOCK['dates']['development'],
            calibration_date=LOCK['dates']['calibration'], step_s=LOCK['step_s'], window_s=LOCK['window_s'],
            source=path_ref(STAGE2 / 'manifest.json'), interpretation='One repeatedly reused real BLE development '
            'capture. Each task starts independent state and can receive its causal warm-up window. Packet '
            'availability equals recorded time in the archive, so separate transport latency is unmeasured. '
            'Give tasks equal weight and keep no-outputs in the success denominators. No new independent result '
            'can be inferred from development tuning. Archived holdout performance is excluded.'),
        'development-controls': dict(metrics=controls, scoring=path_ref(NEXT_RUN / 'scoring-input.json'),
            interpretation='Historical comparison methods. Their predictions and labels stay on the scoring side. '
            'Adaptive-derived state classifications and reference speed diagnostics are analysis only.'),
        'development-beacon-strata': dict(values=strata, source=path_ref(STAGE2 / 'metrics.json')),
        'development-motion-strata': dict(by_historical_adaptive_state=phases,
            source=path_ref(STAGE2 / 'metrics.json'), interpretation='Bins summarize measured reference speed by '
            'Adaptive’s own state label. The labels are neither ground-truth motion classes nor model inputs.'),
        'development-paired-failures': dict(examples=failures, historical_actions=stats['actions'],
            selection='First scoreable example per task and failure type; descriptive and not representative.'),
        'sparse-identifiability-audit': dict(source=path_ref(next_model.AUDIT),
            archived_cases=paused['sparse-archived-flips'], recorded_control=confidence_control,
            interpretation='A single slant measurement constrains one horizontal radial direction locally. '
            'Two ranges can leave continuous near-degeneracy locally or reflection ambiguity globally. The '
            'archived confidence method used parent position plus clipped regularized slant residuals. It '
            'preserved abstentions and yielded one extra 5 m hit among 33 sparse scored times. Freshness '
            'by itself neither ensures the median is fresh nor supplies the missing geometry.'),
        'v5-mathematical-process': mathematical_research(),
        'linked-development-ledgers': dict(confidence_head=next_model.PRIOR_HEAD,
            checkpoint_head=next_continuation.CHECKPOINT_HEAD, continuation_head=NEXT_HEAD,
            development_selection=recent['development_selection'],
            interpretation='Historical candidate promotion is distinct from support for the prespecified '
            'hypothesis on its paired subset. Quota and process failures provide no localization evidence.'),
    }
    return (evidence | prior_trials |
            {f'confidence-{name}': record for name, record in confidence_trials.items()} |
            {f'next-checkpoint-{name}': record for name, record in checkpoint_trials.items()} |
            {f'next-continuation-{name}': record for name, record in continuation_trials.items()})
