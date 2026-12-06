"""Audited development evidence from the preceding open-model campaign."""

from v5.researcher.io import ROOT, check_hashes, file_hash, read

from . import open_model, open_model_ablation, open_model_history, round2_diagnostics, runner
from .confidence_history import compact_proposal
from .data import LOCK, STAGE2
from .verifier import aggregate, paired_positions


OPEN_RUN = STAGE2.parent / 'v5-ble-open-model-001'
OPEN_HEAD = 'cc20db13e708d7e71af73d54525cd46612822a52705d5a0e9771bcbd3dbd8bfe'
DIRECT_RSSI_BRANCH = 'open-001-round-02'
MATCHED_HASHES = {
    'matched-age-control/review.json': '3a5b4fea6726dcc2cbbdbb8cfb5082dee9de62f9dac42a30d95c194c3ef49939',
    'matched-age-control/predictions.json': '683ef53cf72d7cfab98f782cbdb713324fb20d3385210644243cfb6da0a3944c',
    'matched-age-control/execution.json': 'a5337d668b6b79e50779aa9401e20be19f0932106dacefec73c9b6f25e5ad200',
    'matched-sparse-control/review.json': '088fd4cfb83aaaabba82c86f64d3b79b80f3bf00fb42cc1799a22ab767425fce',
}


def protected_history_paths():
    return (*open_model_history.protected_history_paths(), OPEN_RUN)


def matched_age(grid, event, candidate_trace):
    directory = OPEN_RUN / 'matched-age-control'
    review_path = directory / 'review.json'
    review = read(review_path)
    round_path = OPEN_RUN / event['id']
    candidate = round_path / runner.CANDIDATE_FILE
    settings = read(candidate.with_name('spec.json'))['parameters']
    equal_source = directory / 'equal_weight.py'
    if (review['proposal_event_sha256'] != event['event_sha256'] or not review['development_only'] or
            review['unchanged_scoring_sha256'] != file_hash(OPEN_RUN / 'scoring-input.json') or
            review['source_sha256'] != file_hash(candidate) or
            review['analyzer_sha256'] != file_hash(open_model_ablation.__file__) or
            review['equal_weight_source_sha256'] != file_hash(equal_source) or
            review['equal_weight_parameters'] != settings | {'age_weight': 0} or
            equal_source.read_text(encoding='utf-8') != open_model_ablation.equal_weight_source(
                candidate.read_text(encoding='utf-8'), settings)):
        raise ValueError('Matched age comparison source lineage differs from the sealed experiment')
    trace = read(directory / 'predictions.json')
    receipts = read(directory / 'execution.json')
    runner.check_execution(trace, receipts)
    if [row['input_sha256'] for row in receipts] != [row['input_sha256'] for row in read(round_path / 'execution.json')]:
        raise ValueError('Matched age comparison uses different causal inputs')
    equal = paired_positions(grid, trace)
    check = event['proposal']['hypothesis_check'] | {'reference': 'equal_weight'}
    result = open_model._hypothesis_result({'hypothesis_check': check}, grid, candidate_trace, {'equal_weight': equal})
    if result != review['hypothesis_weighted_vs_equal'] or aggregate(grid, equal) != review['control_metrics']:
        raise ValueError('Matched age comparison scores do not reproduce')
    return dict(source=open_model_history.path_ref(review_path), comparison=result,
                control_metrics=open_model_history.metrics(review['control_metrics']),
                interpretation='The target outcome was lower for age downweighting than for equal weights '
                'with the observation model, solver, and causal inputs matched. This comparison does not '
                'establish that every time-dependent weighting rule fails.')


def matched_sparse(grid, controls, parent, corrected, settings):
    directory = OPEN_RUN / 'matched-sparse-control'
    review_path = directory / 'review.json'
    review = read(review_path)
    trace = directory / 'predictions.json'
    check_hashes({(OPEN_RUN / k).relative_to(ROOT).as_posix(): v for k, v in review['source_sha256'].items()})
    if file_hash(trace) != review['predictions_sha256']:
        raise ValueError('Matched sparse hold predictions changed')
    hold = paired_positions(grid, read(trace))
    cache, recoveries = {}, []
    for index, (row, previous, update, fallback) in enumerate(zip(grid, parent, corrected, hold, strict=True)):
        task, time = row['task'], row['t_s']
        if previous is not None:
            cache[task] = time, previous
        if previous is None and update is not None:
            before, previous_fix = cache[task]
            beacons = row['beacon_count']
            if (fallback != previous_fix or not 0 < time - before <= settings['maximum_age_windows'] * LOCK['window_s']
                    or not settings['minimum_beacons'] <= beacons <= settings['maximum_beacons']):
                raise ValueError('Matched sparse hold failed to preserve the accepted recovery support')
            recoveries.append(index)
        elif update != previous or fallback != previous:
            raise ValueError('Matched sparse hold changed a tick outside recovery support')

    sparse = [i for i, row in enumerate(grid) if row['truth'] is not None and row['beacon_count'] < 3]
    subgrid = [grid[i] for i in sparse]
    arms = {name: [pos[i] for i in sparse] for name, pos in
            {'parent': parent, 'ridge': corrected, 'matched_hold': hold, 'confidence03': controls['confidence03']}.items()}
    metrics = {name: aggregate(subgrid, pos) for name, pos in arms.items()}
    paired = {}
    for radius in (5, 10):
        transitions = round2_diagnostics.transitions(round2_diagnostics.errors(subgrid, arms['ridge']),
                                                    round2_diagnostics.errors(subgrid, arms['matched_hold']), radius)
        paired[f'paired_{radius}m'] = {k: count for k, count in transitions.items() if count}
    common = set(recoveries).intersection(sparse)
    if (metrics != review['metrics'] or any(review[k] != v for k, v in paired.items()) or
            (len(recoveries), len(common)) != (review['new_positions'], review['new_scoreable_positions'])):
        raise ValueError('Matched sparse comparison scores do not reproduce')
    return dict(source=open_model_history.path_ref(review_path), scored_ticks=len(sparse),
                recovered_scored_ticks=len(common), metrics={name: open_model_history.metrics(m) for name, m in metrics.items()},
                gain_s5_vs_matched_hold=metrics['ridge']['success5'] - metrics['matched_hold']['success5'],
                **paired, interpretation='Matched hold uses the same realized recovery support without the '
                'slant displacement. Most of the gain versus abstention comes from emitting a recent position. '
                'The local sparse result did not clear whole-grid promotion gates and involved only 33 scored ticks.')


