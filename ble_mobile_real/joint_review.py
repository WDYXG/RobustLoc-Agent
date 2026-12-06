"""Score archived joint RSSI outputs without importing or running a locator."""

from collections import Counter, defaultdict
import gzip
import json
from math import dist, isfinite, sqrt
from statistics import mean, median

import numpy as np

from v5.researcher.io import check_hashes, file_hash, read
from .research import joint_proposal, transport_v2, verifier


SCOPES = {'all': lambda n: True, 'lt3': lambda n: n < 3,
          '3-5': lambda n: 3 <= n <= 5, '6+': lambda n: n >= 6}
CHI2_95_2D = 5.991464547107979


def ellipse_95(position, covariance, truth):
    covariance = np.asarray(covariance, dtype=float)
    if covariance.shape != (2, 2) or not np.all(np.isfinite(covariance)):
        raise ValueError('Expected a finite 2D posterior covariance')
    if not np.allclose(covariance, covariance.T, atol=1e-9, rtol=1e-9):
        raise ValueError('Non-symmetric posterior covariance')
    chol = np.linalg.cholesky(covariance)
    white = np.linalg.solve(chol, np.subtract(truth, position))
    hit = float(white @ white) <= CHI2_95_2D
    area = float(np.pi * CHI2_95_2D * np.prod(np.diag(chol)))
    return hit, area


def uncertainty(rows, payloads):
    by_task = defaultdict(lambda: dict(n=0, regions=0, union=0, primary=0, areas=[]))
    modes, ranks, reasons, converged = Counter(), Counter(), Counter(), Counter()
    floors, elapsed = [], []
    for row, estimate in zip(rows, payloads, strict=True):
        branches = estimate.get('modes') or []
        modes[len(branches)] += 1
        reasons[estimate['reason']] += 1
        elapsed.append(estimate['latency_s'])
        converged['starts'] += estimate['starts']
        converged['converged_starts'] += estimate['converged_starts']
        converged['evaluations'] += estimate['evaluations']
        if estimate.get('information_rank') is not None:
            ranks[estimate['information_rank']] += 1
        if estimate.get('conditional_crlb_rmse_m') is not None:
            floors.append(estimate['conditional_crlb_rmse_m'])
        if row['truth'] is None:
            continue
        task = by_task[row['task']]
        task['n'] += 1
        if estimate['position'] is None or estimate.get('covariance') is None:
            continue
        hits = [ellipse_95(estimate['position'], estimate['covariance'], row['truth'])]
        hits += [ellipse_95(branch['position'], branch['covariance'], row['truth']) for branch in branches[1:]
                 if branch.get('covariance') is not None]
        task['regions'] += 1
        task['primary'] += hits[0][0]
        task['union'] += any(hit for hit, _ in hits)
        task['areas'].append(sum(area for _, area in hits))
    scored = [t for t in by_task.values() if t['regions']]
    region_count = sum(t['regions'] for t in scored)
    union = mean(t['union'] / t['regions'] for t in scored) if scored else None
    return dict(credible95_count=region_count,
                credible95_scored_count=sum(t['n'] for t in by_task.values()),
                credible95_union_coverage_given_region=union,
                credible95_primary_coverage_given_region=mean(t['primary'] / t['regions'] for t in scored)
                    if scored else None,
                credible95_union_coverage_all_scored=mean(t['union'] / t['n'] for t in by_task.values())
                    if by_task else None,
                credible95_coverage_error=abs(union - .95) if union is not None else None,
                credible95_median_area_sum_upper_bound_m2=median(a for t in scored for a in t['areas'])
                    if region_count else None,
                modes=dict(modes), conditional_information_rank=dict(ranks),
                median_conditional_full_rank_floor_m=median(floors) if floors else None,
                reasons=dict(reasons), optimization=dict(converged),
                elapsed_s=sum(elapsed), median_tick_s=median(elapsed), p95_tick_s=float(np.quantile(elapsed, .95)))


