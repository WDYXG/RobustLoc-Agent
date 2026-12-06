"""Recompute paired diagnostics on the frozen scoring grid without changing its gates."""
from collections import defaultdict
from math import dist

from .verifier import aggregate, paired_positions, point


REFERENCES = ('hold_12s', 'adaptive')


def metrics(grid, positions):
    result = aggregate(grid, positions)
    del result['per_task']
    return result


def errors(grid, positions):
    return [dist(truth, position) if position is not None else None
            for row, position in zip(grid, positions, strict=True)
            if (truth := row['truth']) is not None]


def transitions(candidate, reference, radius):
    counts = dict(gained=0, lost=0, both_success=0, both_failure=0)
    categories = {(True, False): 'gained', (False, True): 'lost',
                  (True, True): 'both_success', (False, False): 'both_failure'}
    for left, right in zip(candidate, reference, strict=True):
        pair = left is not None and left <= radius, right is not None and right <= radius
        counts[categories[pair]] += 1
    return counts


def compare(grid, candidate, references, candidate_metrics, reference_metrics):
    candidate_errors = errors(grid, candidate)
    report = {}
    for name in REFERENCES:
        baseline_errors = errors(grid, references[name])
        baseline = reference_metrics[name]
        pair = {}
        for radius in (5, 10):
            success = candidate_metrics[f'success{radius}']
            reference_success = baseline[f'success{radius}']
            pair[f'delta_s{radius}'] = None if success is None else success - reference_success
            pair[f'at_{radius}m'] = transitions(candidate_errors, baseline_errors, radius)
        report[name] = pair
    return report


def diagnose(grid, trace, positions):
    """Return task-equal differences in fractions and paired event counts on scoreable ticks."""
    candidate = paired_positions(grid, trace)
    if any(len(control) != len(grid) for control in positions.values()):
        raise ValueError('Reference position count differs from the frozen scoring grid')
    controls = {name: [point(value) for value in values] for name, values in positions.items()}
    overall = compare(grid, candidate, controls, metrics(grid, candidate),
                      {name: metrics(grid, controls[name]) for name in REFERENCES})

    def subset(indices, names):
        subgrid = [grid[i] for i in indices]
        trial = [candidate[i] for i in indices]
        references = {name: [controls[name][i] for i in indices] for name in names}
        trial_metrics = metrics(subgrid, trial)
        reference_metrics = {name: metrics(subgrid, values) for name, values in references.items()}
        paired = compare(subgrid, trial, references, trial_metrics, reference_metrics)
        return trial_metrics, reference_metrics, paired

    tasks = defaultdict(list)
    sparse = []
    for index, row in enumerate(grid):
        tasks[row['task']].append(index)
        if row['truth'] is not None and row['beacon_count'] < 3:
            sparse.append(index)
    per_task = []
    for task, indices in tasks.items():
        trial_metrics, _, paired = subset(indices, REFERENCES)
        per_task.append(dict(task=task, candidate=trial_metrics, references=paired))
    if sparse:
        trial_metrics, reference_metrics, paired = subset(sparse, controls)
    else:
        trial_metrics = None
        reference_metrics = dict.fromkeys(controls)
        paired = dict.fromkeys(REFERENCES)
    return dict(overall=overall, per_task=per_task,
                sparse_lt3=dict(scoreable_ticks=len(sparse), candidate=trial_metrics,
                                controls=reference_metrics, paired=paired))
