"""Export and review a development scorecard without distributing measurements or coordinates."""

import argparse
from collections import defaultdict
import gzip
import json
from math import dist, floor, isclose, isfinite, pi, sqrt
from pathlib import Path
from statistics import mean, median

from v5.researcher.io import ROOT, canonical, file_hash, read, write_new


SCORES = 'public-scoring.json.gz'
RECEIPT = 'public-receipt.json'
ARCHIVED = ('manifest.json', 'run-lock.json', 'metrics.json', 'research-verdict.json',
            'math-verify.json', 'noise-fit.json', 'research/call-01/verified_output.json',
            'research/research-state.json')
UNPUBLISHED_OUTPUTS = ('predictions.json.gz', 'research/call-01/events.jsonl',
                       'research/call-01/invocation.json', 'research/call-01/runtime.json',
                       'research/call-01/model_output.json', 'research/call-01/prompt.txt',
                       'research/call-01/schema.json', 'research/call-01/stderr.txt',
                       'research/call-01/termination.json')
CHI2 = 5.991464547107979


def _check_files(base, refs):
    for name, expected in refs.items():
        if file_hash(base / name) != expected:
            raise ValueError(f'Frozen byte hash disagrees for {name}')


def _ellipse(position, covariance, truth):
    dx, dy = (a - b for a, b in zip(truth, position, strict=True))
    (a, b), (c, d) = covariance
    det = a * d - b * c
    if det <= 0 or a <= 0 or not isclose(b, c, abs_tol=1e-9):
        raise ValueError('Invalid archived region covariance')
    hit = (d * dx**2 - (b + c) * dx * dy + a * dy**2) <= CHI2 * det
    return hit, pi * CHI2 * sqrt(det)


