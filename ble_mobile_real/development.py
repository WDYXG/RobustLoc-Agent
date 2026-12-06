"""Phase 2 only. Fit July 3 and replay June 26; no validation/test entry point."""
import argparse
from collections import Counter, defaultdict
from dataclasses import asdict
import gzip
from hashlib import sha256
from io import TextIOWrapper
import json
from pathlib import Path
import subprocess
import tempfile

import numpy as np
import pandas as pd
import scipy

from ble_mobile.evaluate import weighted_quantile
from ble_mobile.tracker import WINDOW_CONFIGS

from . import audit
from .observations import METHODS, HOLD_SECONDS, Packet, Trackers, calibrate_window, causal_windows

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
AUDIT_MANIFEST = HERE / "data_manifest.json"
CV_LOCK = ROOT / "ble_mobile/runs/mobile-001/FINAL_LOCK.json"
ADAPTIVE_LOCK = ROOT / "ble_mobile/runs/adaptive-001/FINAL_LOCK.json"
MAIN_WIDTH_S = 10
PHASE2_DATES = {"calibration": "2024-07-03", "development": "2024-06-26"}
SPEED_BINS = ("<=0.02", "0.02-0.08", "0.08-0.15", ">0.15", "unavailable")
MOTION_STATES = ("stationary", "constant", "turn", "variable", "unknown")


def hash_bytes(data):
    return sha256(data).hexdigest()


def load_phase2(repo, prior):
    """Read only the two manifest paths authorized for this stage."""
    if prior["source"]["commit"] != audit.COMMIT:
        raise ValueError("Unexpected source commit")
    readme = audit.git(repo, "show", f"{audit.COMMIT}:README.md")
    if hash_bytes(readme) != prior["source"]["readme_sha256"]:
        raise ValueError("Source README digest mismatch")
    anchors = audit.anchor_map(readme.decode("utf-8"))
    if {k:v["xyz_m"] for k,v in prior["per_beacon"].items()} != anchors:
        raise ValueError("Anchor geometry differs from phase 1")
    captures, inputs = {}, {}
    for split, date in PHASE2_DATES.items():
        if audit.DATES[split] != date or prior["proposed_split"][split]["date"] != date:
            raise ValueError("Phase 1 date split changed")
        entries = [(path, info) for path, info in prior["files"].items() if info["date"] == date]
        if len(entries) != 1:
            raise ValueError(f"Expected exactly one input file for {split}")
        path, info = entries[0]
        data = audit.git(repo, "show", f"{audit.COMMIT}:{path}")
        if hash_bytes(data) != info["sha256"] or len(data) != info["bytes"]:
            raise ValueError(f"Input digest mismatch: {path}")
        frame = audit.parse_capture(data, anchors, path)
        if frame.TIMESTAMP.iat[0][:10] != date or len(frame) != info["packets"]:
            raise ValueError(f"Input date or row count mismatch: {path}")
        # Check, but never infer alternate task boundaries from development outcomes.
        expected = [(r["task"], r["first"], r["last"], r["packets"]) for r in info["tasks"]]
        actual = [(int(k), g.TIMESTAMP.iat[0], g.TIMESTAMP.iat[-1], len(g))
                  for k,g in frame.groupby("task", sort=False)]
        if actual != expected:
            raise ValueError(f"Phase 1 task segmentation mismatch: {path}")
        captures[split] = frame
        inputs[split] = dict(path=path, date=date, sha256=info["sha256"], packets=len(frame))
    return captures, anchors, inputs


def train_calibration(capture, anchors, prior_fit):
    if set(capture.TIMESTAMP.str[:10]) != {PHASE2_DATES["calibration"]}:
        raise ValueError("Calibration receives only its authorized date")
    fitted = audit.fit(capture, anchors)
    if fitted["rank"] != fitted["columns"] or fitted["slope_db_per_decade"] >= 0:
        raise ValueError("Calibration rank or slope check failed")
    for actual, expected in ((fitted["slope_db_per_decade"], prior_fit["slope_db_per_decade"]),
                             (fitted["residual"]["rmse_db"], prior_fit["residual"]["rmse_db"]),
                             (fitted["residual"]["robust_sigma_db"], prior_fit["residual"]["robust_sigma_db"])):
        if not np.isclose(actual, expected, rtol=0, atol=1e-9):
            raise ValueError("Calibration disagrees with the phase 1 fit")
    return dict(date=PHASE2_DATES["calibration"], target_height_m=audit.TARGET_Z,
                anchors_xyz_m=anchors, intercepts_dbm={m:fitted["per_beacon"][m]["intercept_dbm"]
                                                     for m in anchors},
                slope_db_per_decade=fitted["slope_db_per_decade"],
                sigma_r_db=fitted["residual"]["robust_sigma_db"], diagnostics=fitted)


