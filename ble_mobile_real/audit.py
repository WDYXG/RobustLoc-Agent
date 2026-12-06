"""Audit a pinned BLE release. No localization predictions are made.

From the RobustLoc-Agent root: python -m ble_mobile_real.audit
To reuse a local Git object cache: add --source-repo PATH.
"""
import argparse
from collections import Counter, defaultdict, deque
from hashlib import sha1, sha256
from html import unescape
from io import BytesIO
import json
from pathlib import Path
import re
import subprocess
import tempfile

import numpy as np
import pandas as pd

REMOTE = "https://github.com/GiovanniPettorru/multimodal-RSSI-localization-dataset"
COMMIT = "561d4a80b710c77be59cc779a7fe53233394093e"
DOI = "https://doi.org/10.1016/j.future.2026.108634"
DATES = {"calibration": "2024-07-03", "development": "2024-06-26",
         "validation": "2024-07-05", "test": "2024-06-28"}
FIELDS = ["TIMESTAMP", "MAC_ADDRESS", "RSSI", "POSITION_X", "POSITION_Y",
          "ORIENTATION", "VELOCITY_LINEAR", "VELOCITY_ANGULAR", "TRAJ"]
WIDTHS = (5, 10, 15)
STEP = 5
MAX_TRUTH_GAP = 20
TARGET_Z = .60
XY = ["POSITION_X", "POSITION_Y"]


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args])


def qs(values):
    a = np.asarray(values, dtype=float)
    return {f"p{i:02d}": round(float(np.percentile(a, i)), 6)
            for i in (0, 5, 25, 50, 75, 95, 99, 100)} if a.size else {}


def histogram(values):
    return {int(k): int(n) for k, n in sorted(Counter(values).items())}


def truth_rows(d):
    return d.drop_duplicates("s")


def anchor_map(readme):
    table = re.search(r"<caption>Relative coordinates.*?</table>", readme, re.S).group()
    anchors = {}
    for row in re.findall(r"<tr>(.*?)</tr>", table, re.S):
        cells = [unescape(x.strip()) for x in re.findall(r"<td>(.*?)</td>", row, re.S)]
        if cells and re.fullmatch(r":[0-9A-Fa-f]{2}", cells[2]):
            xy = [float(x) for x in cells[1].split(",")]
            anchors["50:50:50:aa:00" + cells[2].lower()] = [*xy, float(cells[4]) / 100]
    assert set(anchors) == {f"50:50:50:aa:00:{i:02x}" for i in range(1, 17)}
    return dict(sorted(anchors.items()))


def robust_rssi_tails(values):
    """Flag tails for inspection only. Never filter observations by this flag."""
    a = np.asarray(values, dtype=float)
    median = np.median(a)
    sigma = 1.4826 * np.median(np.abs(a - median))
    return dict(robust_sigma_db=float(sigma),
                beyond_three_robust_sigma=int(np.count_nonzero(np.abs(a-median)>3*sigma)))


def parse_capture(content, anchors, path):
    d = pd.read_csv(BytesIO(content), sep=";")
    assert d.columns.tolist() == FIELDS and not d.isna().any().any(), path
    assert np.isfinite(d[FIELDS[2:8]].to_numpy(float)).all(), path
    assert (d.RSSI.between(-127, 0) & (d.RSSI % 1 == 0)).all()
    d.MAC_ADDRESS = d.MAC_ADDRESS.str.lower()
    assert set(d.MAC_ADDRESS) == set(anchors), path
    assert set(d.TRAJ) == {"Traj_A", "Traj_B", "Traj_C"}, path
    clock = pd.to_datetime(d.TIMESTAMP, format="%Y-%m-%d %H:%M:%S", errors="raise")
    assert clock.is_monotonic_increasing and clock.dt.date.nunique() == 1
    d["s"] = (clock - clock.iloc[0].normalize()).dt.total_seconds().astype(int)
    assert not d.duplicated(["s", "MAC_ADDRESS"]).any()
    assert d.groupby("s")[FIELDS[3:]].nunique().max().max() == 1
    d["task"] = d.TRAJ.ne(d.TRAJ.shift()).cumsum()
    return d


