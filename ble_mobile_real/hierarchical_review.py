"""Outcome-only scoring and V5 verdicts for the hierarchical RSSI study."""

from collections import Counter, defaultdict
from math import hypot
from statistics import mean, median

from .joint_review import ellipse_95, independent_totals
from .research import hierarchical_protocol as protocol
from .research.verifier import aggregate, paired_positions


def speed_layer(row):
    speed = row['truth_speed_m_s']
    return ('unknown' if speed is None else 'stationary' if abs(speed) <= .02 else
            'slow' if abs(speed) <= .10 else 'above-.10')


def evaluate(grid, estimates):
    basic = [dict(task=p['task'], t_s=p['t_s'], position=p['position']) for p in estimates]
    positions = paired_positions(grid, basic)
    result = aggregate(grid, positions)
    for name, value in independent_totals(grid, estimates).items():
        expected = result[name]
        if value != expected and (value is None or expected is None or abs(value - expected) > 1e-10):
            raise ValueError(f'Independent scorer disagrees on {name}')
    regions, stationary, lag = defaultdict(list), [], defaultdict(list)
    unscored_modes, uses_motion, log_parts, calibration_shift = Counter(), 0, defaultdict(list), defaultdict(list)
    speeds = defaultdict(list)
    for row, tick in zip(grid, estimates, strict=True):
        task = row['task']
        if tick.get('prediction_count', 0):
            log_parts[task].append((tick['log_predictive_density'], tick['prediction_count']))
        if tick.get('motion_activated'):
            uses_motion += 1
        if tick.get('calibration_deviation') is not None:
            cal = tick['calibration_deviation']
            calibration_shift[task].append((hypot(*cal[:-1]), abs(cal[-1])))
        modes = tick.get('modes') or []
        unscored_modes[str(len(modes))] += 1
        if row['truth'] is None:
            continue
        layer = speed_layer(row)
        lag[layer].append((row, tick['position']))
        if tick['position'] is None:
            regions[task].append((False, False, None))
            continue
        if modes and modes[0].get('velocity_m_s') is not None:
            estimated = hypot(*modes[0]['velocity_m_s'])
            speeds[layer].append(estimated)
            if layer == 'stationary':
                stationary.append(estimated)
        if tick.get('covariance') is not None:
            hits = [ellipse_95(tick['position'], tick['covariance'], row['truth'])]
            hits += [ellipse_95(m['position'], m['covariance'], row['truth']) for m in modes[1:]]
            regions[task].append((True, any(hit for hit, _ in hits), sum(area for _, area in hits)))
        else:
            regions[task].append((False, False, None))
    present = [[row for row in ticks if row[0]] for ticks in regions.values()]
    present = [ticks for ticks in present if ticks]
    union = mean(sum(hit for _, hit, _ in ticks) / len(ticks) for ticks in present) if present else None
    result.update(
        stationary_speed_median_m_s=median(stationary) if stationary else None,
        stationary_speed_outputs=len(stationary), motion_activated_ticks=uses_motion,
        speed={k: dict(aggregate(*zip(*pairs)), estimated_velocity_count=len(speeds[k]),
                       estimated_speed_median_m_s=median(speeds[k]) if speeds[k] else None)
               for k, pairs in lag.items()},
        credible95_count=sum(len(ticks) for ticks in present),
        credible95_coverage_given_region=union,
        credible95_coverage_all_scored=mean(sum(hit for _, hit, _ in ticks) / len(ticks)
                                           for ticks in regions.values()) if present else None,
        credible95_coverage_error=abs(union - .95) if present else None,
        median_region_area_sum_m2=median(a for ticks in present for _, _, a in ticks) if present else None,
        modes=dict(unscored_modes), reasons=dict(Counter(tick.get('reason', 'archive') for tick in estimates)),
        mean_packet_log_density=mean(sum(ll for ll, _ in parts) / sum(n for _, n in parts)
                                    for parts in log_parts.values()) if log_parts else None,
        scored_rssi_packets=sum(n for parts in log_parts.values() for _, n in parts),
        task_packet_log_density={str(task): sum(ll for ll, _ in parts) / sum(n for _, n in parts)
                                 for task, parts in log_parts.items()},
        calibration_shift={str(task): dict(median_intercept_l2_db=median(a for a, _ in samples),
                                            median_abs_slope_shift_db_decade=median(b for _, b in samples))
                           for task, samples in calibration_shift.items()},
    )
    return result


def verdict(slot, proposal, model, reference, table, grid, tracks):
    a, b = table[model], table[reference]
    metric = proposal['primary_metric']
    new, old = a[metric], b[metric]
    diff = None if new is None or old is None else (new - old if protocol.METRICS[metric] == 'higher' else old - new)
    direction = ('unresolved-missing-support' if diff is None else 'numerically-supported-development' if diff > 1e-12
                 else 'contrary-development' if diff < -1e-12 else 'no-directional-difference')
    metrics = ('success5', 'success10', 'cep90_m', 'rmse_m', 'planned_coverage', 'stationary_speed_median_m_s',
               'credible95_count', 'credible95_coverage_given_region', 'median_region_area_sum_m2',
               'mean_packet_log_density', 'motion_activated_ticks')
    paired = [(r, a['position'], b['position']) for r, a, b in zip(grid, tracks[model], tracks[reference], strict=True)
              if r['truth'] is not None and a['position'] is not None and b['position'] is not None]
    tails = None
    if paired:
        rows, model_xy, reference_xy = zip(*paired)
        tails = dict(scored=len(rows), candidate_m=aggregate(rows, model_xy)['cep90_m'],
                     reference_m=aggregate(rows, reference_xy)['cep90_m'])
    return dict(slot=slot, configuration=proposal['configuration'], executed=True, primary_metric=metric, status=direction,
                positive_is_benefit=diff, reference=reference, model=model,
                common_output_cep90=tails,
                comparison='architecture vs archived rolling MAP, fixed tick grid, differing packet reuse' if slot == 'B'
                    else 'matched fresh packet input, one mechanism varied',
                candidate_metrics={metric: a[metric] for metric in metrics},
                reference_metrics={metric: b[metric] for metric in metrics},
                paired_task_s5_differences=[dict(task=x['task'], difference=x['success5'] - y['success5'])
                                           for x, y in zip(a['per_task'], b['per_task'], strict=True)])