def frozen_configs():
    cv = json.loads(CV_LOCK.read_text(encoding="utf-8"))["methods"]["cv-coast"]
    final = json.loads(ADAPTIVE_LOCK.read_text(encoding="utf-8"))
    if cv != final["kalman"] or final["preferred"] != final["adaptive"]:
        raise ValueError("Frozen methods disagree")
    return cv, final["config"]


def task_episodes(capture):
    """Use the audited packet-defined task starts for offline replay isolation."""
    starts = capture.groupby("task", sort=False).s.first()
    return list(zip(starts.index, starts.tolist(), strict=True))


def replay(packets, episodes, anchors, model, width, cv_config, adaptive_config):
    """Observation-only prediction. Task starts schedule isolation, not estimator inputs."""
    centre = np.mean(list(anchors.values()), axis=0)[:2]
    state = None
    episode_index = -1
    for window in causal_windows(packets, width):
        t = window.t
        while episode_index + 1 < len(episodes) and episodes[episode_index + 1][1] <= t:
            episode_index += 1
            state = Trackers(cv_config, adaptive_config, centre)
        if state is None:
            raise ValueError("Grid precedes the first task")
        task, start = episodes[episode_index]
        observed = calibrate_window(window, anchors, model)
        # Relative task time keeps the source clock independent of the Kalman state.
        updates, motion, attempted = state.step(t-start, observed)
        evidence = [asdict(reading) | dict(slant_range_m=float(r), scale_m=float(scale),
                    below_height=bool(r < abs(xyz[2]-observed.target_z)))
                    for reading,r,scale,xyz in zip(window.readings, observed.slant_range_m,
                                                   observed.scale_m, observed.xyz, strict=True)]
        yield dict(t_s=t, task=int(task), beacon_count=len(evidence), observations=evidence,
                   motion=motion, partial_attempt=attempted,
                   estimates={name:dict(position=None if up.position is None else up.position.tolist(),
                                        reason=up.reason, age_s=up.age_s,
                                        position_sd=up.position_sd, nis=up.innovation_nis)
                              for name,up in updates.items()})


def attach_scores(predictions, capture):
    """Join reference fields only after all predictions have been materialized."""
    grid = np.array([r["t_s"] for r in predictions])
    xyz, _, causes = audit.reference_at_grid(capture, grid)
    u = audit.truth_rows(capture)
    times = u.s.to_numpy()
    nearest_right = np.minimum(np.searchsorted(times, grid), len(times)-1)
    nearest_left = np.maximum(nearest_right-1, 0)
    nearer = np.where(grid-times[nearest_left] <= times[nearest_right]-grid, nearest_left, nearest_right)
    task_labels = capture.groupby("task").TRAJ.first().to_dict()
    for pred, truth, cause, idx in zip(predictions, xyz, causes, nearer, strict=True):
        truth_xy = truth.tolist() if np.isfinite(truth).all() else None
        label = u.iloc[idx]
        velocity = (abs(float(label.VELOCITY_LINEAR)) if truth_xy is not None and
                    label.task == pred["task"] and abs(label.s-pred["t_s"]) <= 2 else None)
        for row in pred["estimates"].values():
            point = row["position"]
            row["error_m"] = (float(np.linalg.norm(truth - point))
                              if truth_xy is not None and point is not None else None)
        pred.update(truth_xy_m=truth_xy, truth_reason=str(cause), truth_speed_m_s=velocity,
                    route=task_labels[pred["task"]])
    return predictions