def _region(row, grid, truth):
    if row.get('region_bits') is not None:
        height, width = grid['shape']
        ox, oy = grid['origin_xy']
        step = grid['step_m']
        x, y = floor((truth[0] - ox) / step), floor((truth[1] - oy) / step)
        bits = bytes.fromhex(row['region_bits'])
        area = sum(byte.bit_count() for byte in bits) * step**2
        if not isclose(area, row['area_m2'], abs_tol=1e-10):
            raise ValueError('Invalid archived grid area')
        if not (0 <= x < width and 0 <= y < height):
            return False, area
        index = y * width + x
        return bool(bits[index // 8] & (1 << (7 - index % 8))), area
    if row.get('covariance') is not None:
        components = [_ellipse(row['position'], row['covariance'], truth)]
        components += [_ellipse(m['position'], m['covariance'], truth) for m in row['modes'][1:]]
        return any(hit for hit, _ in components), sum(area for _, area in components)
    return None, None


def _read_gzip(path):
    with gzip.open(path, 'rt', encoding='utf-8') as file:
        return json.load(file)


def _make_scores(bundle):
    grids, predictions = bundle['grid'], bundle['tracks']
    task_sizes = defaultdict(int)
    for grid in grids:
        task_sizes[grid['task']] += 1
    methods = {}
    for name, rows in predictions.items():
        by_task, log_scores = defaultdict(list), defaultdict(list)
        for grid, row in zip(grids, rows, strict=True):
            task = grid['task']
            if (task, grid['t_s']) != (row['task'], row['t_s']):
                raise ValueError('Archived case alignment failed')
            truth, position = grid['truth'], row['position']
            scoreable, emitted = truth is not None, position is not None
            error = dist(truth, position) if scoreable and emitted else None
            hit, area = _region(row, bundle['spatial_grid'], truth) if error is not None else (None, None)
            by_task[task].append([scoreable, emitted, error, hit, area])
            if row.get('prediction_count', 0):
                log_scores[task].append((row['log_predictive_density'], row['prediction_count']))
        methods[name] = [dict(cases=by_task[task],
                              log_score_sum=sum(value for value, _ in log_scores[task]),
                              packet_count=sum(count for _, count in log_scores[task]))
                         for task in task_sizes]
    return dict(format=1, columns=['scoreable', 'emitted', 'error_m', 'region_hit', 'region_area_m2'],
                tasks=list(task_sizes), methods=methods)


def _quantile(weighted, mass, fraction):
    cumulative = 0.
    for error, weight in sorted(weighted):
        cumulative += weight
        if cumulative >= fraction * mass - 1e-12:
            return error
    return None


def _summarize(task_numbers, tasks):
    weighted, by_task, regions, all_scored_regions, areas, score_parts = [], [], [], [], [], []
    for task, pack in zip(task_numbers, tasks, strict=True):
        cases, packet_count, score_sum = pack['cases'], pack['packet_count'], pack['log_score_sum']
        if not cases or type(packet_count) is not int or packet_count < 0 or not isfinite(score_sum):
            raise ValueError('Invalid scorecard task')
        count = sum(case[0] for case in cases)
        errors, results = [], []
        for scored, emitted, error, hit, area in cases:
            if (type(scored) is not bool or type(emitted) is not bool or
                    (error is not None) != (scored and emitted) or
                    (error is not None and (not isfinite(error) or error < 0)) or
                    (hit is not None and (type(hit) is not bool or error is None or area is None)) or
                    (area is not None and (hit is None or not isfinite(area) or area <= 0))):
                raise ValueError('Invalid scorecard case')
            if error is not None:
                errors.append(error)
            if hit is not None:
                results.append(hit)
                areas.append(area)
        if count:
            weighted.extend((error, 1 / count) for error in errors)
            all_scored_regions.append(sum(results) / count)
        if results:
            regions.append(mean(results))
        if packet_count:
            score_parts.append((score_sum, packet_count))
        by_task.append(dict(task=task, ticks=len(cases), scoreable=count,
                            outputs=sum(case[1] for case in cases), scoreable_outputs=len(errors),
                            **{f'success{r}': sum(error <= r for error in errors) / count if count else None
                               for r in (5, 10, 30)}))
    mass = sum(weight for _, weight in weighted)
    scored = [t for t in by_task if t['scoreable']]
    region_coverage = mean(regions) if regions else None
    n_packets = sum(n for _, n in score_parts)
    return dict(tasks=len(tasks), scheduled_ticks=sum(t['ticks'] for t in by_task),
                scoreable_ticks=sum(t['scoreable'] for t in by_task), outputs=sum(t['outputs'] for t in by_task),
                scoreable_outputs=len(weighted),
                **{f'success{r}': mean(t[f'success{r}'] for t in scored) if scored else None for r in (5, 10, 30)},
                planned_coverage=mean(t['outputs'] / t['ticks'] for t in by_task),
                cep50_m=_quantile(weighted, mass, .5), cep90_m=_quantile(weighted, mass, .9),
                rmse_m=sqrt(sum(e * e * w for e, w in weighted) / mass) if mass else None,
                per_task=by_task, region_count=len(areas), region_coverage=region_coverage,
                all_scored_region_coverage=mean(all_scored_regions) if regions else None,
                median_area=median(areas) if areas else None, packet_count=n_packets,
                rssi_log_density_per_packet=sum(score for score, _ in score_parts) / n_packets if n_packets else None,
                task_equal_rssi_log_density=mean(score / n for score, n in score_parts) if score_parts else None)


def _same(a, b):
    return a == b or (isinstance(a, float) and isinstance(b, float) and isclose(a, b, abs_tol=1e-10))


def _verify_outcomes(folder, data):
    archived = read(folder / 'metrics.json')
    verdict = read(folder / 'research-verdict.json')
    methods = data['methods']
    if data['format'] != 1 or set(archived) != set(methods) or len(data['tasks']) != 7:
        raise ValueError('Scorecard population mismatches the frozen study')
    actual = {}
    for name, task_rows in methods.items():
        summary = _summarize(data['tasks'], task_rows)
        reference = archived[name]
        for key in ('tasks', 'scheduled_ticks', 'scoreable_ticks', 'outputs', 'scoreable_outputs', 'success5',
                    'success10', 'success30', 'planned_coverage', 'cep50_m', 'cep90_m', 'rmse_m', 'per_task'):
            if not _same(summary[key], reference[key]):
                raise ValueError(f'Scorecard disagrees for {name}.{key}')
        for ours, preferred, historical in (
            ('region_count', 'region_count', 'credible95_count'),
            ('region_coverage', 'region95_coverage_given_region', 'credible95_coverage_given_region'),
            ('all_scored_region_coverage', 'region95_coverage_all_scored', 'credible95_coverage_all_scored'),
            ('packet_count', 'scored_packets', 'scored_rssi_packets'),
            ('rssi_log_density_per_packet', 'rssi_log_density_per_packet', None),
            ('task_equal_rssi_log_density', 'task_equal_rssi_log_density', 'mean_packet_log_density'),
        ):
            if preferred in reference or historical in reference:
                if not _same(summary[ours], reference.get(preferred, reference.get(historical))):
                    raise ValueError(f'Scorecard disagrees for {name}.{ours}')
        area = reference.get('area_m2_quantiles', {}).get('p50', reference.get('median_region_area_sum_m2'))
        if not _same(summary['median_area'], area):
            raise ValueError(f'Scorecard disagrees for {name}.median_area')
        actual[name] = summary
    proposal = read(folder / 'research/call-01/verified_output.json')
    if proposal != verdict['proposal'] or proposal != read(folder / 'run-lock.json')['proposal']:
        raise ValueError('Prospective proposal differs from the lock or verdict')
    if (proposal['contrast'], proposal['endpoint']) != ('temporal-effect', 'rssi_log_density_per_packet'):
        raise ValueError('Unexpected archived research question')
    candidate, control = (actual[name]['rssi_log_density_per_packet'] for name in ('shared-ou', 'shared'))
    effect = candidate - control
    if ((verdict['candidate'], verdict['reference']) != ('shared-ou', 'shared') or
            not _same(candidate, verdict['candidate_value']) or not _same(control, verdict['reference_value']) or
            not _same(effect, verdict['positive_is_benefit']) or not effect > 1e-12 or
            verdict['status'] != 'numerically-supported-development'):
        raise ValueError('Frozen V5 verdict does not recompute')
    shared = actual['shared']
    if (shared['tasks'], shared['scheduled_ticks'], shared['scoreable_ticks'], shared['packet_count']) != (7, 1010, 992, 3345):
        raise ValueError('Unexpected frozen shared-model denominators')
    return dict(methods=len(actual), shared_success5=shared['success5'], shared_cep90_m=shared['cep90_m'],
                v5_status=verdict['status'], v5_rssi_log_density_gain=effect,
                verification='aggregation from derived scores, not re-solving or verifying omitted coordinates')


def export(folder):
    manifest = read(folder / 'manifest.json')
    _check_files(folder, manifest)
    _check_files(ROOT, read(folder / 'run-lock.json')['sources'])
    data = _make_scores(_read_gzip(folder / 'predictions.json.gz'))
    outcome = _verify_outcomes(folder, data)
    if (folder / SCORES).exists() or (folder / RECEIPT).exists():
        raise FileExistsError('Public scorecard and receipt already exist')
    with (folder / SCORES).open('xb') as file, gzip.GzipFile(filename='', mode='wb', fileobj=file, mtime=0) as stream:
        stream.write(canonical(data).encode('utf-8'))
    original_runtime = read(folder / 'research/call-01/runtime.json')
    receipt = dict(format=1, scope='2024-06-26 development only; no raw measurements, coordinates or packet IDs',
                   input_sha256={name: file_hash(folder / name) for name in (*ARCHIVED, SCORES)},
                   locally_verified_withheld_sha256={name: manifest[name] for name in UNPUBLISHED_OUTPUTS},
                   model_source_sha256={name: sha for name, sha in read(folder / 'run-lock.json')['sources'].items()
                                        if '/probability_' in name},
                   model_call={key: original_runtime[key] for key in ('provider', 'status', 'usage', 'wall_seconds')},
                   notes='Full coordinates and raw model receipts remain in the original local archive. '
                         'This scorecard permits outcome aggregation and the directional verdict; it cannot audit '
                         'the coordinate-to-distance or packet-level likelihood calculations anew.')
    write_new(folder / RECEIPT, receipt)
    return outcome


def review(folder):
    receipt = read(folder / RECEIPT)
    if receipt['format'] != 1 or set(receipt['input_sha256']) != {*ARCHIVED, SCORES}:
        raise ValueError('Invalid public release receipt')
    _check_files(folder, receipt['input_sha256'])
    original = read(folder / 'manifest.json')
    for name in ARCHIVED:
        if name in original and original[name] != receipt['input_sha256'][name]:
            raise ValueError(f'Published artifact does not match original manifest: {name}')
    if receipt['locally_verified_withheld_sha256'] != {name: original[name] for name in UNPUBLISHED_OUTPUTS}:
        raise ValueError('References to withheld original artifacts disagree')
    locked = read(folder / 'run-lock.json')['sources']
    if receipt['model_source_sha256'] != {name: sha for name, sha in locked.items() if '/probability_' in name}:
        raise ValueError('Model source hash list differs from the study lock')
    _check_files(ROOT, receipt['model_source_sha256'])
    return _verify_outcomes(folder, _read_gzip(folder / SCORES))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('export', 'review'))
    parser.add_argument('--output', required=True, type=Path)
    options = parser.parse_args()
    print(canonical((export if options.action == 'export' else review)(options.output)))