def source_data(repo):
    assert git(repo, "rev-parse", COMMIT).decode().strip() == COMMIT
    tree = git(repo, "ls-tree", "-r", "--name-only", COMMIT).decode().splitlines()
    readme = git(repo, "show", f"{COMMIT}:README.md")
    anchors = anchor_map(readme.decode("utf-8"))
    paths = [p for p in tree if re.search(r"_BLE(?:_\d+)?\.csv$", p)]
    assert len(paths) == 5
    records = {}
    for path in paths:
        content = git(repo, "show", f"{COMMIT}:{path}")
        blob = git(repo, "rev-parse", f"{COMMIT}:{path}").decode().strip()
        git_content = b"blob " + str(len(content)).encode() + b"\0" + content
        assert sha1(git_content).hexdigest() == blob
        d = parse_capture(content, anchors, path)
        records[path] = (d, {"sha256": sha256(content).hexdigest(), "git_blob": blob,
                             "bytes": len(content), "date": d.TIMESTAMP.iat[0][:10]})
    return records, anchors, {"readme_sha256": sha256(readme).hexdigest(),
                              "license_files": [p for p in tree if re.search(
                                  r"(^|/)(LICENSE|COPYING|LICENCE)([.]|$)", p, re.I)]}


def tasks(d):
    output = []
    for task, g in d.groupby("task", sort=False):
        u = truth_rows(g)
        t = u.s.to_numpy()
        dt = np.diff(t)
        xy = u[XY].to_numpy()
        shift = np.linalg.norm(np.diff(xy, axis=0), axis=1)
        yaw = np.abs((np.diff(u.ORIENTATION.to_numpy()) + 180) % 360 - 180)
        supported = dt <= MAX_TRUTH_GAP
        low = np.abs(u.VELOCITY_LINEAR.to_numpy()) <= .02
        stop = low[1:] & low[:-1] & supported
        turning = (yaw >= 15) & (yaw / dt >= 5) & supported
        span = float(np.hypot(*np.ptp(xy, axis=0)))
        duration = int(t[-1] - t[0])
        output.append(dict(task=int(task), label=g.TRAJ.iat[0][-1], packets=len(g),
                           first=g.TIMESTAMP.iat[0], last=g.TIMESTAMP.iat[-1],
                           duration_s=duration, xy_span_m=round(span, 6),
                           net_displacement_m=round(float(np.linalg.norm(xy[-1]-xy[0])), 6),
                           path_length_supported_m=round(float(shift[supported].sum()), 6),
                           unsupported_internal_gap_s=int(dt[~supported].sum()),
                           max_gap_s=int(dt.max(initial=0)),
                           max_step_m=round(float(shift.max(initial=0)), 6),
                           abs_linear_m_s=qs(np.abs(u.VELOCITY_LINEAR)),
                           low_speed_time_s=int(dt[stop].sum()),
                           turning_proxy_events=int(turning.sum()),
                           usable=duration>=60 and span>=3 and len(u)>=3))
    return output


