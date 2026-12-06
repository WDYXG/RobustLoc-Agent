"""Read-only, development-only evidence for the confidence research proposer."""

from v5.researcher.io import ROOT, file_hash, read

from . import round2, round2_history, runner
from .data import STAGE2
from .verifier import paired_positions


DEVELOPMENT = STAGE2.parent / 'v5-ble-dev-002'
PRIOR = STAGE2.parent / 'v5-ble-dev-001-continuation'
DEVELOPMENT_HEAD = 'a660f2816a46418ebc303d1627a30abd8b887a2de0976d011c3ebd23cbfe0e58'
SOURCE_AUDIT_SHA256 = 'b95452375280b48be7d9047b87259f00fc88cc2d0589da68ea1484edb857f69f'
METRICS = ('success5', 'success10', 'planned_coverage', 'cep90_m', 'rmse_m')
PROPOSAL_FIELDS = ('research_question', 'hypothesis', 'mechanism', 'parent', 'allowed_inputs', 'hypothesis_check')


def compact_proposal(proposal):
    if proposal is None:
        return None
    return {key: proposal[key] for key in PROPOSAL_FIELDS if key in proposal}


def prior_records(prior):
    records = {}
    for slot in range(1, 7):
        name = f'round-{slot:02d}'
        event = prior[name]
        record = {key: event[key] for key in (
            'event_file', 'event_sha256', 'verdict', 'failure_class', 'hypothesis_outcome')}
        record['proposal'] = compact_proposal(event['proposal'])
        if 'paired_slice' in event:
            subset = event['paired_slice']
            record.update(metrics=event['reviewed_metrics'],
                          s5_delta_vs_adaptive_pp=event['s5_delta_vs_adaptive_pp'],
                          paired_slice={key: subset[key] for key in (
                              'selection', 'scoreable_ticks', 'delta_s5_pp', 'gained_5m', 'lost_5m',
                              'routes_improved')})
        else:
            record['reason'] = event['reason']
        records[f'dev1-{name}'] = record
    return records


def recent_fix_indices(rows, parameters, window_s):
    """Use the archived Slot03 eligibility fields without replaying any candidate."""
    previous_task = latest_fix = None
    indexes = []
    for i, row in enumerate(rows):
        task, now, count = row['task'], row['t_s'], row['beacon_count']
        if task != previous_task:
            previous_task, latest_fix = task, None
        parent = row['estimates']['adaptive']
        if parent['position'] is None or parent['age_s'] != parameters['fresh_age_s']:
            continue
        if count >= parameters['cache_min_beacons']:
            latest_fix = now
        elif (row['truth_xy_m'] is not None and
              parameters['correction_min_beacons'] <= count <= parameters['correction_max_beacons'] and
              latest_fix is not None and 0 <= now - latest_fix <= parameters['cache_max_age_windows'] * window_s):
            indexes.append(i)
    return indexes


def trial_records(verified, source_rows, events):
    records = {}
    for event in events:
        name = event['id']
        audit = source_rows[name]
        verdict = event['verdict']
        file = DEVELOPMENT / name / 'candidate/candidate.py'
        if (audit['event_sha256'] != event['event_sha256'] or audit['source_sha256'] != file_hash(file) or
                audit['numeric_verdict'] != verdict['status'] or audit['eligible'] != (name in verified['candidates'])):
            raise ValueError(f'Historical source audit disagrees with candidate evidence: {name}')
        records[f'dev2-{name}'] = dict(
            event_file=(DEVELOPMENT / name / 'event.json').relative_to(ROOT).as_posix(),
            event_sha256=event['event_sha256'], source_sha256=audit['source_sha256'],
            proposal=compact_proposal(event['proposal']), numeric_verdict=verdict['status'],
            source_review=dict(status=audit['status'], reason=audit['reason'], eligible=audit['eligible']),
            hypothesis=event['hypothesis'],
            metrics={key: verdict['candidate'][key] for key in METRICS},
            failed_gates=[key for key, gate in verdict['checks'].items() if not gate['passed']],
            relative_s5_pp={key: 100 * pair['delta_s5'] for key, pair in event['diagnostics']['overall'].items()})
    return records


