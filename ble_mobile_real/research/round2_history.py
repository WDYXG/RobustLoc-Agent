"""Reconstruct a bounded, verified research memory from the first BLE run."""
from collections import defaultdict
import gzip
import json
from math import dist, isfinite
from pathlib import Path

from v5.researcher.io import ROOT, file_hash, read

from . import runner
from .data import LOCK, STAGE2
from .verifier import aggregate, paired_positions


def archived_rows(grid):
    path = STAGE2 / 'predictions.jsonl.gz'
    with gzip.open(path, 'rt', encoding='utf-8') as stream:
        rows = [row for line in stream if (row := json.loads(line))['width_s'] == LOCK['window_s']]
    if [(r['task'], r['t_s'], r['truth_xy_m'], r['beacon_count']) for r in rows] != [
        (r['task'], r['t_s'], r['truth'], r['beacon_count']) for r in grid
    ] or any(row['date'] != LOCK['dates']['development'] for row in rows):
        raise ValueError('Historical diagnostic rows do not match the frozen development grid')
    return rows


def round_06_indices(rows, width):
    """Replay eligibility only, without executing the historical candidate."""
    task, cache, indices = None, [], []
    for index, row in enumerate(rows):
        if row['task'] != task:
            task, cache = row['task'], []
        parent = row['estimates']['adaptive']
        if parent['position'] is None or parent['age_s'] != 0:
            continue
        now = row['t_s']
        ids = {obs['beacon_id'] for obs in row['observations'] if isfinite(obs['median_rssi_dbm'])}
        cache = [(time, old_ids) for time, old_ids in cache if now - time <= 2 * width]
        if len(ids) >= 6:
            cache.append((now, ids))
        elif (3 <= len(ids) <= 5 and row['truth_xy_m'] is not None and
              parent['position_sd'] is not None and isfinite(parent['position_sd']) and parent['position_sd'] > 0 and
              any(now - time >= width and len(old_ids & ids) >= 3 for time, old_ids in cache)):
            indices.append(index)
    return indices


def slice_outcome(grid, candidate, adaptive, indices):
    subset = [grid[i] for i in indices]
    estimates = [candidate[i] for i in indices]
    baseline = [adaptive[i] for i in indices]
    a_s5 = aggregate(subset, baseline)['success5']
    c_s5 = aggregate(subset, estimates)['success5']
    gained = lost = 0
    for row, before, after in zip(subset, baseline, estimates, strict=True):
        before_hit = before is not None and dist(row['truth'], before) <= 5
        after_hit = after is not None and dist(row['truth'], after) <= 5
        gained += after_hit and not before_hit
        lost += before_hit and not after_hit
    return dict(scoreable_ticks=len(subset), adaptive_s5=a_s5, candidate_s5=c_s5,
                delta_s5_pp=100 * (c_s5 - a_s5), gained_5m=gained, lost_5m=lost)


def paired_diagnostics(rows, grid, candidate, adaptive, slot):
    if slot == 5:
        indices = [i for i, row in enumerate(rows) if row['truth_xy_m'] is not None and 3 <= row['beacon_count'] <= 5]
        slice_description = 'All scoreable ticks with 3–5 window beacons.'
    else:
        indices = round_06_indices(rows, LOCK['window_s'])
        slice_description = ('Scoreable 3–5-beacon ticks with a fresh Adaptive output, positive position SD, '
                             'and a fresh reference with >=6 beacons, >=3 shared, 10–20 s earlier in the same task.')
    by_route = defaultdict(list)
    for index in indices:
        by_route[rows[index]['route']].append(index)
    routes = {route: slice_outcome(grid, candidate, adaptive, members) for route, members in sorted(by_route.items())}
    result = slice_outcome(grid, candidate, adaptive, indices)
    return dict(selection=slice_description, **result, routes=routes,
                routes_improved=sum(route['delta_s5_pp'] > 0 for route in routes.values()))


def prior_feedback(output, events, records, grid, adaptive):
    fifth = events[4]
    sixth_state = read(output / 'round-06' / 'state.json')['evidence']
    if (sixth_state.get('round-05') != dict(proposal=fifth['proposal'], verdict=fifth['verdict']) or
            'round-05' not in records['round-06']['proposal']['failure_evidence']):
        raise ValueError('Prior round 05→06 feedback chain is not present in the saved proposal and state')
    failure = next(row for row in fifth['verdict']['failure_examples'] if row['task'] == 1 and row['beacons'] == 3)
    candidate = paired_positions(grid, read(output / 'round-05' / 'predictions.json'))
    index = next(i for i, row in enumerate(grid) if (row['task'], row['t_s']) == (failure['task'], failure['t_s']))
    truth = grid[index]['truth']
    return dict(from_round='round-05', to_round='round-06', referenced_in_verified_proposal=True,
                complete_prior_verdict_in_saved_state=True,
                cited_failure=dict(task=1, visible_beacons=3, t_s=failure['t_s'],
                                   adaptive_error_m=dist(truth, adaptive[index]),
                                   round_05_error_m=dist(truth, candidate[index])))