def count_phase1_truth_exclusions(prior):
    """Reconcile all-date totals from the phase-1 metadata, not held-out CSV reads."""
    result = {}
    for path,info in prior["files"].items():
        # All unscoreable ticks come from >20 s gaps or inter-task boundaries.
        seconds = lambda stamp: int(stamp[-8:-6])*3600 + int(stamp[-5:-3])*60 + int(stamp[-2:])
        tick_set = set(audit.output_grid([seconds(info["first"]), seconds(info["last"])]))

        def inside(left, right):
            lo, hi = seconds(left), seconds(right)
            return {t for t in tick_set if lo < t < hi}

        long_gaps = set().union(*(inside(g["before"], g["after"]) for g in info["long_gaps"]))
        mission = info["tasks"]
        transitions = set().union(*(inside(a["last"], b["first"]) for a,b in zip(mission, mission[1:])))
        counts = dict(grid_ticks=len(tick_set), gap_over_20s=len(long_gaps),
                      between_tasks=len(transitions - long_gaps), overlap=len(transitions & long_gaps))
        expected = info["windows_s"][str(MAIN_WIDTH_S)]
        if counts["grid_ticks"] != expected["grid_ticks"] or (
            len(tick_set)-len(long_gaps | transitions) != expected["truth_scoreable"]
        ):
            raise ValueError(f"Phase 1 truth accounting did not reconcile: {path}")
        result[path] = counts
    return result


def group_tasks(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row["task"]].append(row)
    return groups


def scoreable(row):
    return row["truth_xy_m"] is not None


def score_method(rows, method):
    """Each task has equal mass; threshold denominators retain every scored tick."""
    all_groups = group_tasks(rows)
    scored = [g for g in group_tasks(r for r in rows if scoreable(r)).values() if g]
    if not all_groups:
        return None

    def emitted(row):
        return row["estimates"][method]["position"] is not None

    def error(row):
        return row["estimates"][method]["error_m"]

    def mean(values):
        return float(np.mean(values)) if len(values) else None

    def q(values, weights, quantile):
        return weighted_quantile(list(zip(values, weights, strict=True)), quantile)

    values, weights, intervals, interval_weights, ages, age_weights = [], [], [], [], [], []
    coverage, full, continuity, continuous_success = [], [], [], []
    for task_rows in all_groups.values():
        coverage.append(mean([emitted(r) for r in task_rows]))
        full.append(all(emitted(r) for r in task_rows))
        adjacent = [(a,b) for a,b in zip(task_rows, task_rows[1:]) if b["t_s"]-a["t_s"]==audit.STEP]
        if adjacent:
            continuity.append(mean([emitted(a) and emitted(b) for a,b in adjacent]))
        scored_adjacent = [(a,b) for a,b in adjacent if scoreable(a) and scoreable(b)]
        if scored_adjacent:
            continuous_success.append(mean([all(error(r) is not None and error(r)<=10 for r in (a,b))
                                            for a,b in scored_adjacent]))
        produced = [r for r in task_rows if emitted(r)]
        times = [r["t_s"] for r in produced]
        gaps = np.diff(times)
        intervals.extend(gaps.tolist())
        interval_weights.extend([1/len(gaps)]*len(gaps) if len(gaps) else [])
        task_ages = [r["estimates"][method]["age_s"] for r in produced
                     if r["estimates"][method]["age_s"] is not None]
        ages.extend(task_ages)
        age_weights.extend([1/len(task_ages)]*len(task_ages) if task_ages else [])
    for group in scored:
        for row in group:
            value = error(row)
            if value is not None:
                values.append(value)
                weights.append(1/len(group))
    success = {f"success{t}": mean([sum(error(r) is not None and error(r)<=t for r in group)/len(group)
                                   for group in scored]) for t in (5,10,30)}
    cov = mean(coverage)
    median = q(values,weights,.5)
    return dict(tasks=len(all_groups), tasks_with_truth=len(scored), scheduled_ticks=len(rows),
                scoreable_ticks=sum(map(len,scored)), outputs=sum(emitted(r) for r in rows),
                no_outputs=sum(not emitted(r) for r in rows),
                scoreable_outputs=len(values), **success, cep50_m=median,
                median_error_m=median, cep90_m=q(values,weights,.90),
                rmse_m=float(np.sqrt(np.average(np.square(values),weights=weights))) if values else None,
                planned_coverage=cov, planned_no_output_rate=1-cov,
                scoreable_coverage=mean([sum(emitted(r) for r in g)/len(g) for g in scored]),
                complete_task_rate=mean(full), adjacent_output_rate=mean(continuity),
                adjacent_success10_rate=mean(continuous_success),
                output_interval_p50_s=q(intervals,interval_weights,.5),
                output_interval_p90_s=q(intervals,interval_weights,.9),
                output_age_p50_s=q(ages,age_weights,.5), output_age_p90_s=q(ages,age_weights,.9))