def add_development_contrasts(records):
    score = read(DEVELOPMENT / 'scoring-input.json')
    grid, adaptive = score['grid'], score['positions']['adaptive']
    projected = {slot: paired_positions(grid, read(DEVELOPMENT / f'round-{slot:02d}' / 'predictions.json'))
                 for slot in (2, 3, 4)}
    rows = round2_history.archived_rows(grid)
    params = read(DEVELOPMENT / 'round-03/candidate/spec.json')['parameters']
    eligible = recent_fix_indices(rows, params, round2.LOCK['window_s'])
    third = records['dev2-round-03']
    third['comparison_with_dev2_round02'] = dict(
        full_development_delta_s5_pp=100 * (third['metrics']['success5'] -
                                             records['dev2-round-02']['metrics']['success5']),
        shared_eligible_scoreable_ticks=len(eligible),
        shared_eligible_delta_s5_pp=round2_history.slice_outcome(
            grid, projected[3], projected[2], eligible)['delta_s5_pp'])

    outside = [i for i, row in enumerate(grid) if not 1 <= row['beacon_count'] <= 2]
    sparse = [i for i, row in enumerate(grid) if row['truth'] is not None and row['beacon_count'] < 3]
    if (any(projected[4][i] != adaptive[i] for i in outside) or
            any(projected[3][i] != adaptive[i] for i in sparse) or
            not any(projected[4][i] != projected[3][i] for i in outside)):
        raise ValueError('Saved Slot04 positions disagree with its parent-mismatch audit')
    mismatch = [i for i in outside if projected[4][i] != projected[3][i]]
    fourth = records['dev2-round-04']
    fourth['composition'] = dict(declared_parent='dev2-round-03', delivered_parent='adaptive',
                                 ticks_outside_1_to_2_beacons=len(outside),
                                 different_from_declared_parent_ticks=len(mismatch),
                                 different_from_declared_parent_scoreable_ticks=sum(
                                     grid[i]['truth'] is not None for i in mismatch))
    fourth['sparse_comparison_with_adaptive'] = round2_history.slice_outcome(grid, projected[4], adaptive, sparse)
    return dict(scoreable_ticks=sum(row['truth'] is not None for row in grid),
                sparse_lt3_scoreable_ticks=len(sparse), tasks=len({row['task'] for row in grid}),
                date=round2.LOCK['dates']['development'], window_s=round2.LOCK['window_s'])


def confidence_history():
    """Verify two frozen ledgers and return compact, citable development evidence."""
    prior = round2_history.history(PRIOR)
    verified = round2.verify_run(DEVELOPMENT)
    audit_path = DEVELOPMENT / 'SOURCE_AUDIT.json'
    if (verified['ledger_head'] != DEVELOPMENT_HEAD or verified['candidates'] != ['round-02', 'round-03'] or
            file_hash(audit_path) != SOURCE_AUDIT_SHA256):
        raise ValueError('Development history differs from the reviewed source ledger')
    audit = read(audit_path)
    if audit['ledger_head'] != verified['ledger_head'] or audit['shortlist'] != verified['candidates']:
        raise ValueError('Development source review is bound to a different ledger')
    records = trial_records(verified, audit['rounds'], runner.audit_rounds(DEVELOPMENT))
    scope = add_development_contrasts(records)
    return prior_records(prior) | records | {
        'development-history-provenance': {
            'dev1_ledger_head': prior['source']['ledger_head'], 'dev2_ledger_head': verified['ledger_head'],
            'dev2_source_audit_sha256': SOURCE_AUDIT_SHA256,
            'prior_runs': [path.relative_to(ROOT).as_posix() for path in (PRIOR, DEVELOPMENT)]},
        'confidence-evidence-boundary': scope | {
            'interpretation': ('Results and mechanism comparisons are development diagnostics. '
                               'Tasks are the evaluation units. Sparse cases are limited, and the earlier '
                               'infrastructure failures furnish no algorithm evidence. '
                               'Beacon geometry, measured RSSI, relative observation times and causal fixes '
                               'can enter a candidate. True motion, true position, task labels and future packets '
                               'belong outside the candidate interface. Previously used held-out outcomes '
                               'are excluded from this research state.')},
    }
