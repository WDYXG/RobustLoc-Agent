"""Deterministic consumer. No candidate code, scores or verdicts from the model."""
from collections import defaultdict
from math import dist, isclose, isfinite, sqrt
from statistics import mean


def point(value):
    if value is None:
        return None
    if (not isinstance(value, list) or len(value) != 2 or
            any(type(x) not in (int, float) or not isfinite(x) for x in value)):
        raise ValueError("Expected a finite XY point or null")
    return value


def paired_positions(grid, prediction):
    expected = [(row["task"], row["t_s"]) for row in grid]
    actual = [(row["task"], row["t_s"]) for row in prediction]
    if actual != expected or len(set(actual)) != len(actual):
        raise ValueError("Prediction must preserve the entire ordered task grid, including null outputs")
    if any(set(row) != {"task", "t_s", "position"} for row in prediction):
        raise ValueError("Prediction includes unexpected fields")
    return [point(row["position"]) for row in prediction]


def weighted_quantile(weighted_errors, mass, fraction):
    cumulative = 0.0
    for error, weight in sorted(weighted_errors):
        cumulative += weight
        if cumulative >= fraction * mass - 1e-12:
            return error
    return None


def aggregate(grid, positions):
    """Recompute from XY and independent reference, using the phase-2 weighting convention."""
    tasks = defaultdict(list)
    for row, position in zip(grid, positions, strict=True):
        truth = row["truth"]
        error = dist(truth, position) if truth is not None and position is not None else None
        if error is not None and (not isfinite(error) or not isfinite(error * error)):
            raise ValueError("Non-finite error")
        tasks[row["task"]].append((truth is not None, position is not None, error))
    if not tasks:
        raise ValueError("Empty scoring grid")
    summaries, weighted_errors = [], []
    for task, timepoints in tasks.items():
        scored = [(emitted, error) for scored, emitted, error in timepoints if scored]
        errors = [error for _, error in scored if error is not None]
        n = len(scored)
        weighted_errors.extend((error, 1 / n) for error in errors)
        successes = {f"success{radius}": sum(e <= radius for e in errors) / n if n else None
                     for radius in (5, 10, 30)}
        summaries.append(dict(task=task, ticks=len(timepoints), scoreable=n,
                              outputs=sum(row[1] for row in timepoints),
                              scoreable_outputs=len(errors), **successes))
    scored = [task for task in summaries if task["scoreable"]]
    mass = sum(w for _, w in weighted_errors)
    sum_squared_error = sum(e * e * w for e, w in weighted_errors)
    return dict(tasks=len(tasks), scheduled_ticks=len(grid),
                scoreable_ticks=sum(t["scoreable"] for t in summaries),
                outputs=sum(t["outputs"] for t in summaries),
                scoreable_outputs=len(weighted_errors),
                **{f"success{r}": mean(t[f"success{r}"] for t in scored) if scored else None
                   for r in (5, 10, 30)},
                planned_coverage=mean(t["outputs"] / t["ticks"] for t in summaries),
                cep50_m=weighted_quantile(weighted_errors, mass, .5),
                cep90_m=weighted_quantile(weighted_errors, mass, .9),
                rmse_m=sqrt(sum_squared_error / mass) if mass and isfinite(sum_squared_error) else None,
                per_task=summaries)


def baseline_metrics(grid, controls, historical):
    results = {}
    for name, positions in controls.items():
        metrics = aggregate(grid, positions)
        for key, actual in metrics.items():
            if key == "per_task":
                continue
            reference = historical[name][key]
            if actual != reference and (actual is None or reference is None or
                                        not isclose(actual, reference, rel_tol=0, abs_tol=1e-10)):
                raise ValueError(f"Frozen baseline mismatch: {name}.{key}")
        results[name] = metrics
    return results


def evaluate(grid, prediction, controls, gates):
    positions = paired_positions(grid, prediction)
    candidate = aggregate(grid, positions)
    hold, adaptive = controls["hold_12s"], controls["adaptive"]
    checks = {}
    for key, op, bound in (
        ("success5", "hold_gain", hold["success5"] + gates["hold_s5_gain"]),
        ("success5", "adaptive_floor", adaptive["success5"]),
        ("success10", "hold_floor", hold["success10"] - gates["hold_s10_loss"]),
        ("planned_coverage", "hold_floor", hold["planned_coverage"] - gates["hold_coverage_loss"]),
        ("cep90_m", "hold_ceiling", hold["cep90_m"] * gates["hold_error_ratio"]),
        ("rmse_m", "hold_ceiling", hold["rmse_m"] * gates["hold_error_ratio"]),
    ):
        actual = candidate[key]
        passed = actual is not None and (actual <= bound if op == "hold_ceiling" else actual >= bound)
        checks[f"{key}_{op}"] = dict(actual=actual, bound=bound, passed=passed)
    paired = []
    for trial, reference in zip(candidate["per_task"], hold["per_task"], strict=True):
        assert trial["task"] == reference["task"] and trial["scoreable"] == reference["scoreable"]
        delta = trial["success5"] - reference["success5"] if trial["scoreable"] else None
        paired.append(dict(task=trial["task"], n=trial["scoreable"], delta_s5=delta))
    sparse = [(row, xy) for row, xy in zip(grid, positions, strict=True)
              if row["beacon_count"] < 3 and row["truth"] is not None]
    sparse_candidate = aggregate(*zip(*sparse)) if sparse else None
    failures = {}
    for row, xy in zip(grid, positions, strict=True):
        if row['truth'] is None:
            continue
        error = dist(row['truth'], xy) if xy is not None else None
        if error is None or error > 5:
            kind = 'no-output' if error is None else 'over-5m'
            failures.setdefault((row['task'], kind), dict(task=row['task'], t_s=row['t_s'], kind=kind,
                                                          beacons=row['beacon_count'], error_m=error))
    return dict(status="accepted-development" if all(c["passed"] for c in checks.values())
                else "rejected-development", checks=checks, candidate=candidate, paired_vs_hold=paired,
                sparse_candidate=sparse_candidate, failure_examples=list(failures.values()))


def shortlist(events, limit):
    accepted = [event for event in events if event["verdict"]["status"] == "accepted-development"]

    def order(event):
        m = event["verdict"]["candidate"]
        return -m["success5"], m["cep90_m"], m["rmse_m"], event["slot"]

    return [event["id"] for event in sorted(accepted, key=order)[:limit]]