def build_evidence(dataset):
    """Build citable summaries without giving the proposer positions or truth coordinates."""
    evidence = open_model_history.build_evidence(dataset)
    previous = open_model.verify(OPEN_RUN)
    if previous['status'] != 'completed' or previous['ledger_head'] != OPEN_HEAD or previous['slots'] != 4:
        raise ValueError('Previous open model ledger has not reproduced')
    scoring = read(OPEN_RUN / 'scoring-input.json')
    if dataset.grid != scoring['grid'] or dataset.control_positions != scoring['positions']:
        raise ValueError('Previous open models use a different development comparison grid')
    check_hashes({(OPEN_RUN / name).relative_to(ROOT).as_posix(): sha for name, sha in MATCHED_HASHES.items()})

    first, second, third, fourth = runner.audit_rounds(OPEN_RUN)
    if (first['executed'] or first['verdict']['stage'] != 'proposal-validation' or
            second['root_parent'] != open_model.BASE or third['root_parent'] != second['id'] or fourth['root_parent'] != third['id']):
        raise ValueError('Unexpected previous open research lineage')
    traces = {event['id']: read(OPEN_RUN / event['id'] / 'predictions.json') for event in (second, third, fourth)}
    positions = {name: paired_positions(dataset.grid, trace) for name, trace in traces.items()}
    changed = sum(a != b for a, b in zip(positions[second['id']], positions[third['id']], strict=True))

    outcomes = {}
    for event in (first, second, third, fourth):
        proposal = compact_proposal(event['proposal'])
        if proposal is not None and 'Python source follows.' in proposal.get('mechanism', ''):
            proposal['mechanism'] = proposal['mechanism'].split('Python source follows.', 1)[0].strip()
        verdict = event['verdict']
        record = dict(source=open_model_history.path_ref(OPEN_RUN / event['id'] / 'event.json'),
                      event_sha256=event['event_sha256'], parent=event['root_parent'], executed=event['executed'],
                      category=event['category'], disposition=verdict['status'], proposal=proposal)
        if event['executed']:
            candidate = OPEN_RUN / event['id'] / runner.CANDIDATE_FILE
            record.update(hypothesis=event['hypothesis'], metrics=open_model_history.metrics(verdict['candidate']),
                          source_candidate=open_model_history.path_ref(candidate),
                          failed_gates=[name for name, check in verdict['checks'].items() if not check['passed']],
                          comparison_to_confidence03=verdict['confidence03_comparison'])
        else:
            record.update(process_failure=verdict['reason'],
                          interpretation='Inline source made the mechanism field too long. The mathematical '
                          'hypothesis was neither executed nor tested.')
        outcomes[f"open-001-{event['id']}"] = record

    outcomes[DIRECT_RSSI_BRANCH].update(
        branch='Standalone RSSI-domain robust objective over calibrated median observations and slant geometry',
        matched_age=matched_age(dataset.grid, second, traces[second['id']]))
    outcomes['open-001-round-03']['changed_positions_from_parent'] = changed
    sparse_source = OPEN_RUN / fourth['id'] / runner.CANDIDATE_FILE
    outcomes['open-001-round-04']['matched_sparse'] = matched_sparse(
        dataset.grid, dataset.control_positions, positions[third['id']], positions[fourth['id']],
        read(sparse_source.with_name('spec.json'))['parameters'])
    return evidence | outcomes | {'open-001-boundary': dict(
        ledger_head=OPEN_HEAD, selection=previous['development_selection'],
        interpretation='All added results share the repeatedly reused June 26 development grid. Local paired '
        'support, lack of support, infrastructure failures, and whole-grid promotion decisions are distinct. '
        'No holdout was opened. These records supply evidence for autonomous question selection.')}