def output_grid(packet_seconds):
    return np.arange(((packet_seconds[0] + STEP - 1) // STEP) * STEP,
                     packet_seconds[-1] + 1, STEP)


def window_indices(packet_seconds, grid, width):
    return (np.searchsorted(packet_seconds, grid - width, side="right"),
            np.searchsorted(packet_seconds, grid, side="right"))


def reference_at_grid(d, grid):
    """Construct score-only references using the phase-1 interpolation rule."""
    u = truth_rows(d)
    tt = u.s.to_numpy()
    task = u.task.to_numpy()
    xy = u[XY].to_numpy()
    truth = np.full((len(grid), 2), np.nan)
    idx = np.searchsorted(tt, grid)
    exact = (idx < len(tt)) & (tt[np.minimum(idx, len(tt)-1)] == grid)
    truth[exact] = xy[idx[exact]]
    ii = np.flatnonzero(~exact & (idx > 0) & (idx < len(tt)))
    b = idx[ii]
    a = b-1
    long_gap = tt[b] - tt[a] > MAX_TRUTH_GAP
    different_task = task[a] != task[b]
    good = ~(long_gap | different_task)
    reasons = np.full(len(grid), "outside_truth_support", dtype=object)
    reasons[exact] = "exact"
    reasons[ii] = np.where(long_gap, "gap_over_20s",
                           np.where(different_task, "between_tasks", "interpolated"))
    u_idx, a, b = ii[good], a[good], b[good]
    w = (grid[u_idx]-tt[a])/(tt[b]-tt[a])
    truth[u_idx] = (1-w[:, None])*xy[a] + w[:, None]*xy[b]
    return truth, exact, reasons


def windows(d, width, anchors):
    """All grid ticks retained. Truth is constructed solely for audit/evaluation."""
    p = d.s.to_numpy()
    grid = output_grid(p)
    left, right = window_indices(p, grid, width)
    mac = d.MAC_ADDRESS.to_numpy()
    visible = [set(mac[i:j]) for i, j in zip(left, right)]
    counts = np.array([len(v) for v in visible])
    truth, exact, _ = reference_at_grid(d, grid)
    scoreable = np.isfinite(truth[:, 0])
    support = counts >= 3
    recent = np.maximum.accumulate(np.where(support, grid, -100_000))
    age = grid - recent
    # Rank proxy only, based exclusively on the available fixed anchor coordinates.
    min_ratio = np.zeros(len(grid))
    for i in np.flatnonzero(support):
        xy_anchors = np.array([anchors[k][:2] for k in sorted(visible[i])])
        singular = np.linalg.svd(xy_anchors-xy_anchors.mean(axis=0), compute_uv=False)
        min_ratio[i] = singular[-1] / singular[0]
    return dict(grid=grid, counts=counts, packets=right-left, visible=visible, truth=truth,
                scoreable=scoreable, exact=exact, support=support, age=age, ratio=min_ratio)


def summarize_windows(batch, anchors):
    fields = ("counts", "packets", "scoreable", "exact", "support", "age", "ratio")
    w = {k: np.concatenate([v[k] for v in batch]) for k in fields}
    c, ok, full, age = (w[k] for k in ("counts", "scoreable", "support", "age"))
    need = ~full & ok
    return dict(grid_ticks=len(c), truth_scoreable=int(ok.sum()), exact_truth=int(w["exact"].sum()),
                beacon_count_hist_all=histogram(c), beacon_count_hist_scoreable=histogram(c[ok]),
                packet_count_quantiles=qs(w["packets"]), beacon_count_quantiles=qs(c),
                missing_beacon_slots=int(16*len(c)-c.sum()),
                window_presence={mac: sum(mac in v for b in batch for v in b["visible"])
                                 for mac in anchors},
                layout_singular_value_ratio_at_3plus=qs(w["ratio"][full]),
                nearly_collinear_ratio_below_point1=int((full & (w["ratio"]<.1)).sum()),
                below_3_scoreable=int(need.sum()),
                hold_12_age_eligible_proxy=int((need & (age<=12)).sum()),
                extra_hold_18_age_eligible_proxy=int((need & (age>12) & (age<=18)).sum()),
                partial_1_to_2_age_eligible_proxy=int((need & (c>0) & (age<=18)).sum()),
                support_streak_ge3_max_ticks=max((longest(b["support"]) for b in batch), default=0))


def longest(flags):
    best = streak = 0
    for f in flags:
        streak = streak + 1 if f else 0
        best = max(best, streak)
    return best


def fit(d, anchors):
    p = np.array([anchors[m] for m in d.MAC_ADDRESS])
    dist = np.linalg.norm(np.c_[d[XY].to_numpy(), np.full(len(d), TARGET_Z)]-p, axis=1)
    logd = np.log10(dist)
    one_hot = np.column_stack([d.MAC_ADDRESS == m for m in anchors])
    design = np.c_[one_hot, logd]
    rssi = d.RSSI.to_numpy()
    coef, _, rank, singular = np.linalg.lstsq(design, rssi, rcond=None)
    residual = rssi - design @ coef

    def within(mask):
        g = pd.DataFrame({"mac": d.MAC_ADDRESS.to_numpy()[mask], "r": rssi[mask],
                          "logd": logd[mask]})
        z = (g[["r", "logd"]]-g.groupby("mac")[["r", "logd"]].transform("mean")).to_numpy()
        return float(z[:, 0] @ z[:, 1] / (z[:, 1] @ z[:, 1]))

    def errors(e):
        return {"rmse_db": float(np.sqrt(np.mean(e**2))), "quantiles_db": qs(e),
                "robust_sigma_db": float(1.4826*np.median(np.abs(e-np.median(e))))}

    return dict(packets=len(d), rank=int(rank), columns=design.shape[1],
                condition_number=float(singular[0]/singular[-1]), slope_db_per_decade=float(coef[-1]),
                path_loss_exponent=float(-coef[-1]/10), residual=errors(residual),
                pooled_within_beacon_log10_distance_ss=float(np.sum(
                    (pd.Series(logd)-pd.Series(logd).groupby(d.MAC_ADDRESS.reset_index(drop=True))
                     .transform("mean"))**2)),
                slope_omit_one_route={label: within(d.TRAJ.to_numpy()!=label)
                                       for label in sorted(d.TRAJ.unique())},
                slope_first_second_half=[within(d.s.to_numpy()<d.s.median()),
                                         within(d.s.to_numpy()>=d.s.median())],
                per_beacon={mac: dict(packets=int(ix.sum()),
                    tasks=int(d.loc[ix,"task"].nunique()), distance_m=qs(dist[ix]),
                    intercept_dbm=float(coef[j]), residual=errors(residual[ix]),
                    implied_range_below_height_count=int((np.power(
                        10., (rssi[ix]-coef[j])/coef[-1]) < abs(anchors[mac][2]-TARGET_Z)).sum()))
                    for j, mac in enumerate(anchors) for ix in [one_hot[:,j].astype(bool)]})


def dev_oracle(batch, anchors):
    """Truth-only threshold diagnostic and floor-plan centre check on development."""
    from ble_mobile.adaptive.tracker import Fix, MAX_GAP, infer_motion
    center = np.mean(list(anchors.values()), axis=0)[:2]
    error = []
    states = Counter()
    for w in batch:
        ok = w["scoreable"]
        error.extend(np.linalg.norm(w["truth"][ok]-center, axis=1).tolist())
        history = deque(maxlen=3)
        for t, xy, full, scoreable in zip(w["grid"], w["truth"], w["support"], ok):
            if not (full and scoreable):
                continue
            if history and t-history[-1].t>MAX_GAP:
                history.clear()
            history.append(Fix(t, xy, 0.0))
            states[infer_motion(history)[0]] += 1
    return dict(fixed_anchor_centroid_xy_m=np.round(center, 7).tolist(), scored_ticks=len(error),
                center_error_m=qs(error), center_success={i: int(np.sum(np.asarray(error)<=i))
                                                          for i in (5, 10, 30)},
                truth_as_full_fix_motion_counts=dict(states))


def audit(repo):
    records, anchors, tree = source_data(repo)
    by_date = defaultdict(list)
    series = {w: defaultdict(list) for w in WIDTHS}
    intervals = {m: [] for m in anchors}
    by_mac = {m: [] for m in anchors}
    files = {}
    for path,(d,info) in records.items():
        u = truth_rows(d)
        gaps = np.diff(u.s.to_numpy())
        by_date[info["date"]].append(d)
        per_mac = {}
        for m,g in d.groupby("MAC_ADDRESS"):
            diffs = np.diff(g.s.to_numpy())
            intervals[m].extend(diffs.tolist())
            by_mac[m].extend(g.RSSI.tolist())
            per_mac[m] = len(g)
        windows_for_file = {}
        for w in WIDTHS:
            built = windows(d, w, anchors)
            series[w][info["date"]].append(built)
            windows_for_file[w] = summarize_windows([built], anchors)
        files[path] = info | dict(packets=len(d), first=d.TIMESTAMP.iat[0], last=d.TIMESTAMP.iat[-1],
            timestamp_seconds=len(u), time_span_s=int(u.s.iat[-1]-u.s.iat[0]),
            packets_by_label={str(k):int(v) for k,v in d.TRAJ.value_counts().sort_index().items()},
            packets_by_mac=per_mac, raw_columns_missing=0, duplicate_timestamp_mac=0,
            rssi_dbm=qs(d.RSSI), observed_beacons_per_packet_second=histogram(d.groupby("s").size()),
            long_gaps=[dict(before=u.TIMESTAMP.iloc[i], after=u.TIMESTAMP.iloc[i+1],
                            seconds=int(gaps[i]), same_task=bool(u.task.iloc[i]==u.task.iloc[i+1]))
                       for i in np.flatnonzero(gaps>MAX_TRUTH_GAP)],
            abs_linear_m_s=qs(np.abs(u.VELOCITY_LINEAR)), abs_raw_angular=qs(np.abs(u.VELOCITY_ANGULAR)),
            tasks=tasks(d), windows_s=windows_for_file)
    all_df = pd.concat([d for d,_ in records.values()], ignore_index=True)
    counts = Counter(t["label"] for f in files.values() for t in f["tasks"] if t["usable"])
    timestamp_hist = Counter()
    for f in files.values():
        timestamp_hist.update(f["observed_beacons_per_packet_second"])
    by_split = {}
    for split,date in DATES.items():
        subset = [f for f in files.values() if f["date"]==date]
        by_split[split] = dict(date=date, files=len(subset), packets=sum(f["packets"] for f in subset),
            tasks=dict(Counter(t["label"] for f in subset for t in f["tasks"] if t["usable"])),
            windows_s={w:summarize_windows(series[w][date],anchors) for w in WIDTHS})
    return dict(source=dict(repository=REMOTE, commit=COMMIT, paper_doi=DOI,
                           dataset_license="Paper §5.1 says Creative Commons; pinned tree and README give no variant/version.",
                           redistribute_raw=False, **tree),
                columns=FIELDS, delimiter=";", clock_grid=dict(step_s=STEP, windows_s=WIDTHS,
                    interval="(t - width, t]", stop="file last timestamp, inclusive",
                    time_basis="recorded civil second, no timezone conversion",
                    max_truth_bracket_s=MAX_TRUTH_GAP, no_cross_label_truth_interpolation=True),
                target_height_m=TARGET_Z, packets=len(all_df), anchors_covered=16,
                seconds_with_packets=sum(timestamp_hist.values()),
                observed_beacons_per_packet_second=dict(sorted(timestamp_hist.items())),
                usable_tasks=dict(sorted(counts.items())),
                rss_dbm=qs(all_df.RSSI),
                rssi_outside_physical_sanity_range=int((~all_df.RSSI.between(-127,0)).sum()),
                per_beacon={m:dict(xyz_m=anchors[m], packets=len(by_mac[m]),
                    received_gap_seconds_within_files=qs(intervals[m]),
                    gaps_over_10s=int(np.sum(np.asarray(intervals[m])>10)),
                    rssi_dbm=qs(by_mac[m]), rssi_tail=robust_rssi_tails(by_mac[m])) for m in anchors},
                files=files, proposed_split=by_split,
                all_windows_s={w:summarize_windows(
                    [s for b in series[w].values() for s in b],anchors) for w in WIDTHS},
                calibration_only=fit(by_date[DATES["calibration"]][0],anchors),
                development_only=dev_oracle(series[10][DATES["development"]], anchors))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-repo", type=Path)
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("data_manifest.json"))
    args = parser.parse_args()
    if args.source_repo:
        manifest = audit(args.source_repo)
    else:
        with tempfile.TemporaryDirectory(prefix="robustloc-ble-") as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True)
            git(tmp, "remote", "add", "origin", REMOTE+".git")
            git(tmp, "config", "remote.origin.promisor", "true")
            git(tmp, "config", "remote.origin.partialclonefilter", "blob:none")
            git(tmp, "fetch", "--quiet", "--depth=1", "--filter=blob:none", "origin", COMMIT)
            manifest = audit(tmp)
    args.output.write_text(json.dumps(manifest, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
                           encoding="utf-8")


if __name__ == "__main__":
    main()