def speed_bin(speed):
    if speed is None:
        return SPEED_BINS[4]
    return SPEED_BINS[0 if speed<=.02 else 1 if speed<.08 else 2 if speed<=.15 else 3]


def beacon_bin(n):
    return "0" if n==0 else "1-2" if n<=2 else "3-5" if n<=5 else "6-10" if n<=10 else "11+"


def pair_adaptive_hold(rows):
    per_task = {}
    patterns = Counter()
    for task, group in group_tasks(rows).items():
        stats = Counter()
        for r in group:
            if not scoreable(r):
                continue
            a, h = [r["estimates"][name]["error_m"] for name in ("adaptive", "hold_12s")]
            hit_a,hit_h = (a is not None and a<=10), (h is not None and h<=10)
            key = "both_hit" if hit_a and hit_h else "adaptive_only" if hit_a else "hold_only" if hit_h else "neither"
            stats[key] += 1
            stats["only_adaptive_other_no_output"] += int(hit_a and h is None)
            stats["only_hold_other_no_output"] += int(hit_h and a is None)
        n = sum(stats[k] for k in ("both_hit", "adaptive_only", "hold_only", "neither"))
        per_task[task] = {"route":group[0]["route"], "scored":n, **stats,
                          "success10_delta_pp":100*(stats["adaptive_only"]-stats["hold_only"])/n if n else None}
        patterns.update(stats)
    return dict(tasks=per_task, frame_pair_counts=dict(patterns))


def summarize(rows):
    all_tasks = group_tasks(rows)
    methods = {m:score_method(rows,m) for m in METHODS}
    beacons = {name:{m:score_method([r for r in rows if beacon_bin(r["beacon_count"])==name],m)
                     for m in METHODS} for name in ("0","1-2","3-5","6-10","11+")}
    motion = {}
    for state in MOTION_STATES:
        part = [r for r in rows if r["motion"]==state]
        motion[state] = dict(ticks=len(part), speed_bins=dict(Counter(speed_bin(r["truth_speed_m_s"]) for r in part)),
                            no_full_fix=sum(r["estimates"]["cauchy"]["position"] is None for r in part),
                            beacons=dict(Counter(beacon_bin(r["beacon_count"]) for r in part)),
                            actions=dict(Counter(r["estimates"]["adaptive"]["reason"] for r in part)),
                            adaptive=score_method(part,"adaptive"))

    def age_quantiles(field):
        items = []
        for group in all_tasks.values():
            frames = [r for r in group if r["observations"]]
            for row in frames:
                items.extend((o[field],1/(len(frames)*len(row["observations"])))
                             for o in row["observations"])
        return {f"p{q}":weighted_quantile(items,q/100) for q in (50,90,100)}

    return dict(methods=methods, beacons=beacons, motion=motion,
                window=dict(scheduled_ticks=len(rows), tasks=len(all_tasks),
                            beacon_hist=audit.histogram(r["beacon_count"] for r in rows),
                            scoreable_beacon_hist=audit.histogram(r["beacon_count"] for r in rows if scoreable(r)),
                            truth_reason=dict(Counter(r["truth_reason"] for r in rows)),
                            below_height_observations=sum(o["below_height"] for r in rows for o in r["observations"]),
                            latest_rssi_age_s=age_quantiles("latest_age_s"),
                            median_rssi_age_s=age_quantiles("median_age_s")),
                paired=pair_adaptive_hold(rows),
                actions={m:dict(Counter(r["estimates"][m]["reason"] for r in rows)) for m in METHODS},
                partial_attempts=sum(r["partial_attempt"] for r in rows),
                partial_attempts_with_truth=sum(r["partial_attempt"] and scoreable(r) for r in rows))


