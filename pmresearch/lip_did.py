"""Difference-in-Differences & pre-trend analyzer for Kalshi's Liquidity Incentive Program.

Companion analysis script for AsPredicted #329,247 (timestamped 2026-12-03):
"What does paid liquidity buy? End of a prediction-market liquidity incentive"

    # Run pre-trend & panel-health audit right now (pre-period only) or full DiD after Jan 15:
    python3 -m pmresearch.lip_did \
        /Users/user/kalshi-lip-data/server-copies/incentives-panel-2026-12-26.db \
        /Users/user/kalshi-lip-data/panel.json

Python 3.10+ standard library only.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
import math
import sqlite3
import sys

EVENT_UTC = "2027-01-01T00:00:00Z"
EVENT_TS = int(datetime.fromisoformat(EVENT_UTC.replace("Z", "+00:00")).timestamp())


def parse_side_levels(raw: str | None) -> list[tuple[float, float]]:
    if not raw:
        return []
    try:
        arr = json.loads(raw)
    except (TypeError, ValueError):
        return []
    out = []
    for item in arr or []:
        try:
            p, s = float(item[0]), float(item[1])
            if 0.0 < p < 1.0 and s > 0:
                out.append((p, s))
        except (TypeError, ValueError, IndexError):
            continue
    return out


def snapshot_metrics(yes_raw: str | None, no_raw: str | None) -> tuple[bool, float | None, float, float]:
    """Return (two_sided, spread_cents, top_depth, depth_2c) from Kalshi bid-only snapshot."""
    yes_bids = parse_side_levels(yes_raw)
    no_bids = parse_side_levels(no_raw)
    if not yes_bids or not no_bids:
        top = (max(yes_bids)[1] if yes_bids else 0.0) + (max(no_bids)[1] if no_bids else 0.0)
        return False, None, top, top
    yb_p, yb_s = max(yes_bids, key=lambda x: x[0])
    nb_p, nb_s = max(no_bids, key=lambda x: x[0])
    yes_ask = 1.0 - nb_p
    spread = yes_ask - yb_p
    if spread < -1e-6:
        return False, None, yb_s + nb_s, yb_s + nb_s
    spread_c = max(0.0, spread) * 100.0
    d2_yes = sum(s for p, s in yes_bids if p >= yb_p - 0.020001)
    d2_no = sum(s for p, s in no_bids if p >= nb_p - 0.020001)
    return True, spread_c, yb_s + nb_s, d2_yes + d2_no


def load_panel(panel_path: str) -> tuple[list[str], list[str], list[tuple[str, str]]]:
    with open(panel_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    treated = [x["series"] for x in data.get("treated") or []]
    controls = [x["series"] for x in data.get("controls") or []]
    pairs = [(x["matched_to"], x["series"]) for x in data.get("controls") or [] if x.get("matched_to")]
    return treated, controls, pairs


def ols_slope(xs: list[float], ys: list[float]) -> tuple[float | None, float | None]:
    """Return (slope, t_stat) for simple OLS y = a + b*x."""
    n = len(xs)
    if n < 3:
        return None, None
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 0:
        return None, None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    b = sxy / sxx
    a = my - b * mx
    sse = sum((y - (a + b * x)) ** 2 for x, y in zip(xs, ys))
    s2 = sse / (n - 2)
    se = math.sqrt(s2 / sxx) if s2 > 0 else 0.0
    t_stat = (b / se) if se > 0 else None
    return b, t_stat


def paired_t(diffs: list[float]) -> dict:
    n = len(diffs)
    if n < 2:
        return {"n": n, "mean": diffs[0] if n == 1 else None, "se": None, "t": None, "ci95": None}
    mean = sum(diffs) / n
    var = sum((d - mean) ** 2 for d in diffs) / (n - 1)
    se = math.sqrt(var / n)
    t_val = (mean / se) if se > 0 else None
    return {
        "n": n,
        "mean": round(mean, 4),
        "se": round(se, 4),
        "t": round(t_val, 3) if t_val is not None else None,
        "ci95": [round(mean - 1.96 * se, 4), round(mean + 1.96 * se, 4)],
    }


def analyze(db_path: str, panel_path: str, event_ts: int = EVENT_TS, sample_step: int = 1) -> dict:
    treated, controls, pairs = load_panel(panel_path)
    group_of = {s: "treated" for s in treated}
    group_of.update({s: "control" for s in controls})

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    ticker_series = dict(conn.execute("SELECT ticker, series_ticker FROM markets"))

    # Aggregate daily duration-weighted metrics per series
    # stats[(series, day_str)] = [w_all, w_two, w_spread_sum, w_top_sum, w_d2_sum, row_count]
    daily = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0, 0.0, 0])
    series_bounds: dict[str, list[float]] = {}

    cur = conn.execute("SELECT ticker, ts, ts_end, n_polls, yes, no FROM snapshots")
    idx = 0
    for ticker, ts, ts_end, n_polls, yes_raw, no_raw in cur:
        idx += 1
        if sample_step > 1 and (idx % sample_step != 0):
            continue
        series = ticker_series.get(ticker)
        if series not in group_of:
            continue
        w = float(n_polls or 1)
        day_str = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
        two, spread_c, top_d, d2 = snapshot_metrics(yes_raw, no_raw)
        rec = daily[(series, day_str)]
        rec[0] += w
        if two and spread_c is not None:
            rec[1] += w
            rec[2] += w * spread_c
        rec[3] += w * top_d
        rec[4] += w * d2
        rec[5] += 1
        b = series_bounds.get(series)
        if b is None:
            series_bounds[series] = [ts, ts]
        else:
            if ts < b[0]:
                b[0] = ts
            if ts > b[1]:
                b[1] = ts

    # Daily trade volume per series
    vol_daily: dict[tuple[str, str], float] = defaultdict(float)
    for ticker, ts, cnt in conn.execute("SELECT ticker, ts, count FROM trades"):
        series = ticker_series.get(ticker)
        if series in group_of and ts is not None:
            day_str = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
            vol_daily[(series, day_str)] += float(cnt or 0.0)
    conn.close()

    event_day = datetime.fromtimestamp(event_ts, timezone.utc).strftime("%Y-%m-%d")
    all_days = sorted({d for _, d in daily.keys()})
    pre_days = [d for d in all_days if d < event_day]
    post_days = [d for d in all_days if d >= event_day]

    # Build per-series summaries and health checks
    series_health = []
    # per_series[series][period] = {spread, depth_2c, two_sided, vol_per_day, days}
    per_series: dict[str, dict[str, dict]] = {}
    for s in treated + controls:
        grp = group_of[s]
        s_days = sorted(d for (ser, d) in daily if ser == s)
        b = series_bounds.get(s)
        series_health.append({
            "series": s,
            "group": grp,
            "days_present": len(s_days),
            "total_days_in_db": len(all_days),
            "first_utc": datetime.fromtimestamp(b[0], timezone.utc).strftime("%Y-%m-%d %H:%M") if b else None,
            "last_utc": datetime.fromtimestamp(b[1], timezone.utc).strftime("%Y-%m-%d %H:%M") if b else None,
            "rows": sum(daily[(s, d)][5] for d in s_days),
            "flag": "MISSING" if not s_days else ("SPARSE" if len(s_days) < max(1, int(0.8 * len(all_days))) else "OK"),
        })
        per_series[s] = {}
        for period_name, p_days in (("pre", pre_days), ("post", post_days)):
            w_all = sum(daily[(s, d)][0] for d in p_days if (s, d) in daily)
            w_two = sum(daily[(s, d)][1] for d in p_days if (s, d) in daily)
            w_spr = sum(daily[(s, d)][2] for d in p_days if (s, d) in daily)
            w_d2 = sum(daily[(s, d)][4] for d in p_days if (s, d) in daily)
            n_d = sum(1 for d in p_days if (s, d) in daily)
            vol = sum(vol_daily[(s, d)] for d in p_days)
            per_series[s][period_name] = {
                "days": n_d,
                "spread_c": round(w_spr / w_two, 4) if w_two > 0 else None,
                "depth_2c": round(w_d2 / w_all, 2) if w_all > 0 else None,
                "two_sided_share": round(w_two / w_all, 4) if w_all > 0 else None,
                "vol_per_day": round(vol / n_d, 2) if n_d > 0 else None,
            }

    # Pre-trend parallel trends diagnostic: daily treated-minus-control gap regressed on day index
    pre_trend_days = []
    for day_i, d in enumerate(pre_days):
        t_vals = [daily[(s, d)][2] / daily[(s, d)][1] for s in treated if (s, d) in daily and daily[(s, d)][1] > 0]
        c_vals = [daily[(s, d)][2] / daily[(s, d)][1] for s in controls if (s, d) in daily and daily[(s, d)][1] > 0]
        if t_vals and c_vals:
            pre_trend_days.append((float(day_i), sum(t_vals) / len(t_vals) - sum(c_vals) / len(c_vals)))
    slope_spread, t_spread = ols_slope([x for x, _ in pre_trend_days], [y for _, y in pre_trend_days])

    pre_depth_days = []
    for day_i, d in enumerate(pre_days):
        t_vals = [math.log1p(daily[(s, d)][4] / daily[(s, d)][0]) for s in treated if (s, d) in daily and daily[(s, d)][0] > 0]
        c_vals = [math.log1p(daily[(s, d)][4] / daily[(s, d)][0]) for s in controls if (s, d) in daily and daily[(s, d)][0] > 0]
        if t_vals and c_vals:
            pre_depth_days.append((float(day_i), sum(t_vals) / len(t_vals) - sum(c_vals) / len(c_vals)))
    slope_depth, t_depth = ols_slope([x for x, _ in pre_depth_days], [y for _, y in pre_depth_days])

    # Group baseline means
    def _group_mean(grp_series: list[str], period: str, metric: str):
        vals = [per_series[s][period][metric] for s in grp_series if per_series[s][period][metric] is not None]
        return round(sum(vals) / len(vals), 4) if vals else None

    baselines = {
        "treated_pre": {m: _group_mean(treated, "pre", m) for m in ("spread_c", "depth_2c", "two_sided_share", "vol_per_day")},
        "control_pre": {m: _group_mean(controls, "pre", m) for m in ("spread_c", "depth_2c", "two_sided_share", "vol_per_day")},
    }

    # Full paired Difference-in-Differences (active only once post_days is non-empty)
    did_results = None
    if post_days:
        did_results = {}
        for metric in ("spread_c", "depth_2c", "two_sided_share", "vol_per_day"):
            pair_dids = []
            for t_ser, c_ser in pairs:
                t_pre = per_series[t_ser]["pre"][metric]
                t_post = per_series[t_ser]["post"][metric]
                c_pre = per_series[c_ser]["pre"][metric]
                c_post = per_series[c_ser]["post"][metric]
                if None not in (t_pre, t_post, c_pre, c_post):
                    pair_dids.append((t_post - t_pre) - (c_post - c_pre))
            did_results[metric] = paired_t(pair_dids)

    return {
        "aspredicted_id": "329,247",
        "event_utc": datetime.fromtimestamp(event_ts, timezone.utc).isoformat(),
        "total_days": len(all_days),
        "pre_days": len(pre_days),
        "post_days": len(post_days),
        "date_range": [all_days[0], all_days[-1]] if all_days else [],
        "baselines": baselines,
        "pre_trend_parallel_test": {
            "spread_gap_slope_cents_per_day": round(slope_spread, 4) if slope_spread is not None else None,
            "spread_gap_t_stat": round(t_spread, 3) if t_spread is not None else None,
            "log_depth2c_gap_slope_per_day": round(slope_depth, 4) if slope_depth is not None else None,
            "log_depth2c_gap_t_stat": round(t_depth, 3) if t_depth is not None else None,
        },
        "did_matched_pairs": did_results,
        "series_health": series_health,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db", help="Path to incentives-panel.db")
    ap.add_argument("panel", help="Path to panel.json")
    ap.add_argument("--sample-step", type=int, default=1, help="Subsample every Nth snapshot for fast diagnostics")
    ap.add_argument("--json-out", default=None, help="Optional JSON output file")
    args = ap.parse_args(argv)
    res = analyze(args.db, args.panel, sample_step=args.sample_step)
    text = json.dumps(res, indent=2)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