def score(grid, tracks):
    result = {}
    for scope, keep in SCOPES.items():
        indices = [i for i, row in enumerate(grid) if keep(row['beacon_count'])]
        group = [grid[i] for i in indices]
        table = {}
        for name, track in tracks.items():
            if len(track) != len(grid):
                raise ValueError('Prediction series differs from the locked grid')
            subset = [track[i] for i in indices]
            positions = verifier.paired_positions(group, [
                dict(task=p['task'], t_s=p['t_s'], position=p['position']) for p in subset])
            metrics = verifier.aggregate(group, positions)
            if 'latency_s' in subset[0]:
                metrics.update(uncertainty(group, subset))
            table[name] = metrics
        reference = table['explore03']['per_task']
        for name, metrics in table.items():
            metrics['task_s5_deltas_vs_explore03'] = [
                dict(task=a['task'], scored=a['scoreable'], difference=a['success5'] - b['success5'])
                for a, b in zip(metrics['per_task'], reference, strict=True) if a['scoreable']]
        result[scope] = table
    return result


def independent_totals(grid, predictions):
    """A separate task-balanced calculation checks all key metrics without the shared scorer."""
    task_rows = defaultdict(list)
    for row, estimate in zip(grid, predictions, strict=True):
        if (row['task'], row['t_s']) != (estimate['task'], estimate['t_s']):
            raise ValueError('Misaligned task or tick')
        task_rows[row['task']].append((row['truth'], estimate['position']))
    mass, error, s5, s10, coverage = [], [], [], [], []
    for rows in task_rows.values():
        coverage.append(sum(position is not None for _, position in rows) / len(rows))
        n = sum(truth is not None for truth, _ in rows)
        if not n:
            continue
        distances = [dist(truth, position) for truth, position in rows if truth is not None and position is not None]
        if any(not isfinite(d) for d in distances):
            raise ValueError('Non-finite error in independent scoring')
        s5.append(sum(d <= 5 for d in distances) / n)
        s10.append(sum(d <= 10 for d in distances) / n)
        mass.extend([1 / n] * len(distances))
        error.extend(distances)
    errors, weights = np.asarray(error), np.asarray(mass)
    ordered = np.argsort(errors)
    cp = None if not len(errors) else float(errors[ordered[np.searchsorted(
        np.cumsum(weights[ordered]), .9 * weights.sum() - 1e-12)]])
    return dict(success5=mean(s5), success10=mean(s10), planned_coverage=mean(coverage),
                cep90_m=cp, rmse_m=sqrt(np.average(errors**2, weights=weights)) if len(errors) else None)


def replay(output):
    manifest = read(output / 'manifest.json')
    check_hashes(manifest['sources'])
    for name, expected in manifest['outputs'].items():
        if file_hash(output / name) != expected:
            raise ValueError(f'Archived joint output changed: {name}')
    with gzip.open(output / 'predictions.json.gz', 'rt', encoding='utf-8') as stream:
        data = json.load(stream)
    table = score(data['grid'], data['tracks'])
    for name, track in data['tracks'].items():
        for metric, value in independent_totals(data['grid'], track).items():
            expected = table['all'][name][metric]
            if value != expected and (value is None or expected is None or
                                      not np.isclose(value, expected, rtol=0, atol=1e-11)):
                raise ValueError(f'Independent recomputation differs for {name}.{metric}')
    path = output / 'research/codex'
    if (path / 'verified_output.json').is_file():
        result, receipt = read(path / 'verified_output.json'), read(path / 'runtime.json')
        transport_v2.verify_receipt(path, result, receipt)
    verdict = joint_proposal.judge(output / 'research', table)
    if json.loads(json.dumps(table)) != read(output / 'metrics.json') or verdict != read(output / 'research-verdict.json'):
        raise ValueError('Saved metrics or V5 verdict differ from recomputation')
    return dict(methods=len(table['all']), strata=list(table), scheduled_ticks=len(data['grid']),
                scoreable_ticks=sum(row['truth'] is not None for row in data['grid']), verification='passed',
                research_verdict=verdict)