def run(repo, output):
    if output.exists():
        raise FileExistsError(f"Use a new run directory: {output}")
    prior = json.loads(AUDIT_MANIFEST.read_text(encoding="utf-8"))
    captures, anchors, inputs = load_phase2(repo, prior)
    calibration = train_calibration(captures["calibration"], anchors, prior["calibration_only"])
    cv, adaptive = frozen_configs()
    capture = captures["development"]
    packets = tuple(Packet(int(t),str(mac),float(rss)) for t,mac,rss in
                    capture[["s","MAC_ADDRESS","RSSI"]].itertuples(index=False,name=None))
    episodes = task_episodes(capture)
    results, scores = {}, {}
    for width in audit.WIDTHS:
        prediction = list(replay(packets, episodes, anchors, calibration, width, cv, adaptive))
        results[width] = attach_scores(prediction, capture)
        scores[width] = summarize(results[width])
        previous = prior["proposed_split"]["development"]["windows_s"][str(width)]
        grid_info = scores[width]["window"]
        if (grid_info["scheduled_ticks"] != previous["grid_ticks"] or
            sum(r["truth_reason"] in ("exact","interpolated") for r in prediction) != previous["truth_scoreable"] or
            {str(k):v for k,v in grid_info["beacon_hist"].items()} != previous["beacon_count_hist_all"]):
            raise ValueError("Causal or truth window support disagrees with phase 1")
    provenance_files = [AUDIT_MANIFEST, CV_LOCK, ADAPTIVE_LOCK, ROOT/"ble_mobile/MOBILE_FREEZE.json",
                        HERE/"audit.py", HERE/"observations.py", Path(__file__).resolve()]
    provenance = dict(dataset_commit=audit.COMMIT, inputs=inputs,
                      reference_sha256_by_path={f.relative_to(ROOT).as_posix():hash_bytes(f.read_bytes())
                                                for f in provenance_files},
                      numpy=np.__version__, pandas=pd.__version__, scipy=scipy.__version__,
                      width_s={"primary":MAIN_WIDTH_S,"sensitivity":[5,15]}, step_s=audit.STEP,
                      cv=cv, adaptive=adaptive, hold_s=HOLD_SECONDS, cauchy=WINDOW_CONFIGS["cauchy"],
                      state_reset="phase-1 task starts; packet windows retain phase-1 file-wide membership",
                      other_partitions="no CSV content read for validation/test; 545 accounting uses existing phase-1 metadata")
    exclusions = count_phase1_truth_exclusions(prior)
    output.mkdir(parents=True, exist_ok=False)
    for name, obj in (("calibration.json",calibration), ("metrics.json",dict(windows_s=scores,
                       phase1_truth_exclusions_by_file=exclusions))):
        (output/name).write_text(json.dumps(obj,indent=2,allow_nan=False)+"\n",encoding="utf-8")
    trace = output/"predictions.jsonl.gz"
    with trace.open("wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as zipped:
        with TextIOWrapper(zipped, encoding="utf-8", newline="\n") as stream:
            for width,frames in results.items():
                for row in frames:
                    stream.write(json.dumps({"width_s":width, "date":inputs["development"]["date"], **row},
                                            allow_nan=False,separators=(",",":"))+"\n")
    provenance["output_sha256"] = {f.name:hash_bytes(f.read_bytes()) for f in output.iterdir()}
    (output/"manifest.json").write_text(json.dumps(provenance,indent=2,allow_nan=False)+"\n",encoding="utf-8")
    print(f"Development replay: {len(episodes)} tasks, {len(results[MAIN_WIDTH_S])} ticks per window width")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-repo", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.source_repo:
        run(args.source_repo,args.output)
        return
    with tempfile.TemporaryDirectory(prefix="robustloc-stage2-") as tmp:
        subprocess.run(["git","init","-q",tmp],check=True)
        audit.git(tmp,"remote","add","origin",audit.REMOTE+".git")
        audit.git(tmp,"config","remote.origin.promisor","true")
        audit.git(tmp,"config","remote.origin.partialclonefilter","blob:none")
        audit.git(tmp,"fetch","--quiet","--depth=1","--filter=blob:none","origin",audit.COMMIT)
        run(Path(tmp),args.output)


if __name__ == "__main__":
    main()