def slot_record(output, event):
    folder = output / event['id']
    artifacts = event['artifacts']
    references = {name: artifacts[name] for name in (
        'state.json', 'proposer/prompt.txt', 'proposer/invocation.json', 'proposer/events.jsonl',
        'proposer/runtime.json', 'proposer/verified_output.json', 'implementation/events.jsonl',
        'implementation/runtime.json', 'candidate/candidate.py', 'predictions.json', 'execution.json',
    ) if name in artifacts}
    state = read(folder / 'state.json')
    if (folder / 'proposer/prompt.txt').read_text(encoding='utf-8') != runner.proposal_prompt(state):
        raise ValueError(f"Recorded prompt differs from Research State for {event['id']}")
    verdict = event['verdict']
    result = dict(slot=event['slot'], verdict=verdict['status'], proposal=event['proposal'],
                  event_file=(folder / 'event.json').relative_to(ROOT).as_posix(),
                  event_sha256=event['event_sha256'], previous=event['previous'], references=references)
    if event['executed']:
        result.update(failure_class='algorithm-experiment-no-improvement',
                      hypothesis_outcome='disconfirmed-on-prespecified-slice',
                      verifier_failed_checks={k: v for k, v in verdict['checks'].items() if not v['passed']},
                      reviewed_metrics={k: verdict['candidate'][k] for k in (
                          'success5', 'success10', 'planned_coverage', 'cep50_m', 'cep90_m', 'rmse_m')})
    elif verdict['stage'] == 'proposer-interrupted':
        result.update(failure_class='run-interrupted', stage='proposer', hypothesis_outcome='not-evaluated',
                      reason='CLI was invoked. Durable terminal and usage receipts are unavailable.')
    else:
        receipt = read(folder / 'proposer/runtime.json')
        result.update(failure_class='cli-infrastructure-failure', stage='proposer', hypothesis_outcome='not-evaluated',
                      reason='Legacy decoder treated the recognized startup warning as a forbidden item.',
                      provider_returncode=receipt['returncode'], reported_usage=receipt['usage'])
    return result


def history(output: Path):
    """Verify prior manifests and expose six attributable slots without raw data or unverified proposals."""
    output = output.resolve()
    manifest = read(output / 'manifest.json')
    recovery = manifest['transport_recovery']
    if recovery['original_dir'] != 'v5-ble-dev-001' or recovery['consumed_slots'] != 4:
        raise ValueError('Unexpected first-run continuation provenance')
    original = output.with_name(recovery['original_dir'])
    if runner.hashes(original) != recovery['original_sha256_by_path']:
        raise ValueError('Original v5-BLE run differs from the frozen continuation manifest')
    review = runner.review_run(output)
    if review['slots'] != 6 or review['candidates'] != [] or review != read(output / 'shortlist.json'):
        raise ValueError('Prior ledger is not the reviewed six-slot empty-shortlist run')
    events = runner.audit_rounds(output)
    statuses = [(e['executed'], e['verdict']['status'], e['verdict'].get('stage')) for e in events]
    expected = ([(False, 'slot-failed', 'proposer')] * 3 + [(False, 'slot-failed', 'proposer-interrupted')] +
                [(True, 'rejected-development', None)] * 2)
    if statuses != expected:
        raise ValueError('Unexpected scientific or operational outcomes in prior ledger')

    scoring = read(output / 'scoring-input.json')
    grid = scoring['grid']
    rows = archived_rows(grid)
    adaptive = scoring['positions']['adaptive']
    hold_s5 = aggregate(grid, scoring['positions']['hold_12s'])['success5']
    adaptive_s5 = aggregate(grid, adaptive)['success5']
    records = {event['id']: slot_record(output, event) for event in events}
    for event in events[4:]:
        slot = event['slot']
        record = records[event['id']]
        candidate = paired_positions(grid, read(output / event['id'] / 'predictions.json'))
        s5 = record['reviewed_metrics']['success5']
        record.update(s5_delta_vs_adaptive_pp=100 * (s5 - adaptive_s5),
                      s5_delta_vs_hold_pp=100 * (s5 - hold_s5),
                      paired_slice=paired_diagnostics(rows, grid, candidate, adaptive, slot))

    return dict(**records, source=dict(run=output.relative_to(ROOT).as_posix(),
                manifest_sha256=file_hash(output / 'manifest.json'), ledger_head=review['ledger_head'],
                shortlist=review['candidates'], adaptive_s5=adaptive_s5, hold_12s_s5=hold_s5),
                feedback=prior_feedback(output, events, records, grid, adaptive),
                interpretation=('The two verified tests combined an RSSI-domain position refit with their correction. '
                                'The paired outcomes judge the full candidates; they do not identify the correction effect alone. '
                                'Historical per-beacon residuals can include reference localization error. '
                                'The first four slots contain infrastructure/interruption evidence only.'))
