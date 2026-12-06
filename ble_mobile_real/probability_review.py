"""Independent outcome scoring for the frozen-grid probability experiment."""

from collections import Counter, defaultdict
from math import floor, isclose
from statistics import mean

import numpy as np

from .hierarchical_review import speed_layer
from .joint_review import independent_totals
from .research.verifier import aggregate, paired_positions


def survey_region(row, grid, truth):
    height, width = grid['shape']
    dx = grid['step_m']
    ox, oy = grid['origin_xy']
    bits = bytes.fromhex(row['region_bits'])
    if len(bits) != (height * width + 7) // 8:
        raise ValueError('Wrong spatial mask size')
    enabled = sum(byte.bit_count() for byte in bits)
    if not isclose(enabled * dx**2, row['area_m2'], rel_tol=1e-10, abs_tol=1e-10):
        raise ValueError('Region area differs from mask')
    if not .95 - 1e-12 <= row['region_probability'] <= 1 + 1e-12:
        raise ValueError('Region posterior mass does not meet its declared target')
    ix, iy = floor((truth[0] - ox) / dx), floor((truth[1] - oy) / dx)
    if not (0 <= ix < width and 0 <= iy < height):
        return False, True
    index = iy * width + ix
    return bool(bits[index // 8] & (1 << (7 - index % 8))), False


def quantiles(values):
    return {f'p{q:02d}': float(np.percentile(values, q)) for q in (5, 50, 90, 95, 100)} if values else {}


def correlation(x, y):
    return float(np.corrcoef(x, y)[0, 1]) if len(x) > 1 and np.ptp(x) > 0 and np.ptp(y) > 0 else None


def review(grid, predictions, spatial_grid):
    positions = paired_positions(grid, [{k: row[k] for k in ('task', 't_s', 'position')} for row in predictions])
    result = aggregate(grid, positions)
    for metric, value in independent_totals(grid, predictions).items():
        reference = result[metric]
        if reference != value and (reference is None or value is None or not isclose(reference, value, abs_tol=1e-10)):
            raise ValueError(f'Independent task aggregation mismatches {metric}')
    by_task = defaultdict(list)
    groups = defaultdict(list)
    packet_scores = defaultdict(list)
    innovations = defaultdict(list)
    areas, conditions, masses, boundary_mass = [], [], [], []
    diagnostics = Counter()
    for row, pred in zip(grid, predictions, strict=True):
        task = row['task']
        count = pred['prediction_count']
        samples = pred['innovations']
        if count != pred['packets'] or len(samples) != count or pred['late_packets']:
            raise ValueError('Archived packet scoring is incomplete or includes unsupported late packets')
        if count:
            packet_scores[task].append((pred['log_predictive_density'], count))
        for inn in samples:
            if inn['measurement_s'] > row['t_s']:
                raise ValueError('Future innovation entered past score')
            innovations[task, inn['beacon_id']].append(inn)
        if pred['max_predictive_covariance_condition'] is not None:
            conditions.append(pred['max_predictive_covariance_condition'])
        diagnostics['epochs'] += pred['measurement_epochs']
        diagnostics['multiple_region_components'] += len(pred['modes']) > 1
        if row['truth'] is None:
            continue
        groups[speed_layer(row)].append((row, pred['position']))
        groups['sparse' if row['beacon_count'] < 3 else '3-5' if row['beacon_count'] < 6 else '6+'].append(
            (row, pred['position']))
        has = pred['position'] is not None and pred['region_bits'] is not None
        hit, outside = survey_region(pred, spatial_grid, row['truth']) if has else (False, False)
        by_task[task].append((has, hit))
        if has:
            areas.append(pred['area_m2'])
            masses.append(pred['region_probability'])
            boundary_mass.append(pred['boundary_mass'])
            diagnostics['truth_outside_grid_on_output'] += outside
    per_task_regions = [[hit for has, hit in samples if has] for samples in by_task.values()]
    conditional = [mean(parts) for parts in per_task_regions if parts]
    coverage = mean(conditional) if conditional else None
    task_log_density = {str(task): sum(ll for ll, _ in parts) / sum(n for _, n in parts)
                        for task, parts in packet_scores.items()}
    lagged = {'residual_db': ([], []), 'standardized': ([], []), 'whitened': ([], [])}
    for entries in innovations.values():
        for left, right in zip(entries, entries[1:]):
            if left['measurement_s'] >= right['measurement_s']:
                raise ValueError('Repeated or unsorted measurement in innovations')
            for name, (x, y) in lagged.items():
                x.append(left[name])
                y.append(right[name])
    result.update(
        strata={layer: aggregate(*zip(*pairs)) for layer, pairs in groups.items()},
        task_equal_rssi_log_density=mean(task_log_density.values()) if task_log_density else None,
        task_log_density=task_log_density, scored_packets=sum(len(items) for items in innovations.values()),
        rssi_log_density_per_packet=sum(ll for parts in packet_scores.values() for ll, _ in parts) /
            sum(n for parts in packet_scores.values() for _, n in parts) if packet_scores else None,
        adjacent_innovation_correlation={name: correlation(*values) for name, values in lagged.items()},
        adjacent_innovation_pairs=len(lagged['residual_db'][0]),
        region95_coverage_given_region=coverage,
        region95_coverage_gap=abs(coverage - .95) if coverage is not None else None,
        region95_coverage_all_scored=mean(sum(hit for _, hit in samples) / len(samples) for samples in by_task.values()),
        region_count=len(areas), area_m2_quantiles=quantiles(areas), posterior_mass_quantiles=quantiles(masses),
        grid_boundary_mass_quantiles=quantiles(boundary_mass), epoch_covariance_condition_quantiles=quantiles(conditions),
        output_reasons=dict(Counter(p['reason'] for p in predictions)), diagnostics=dict(diagnostics))
    return result
