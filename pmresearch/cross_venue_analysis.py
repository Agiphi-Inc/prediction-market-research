"""Pre-registered analyzer for Agiphi Research WP02 (AsPredicted #334,051).

Implements every pre-registered estimator committed prior to the 2027-01-01T00:00:00Z
data-collection start boundary, using Python 3.10+ standard library only:
  - Exact 4 mechanical exclusion rules + Data Audit counts
  - H1: Brier score, Murphy decomposition (reliability/resolution/uncertainty),
        cross-venue mid-price basis |m_K - m_P|, and executable arbitrage wedge E_t
  - H2: Bivariate VECM Hasbrouck Information Share (upper/lower/midpoint) and
        Gonzalo-Granger Component Share on synchronized 5-second mid-quote changes
  - H3: Deterministic optimistic-touch vs. pessimistic-trade-through L2 replay
        across p0 in {0.20, 0.35, 0.50, 0.65, 0.80} + +15s / +60s / settlement markout
  - H4: Realized quadratic taker fee drag under 2026 venue schedules (0.07 vs 0.05)

    python3 -m pmresearch.cross_venue_analysis data/wp02_cross_venue_l2.db
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
import math
import sqlite3
import sys

ENTRY_GRID = (0.20, 0.35, 0.50, 0.65, 0.80)


def kalshi_taker_fee(p: float, contracts: float = 1.0) -> float:
    """Kalshi 2026 quadratic taker fee: ceil_cent(0.07 * C * p * (1 - p))."""
    if p <= 0.0 or p >= 1.0:
        return 0.0
    return math.ceil(0.07 * contracts * p * (1.0 - p) * 100.0 - 1e-12) / 100.0


def polymarket_15m_taker_fee(p: float, contracts: float = 1.0) -> float:
    """Polymarket 2026 15m crypto quadratic taker fee: 0.05 * C * p * (1 - p)."""
    if p <= 0.0 or p >= 1.0:
        return 0.0
    return round(0.05 * contracts * p * (1.0 - p), 6)


def fee_for(venue: str, p: float) -> float:
    return kalshi_taker_fee(p) if venue == "kalshi" else polymarket_15m_taker_fee(p)


def murphy_brier(preds: list[tuple[float, int]], bins: int = 10) -> dict:
    """Brier score and exact Murphy decomposition (Reliability - Resolution + Uncertainty)."""
    n = len(preds)
    if n == 0:
        return {"n": 0, "brier": None, "reliability": None, "resolution": None, "uncertainty": None, "deciles": []}
    y_bar = sum(y for _, y in preds) / n
    brier = sum((p - y) ** 2 for p, y in preds) / n
    uncertainty = y_bar * (1.0 - y_bar)
    buckets = defaultdict(list)
    for p, y in preds:
        k = min(bins - 1, max(0, int(p * bins)))
        buckets[k].append((p, y))
    rel = 0.0
    res = 0.0
    deciles = []
    for k in range(bins):
        pts = buckets.get(k) or []
        if not pts:
            continue
        nk = len(pts)
        p_mean = sum(p for p, _ in pts) / nk
        y_mean = sum(y for _, y in pts) / nk
        rel += (nk / n) * ((p_mean - y_mean) ** 2)
        res += (nk / n) * ((y_mean - y_bar) ** 2)
        deciles.append({
            "bin": k,
            "n": nk,
            "mean_implied": round(p_mean, 4),
            "mean_realized": round(y_mean, 4),
            "gap": round(p_mean - y_mean, 4),
        })
    return {
        "n": n,
        "brier": round(brier, 6),
        "reliability": round(rel, 6),
        "resolution": round(res, 6),
        "uncertainty": round(uncertainty, 6),
        "deciles": deciles,
    }


def vecm_price_discovery(series_pairs: list[list[tuple[float, float]]]) -> dict:
    """Estimate bivariate VECM on synchronized (m_K, m_P) paths within matched windows.

    Model:
        d_mK_t = cK + aK * z_{t-1} + eK_t
        d_mP_t = cP + aP * z_{t-1} + eP_t
    where z_{t-1} = mK_{t-1} - mP_{t-1} is the cointegrating spread (beta = [1, -1]').
    Returns Gonzalo-Granger Component Share and Hasbrouck Information Share (upper/lower/mid).
    """
    zs, dks, dps = [], [], []
    for path in series_pairs:
        for i in range(1, len(path)):
            mk0, mp0 = path[i - 1]
            mk1, mp1 = path[i]
            zs.append(mk0 - mp0)
            dks.append(mk1 - mk0)
            dps.append(mp1 - mp0)
    n = len(zs)
    if n < 20:
        return {"n_obs": n, "alpha_kalshi": None, "alpha_polymarket": None,
                "gg_share_kalshi": None, "hasbrouck_is_kalshi": None}

    mz = sum(zs) / n
    mdk = sum(dks) / n
    mdp = sum(dps) / n
    szz = sum((z - mz) ** 2 for z in zs)
    if szz <= 1e-12:
        return {"n_obs": n, "alpha_kalshi": None, "alpha_polymarket": None,
                "gg_share_kalshi": None, "hasbrouck_is_kalshi": None}

    a_k = sum((z - mz) * (dk - mdk) for z, dk in zip(zs, dks)) / szz
    a_p = sum((z - mz) * (dp - mdp) for z, dp in zip(zs, dps)) / szz
    c_k = mdk - a_k * mz
    c_p = mdp - a_p * mz

    ek = [dk - (c_k + a_k * z) for z, dk in zip(zs, dks)]
    ep = [dp - (c_p + a_p * z) for z, dp in zip(zs, dps)]
    s11 = sum(u * u for u in ek) / (n - 2)
    s22 = sum(v * v for v in ep) / (n - 2)
    s12 = sum(u * v for u, v in zip(ek, ep)) / (n - 2)

    # Gonzalo-Granger permanent-transitory weights: alpha_perp = [-a_p, a_k]
    denom = a_p - a_k
    if abs(denom) <= 1e-12:
        return {"n_obs": n, "alpha_kalshi": round(a_k, 5), "alpha_polymarket": round(a_p, 5),
                "gg_share_kalshi": None, "hasbrouck_is_kalshi": None}
    psi1 = a_p / denom      # Kalshi permanent-price weight (should be in [0,1] when a_k < 0 < a_p)
    psi2 = -a_k / denom     # Polymarket permanent-price weight

    # Hasbrouck IS bounds via both Cholesky orderings of Omega = [[s11, s12], [s12, s22]]
    tot_var = (psi1 ** 2) * s11 + 2.0 * psi1 * psi2 * s12 + (psi2 ** 2) * s22
    if tot_var <= 1e-18 or s11 <= 0 or s22 <= 0:
        return {"n_obs": n, "alpha_kalshi": round(a_k, 5), "alpha_polymarket": round(a_p, 5),
                "gg_share_kalshi": round(psi1, 4), "hasbrouck_is_kalshi": None}

    # Ordering 1: Kalshi first -> F = [[sqrt(s11), 0], [s12/sqrt(s11), sqrt(det/s11)]]
    f11 = math.sqrt(s11)
    f21 = s12 / f11
    is_k_ord1 = ((psi1 * f11 + psi2 * f21) ** 2) / tot_var

    # Ordering 2: Polymarket first -> Kalshi residual orthogonal to Polymarket
    det = max(0.0, s11 * s22 - s12 * s12)
    g22 = math.sqrt(det / s22)
    is_k_ord2 = ((psi1 * g22) ** 2) / tot_var

    lo, hi = min(is_k_ord1, is_k_ord2), max(is_k_ord1, is_k_ord2)
    return {
        "n_obs": n,
        "alpha_kalshi": round(a_k, 5),
        "alpha_polymarket": round(a_p, 5),
        "gg_share_kalshi": round(psi1, 4),
        "gg_share_polymarket": round(psi2, 4),
        "hasbrouck_is_kalshi": {"lower": round(lo, 4), "upper": round(hi, 4), "mid": round((lo + hi) / 2.0, 4)},
        "hasbrouck_is_polymarket": {"lower": round(1.0 - hi, 4), "upper": round(1.0 - lo, 4), "mid": round(1.0 - (lo + hi) / 2.0, 4)},
    }


def replay_pessimistic_vs_optimistic(
    snaps: list[tuple[float, float, float, float]],
    outcome_yes: int,
    grid: tuple[float, ...] = ENTRY_GRID,
) -> list[dict]:
    """Replay one contract's ordered (tick_ts, yes_bid, yes_ask, mid) path.

    For each grid level p0 (resting YES buy limit order placed at t0 where yes_ask > p0):
      - Optimistic touch fills at first subsequent tick with yes_ask <= p0
      - Pessimistic trade-through fills at first subsequent tick with yes_ask < p0
    Returns per-level fill records with settlement P&L (cents) and +15s/+60s markout.
    """
    if len(snaps) < 2:
        return []
    out = []
    t0, _, ask0, _ = snaps[0]
    for p0 in grid:
        if ask0 <= p0:
            continue   # order would cross spread immediately; skip passive maker test
        rec = {"p0": p0, "opt_filled": False, "pess_filled": False,
               "opt_pnl_c": 0.0, "pess_pnl_c": 0.0,
               "opt_markout_15s_c": None, "opt_markout_60s_c": None,
               "pess_markout_15s_c": None, "pess_markout_60s_c": None}

        def _markout(fill_idx: int, dt: float) -> float | None:
            t_fill = snaps[fill_idx][0]
            for j in range(fill_idx + 1, len(snaps)):
                if snaps[j][0] >= t_fill + dt:
                    return round((snaps[j][3] - p0) * 100.0, 4)
            return None

        for i in range(1, len(snaps)):
            _, _, ask_i, _ = snaps[i]
            if not rec["opt_filled"] and ask_i <= p0 + 1e-9:
                rec["opt_filled"] = True
                rec["opt_pnl_c"] = round((outcome_yes - p0) * 100.0, 4)
                rec["opt_markout_15s_c"] = _markout(i, 15.0)
                rec["opt_markout_60s_c"] = _markout(i, 60.0)
            if not rec["pess_filled"] and ask_i < p0 - 1e-9:
                rec["pess_filled"] = True
                rec["pess_pnl_c"] = round((outcome_yes - p0) * 100.0, 4)
                rec["pess_markout_15s_c"] = _markout(i, 15.0)
                rec["pess_markout_60s_c"] = _markout(i, 60.0)
                break
        out.append(rec)
    return out


def analyze(db_path: str, pair_key: str = "BTC15M") -> dict:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    contracts = {
        (v, t): {"close_ts": c_ts, "result": res}
        for v, t, c_ts, res in conn.execute(
            "SELECT venue, ticker, close_ts, result FROM contracts WHERE pair_key = ?", (pair_key,)
        )
    }

    exclusions = {"api_or_inactive": 0, "clock_skew_gt_2s": 0, "one_sided_book": 0, "expiry_mismatch_gt_5s": 0}
    by_tick: dict[float, dict[str, tuple]] = defaultdict(dict)
    venue_paths: dict[tuple[str, str], list[tuple[float, float, float, float]]] = defaultdict(list)

    q = (
        "SELECT tick_ts, venue, ticker, close_ts, clock_skew_s, trading_active, http_status, "
        "yes_bid, yes_ask, mid, spread, depth_2c_bid, depth_2c_ask "
        "FROM l2_snapshots WHERE pair_key = ? ORDER BY tick_ts ASC"
    )
    total_rows = 0
    for row in conn.execute(q, (pair_key,)):
        total_rows += 1
        tick_ts, venue, ticker, close_ts, skew, active, status, yb, ya, mid, spr, d2b, d2a = row
        if status != 200 or active == 0 or not ticker:
            exclusions["api_or_inactive"] += 1
            continue
        if skew is not None and skew > 2.0:
            exclusions["clock_skew_gt_2s"] += 1
            continue
        if yb is None or ya is None or mid is None or not (0.0 < yb <= ya < 1.0):
            exclusions["one_sided_book"] += 1
            continue
        by_tick[tick_ts][venue] = (ticker, close_ts, yb, ya, mid, spr, d2b or 0.0, d2a or 0.0)
        venue_paths[(venue, ticker)].append((tick_ts, yb, ya, mid))
    conn.close()

    # Matched cross-venue pairs (close_ts within <= 5s)
    matched_paths: dict[tuple[str, str], list[tuple[float, float]]] = defaultdict(list)
    abs_basis, arb_edges, k_spreads, p_spreads, k_depth2, p_depth2 = [], [], [], [], [], []
    for tick_ts in sorted(by_tick):
        pair = by_tick[tick_ts]
        if "kalshi" not in pair or "polymarket" not in pair:
            continue
        kt, kc, kyb, kya, km, ks, kd2b, kd2a = pair["kalshi"]
        pt, pc, pyb, pya, pm, ps, pd2b, pd2a = pair["polymarket"]
        if kc is None or pc is None or abs(kc - pc) > 5:
            exclusions["expiry_mismatch_gt_5s"] += 1
            continue
        matched_paths[(kt, pt)].append((km, pm))
        abs_basis.append(abs(km - pm) * 100.0)
        k_spreads.append(ks * 100.0)
        p_spreads.append(ps * 100.0)
        k_depth2.append(kd2b + kd2a)
        p_depth2.append(pd2b + pd2a)
        # Executable cross-venue arb edge net of 2026 taker fees
        no_ask_p = 1.0 - pyb
        no_ask_k = 1.0 - kyb
        e1 = 1.0 - kya - no_ask_p - kalshi_taker_fee(kya) - polymarket_15m_taker_fee(no_ask_p)
        e2 = 1.0 - pya - no_ask_k - polymarket_15m_taker_fee(pya) - kalshi_taker_fee(no_ask_k)
        arb_edges.append(max(0.0, e1, e2) * 100.0)

    # H1 Calibration + H4 Taker EV + H3 Replay per venue (settled contracts only)
    calibration = {}
    taker_ev = {}
    replay_summary = {}
    for venue in ("kalshi", "polymarket"):
        preds = []
        taker_pnls = []
        opt_pnls, pess_pnls, diffs = [], [], []
        m15_pess, m60_pess = [], []
        for (v, ticker), path in venue_paths.items():
            if v != venue:
                continue
            info = contracts.get((v, ticker))
            if not info or info["result"] not in ("yes", "no"):
                continue
            y = 1 if info["result"] == "yes" else 0
            # Sample mid at contract midpoint (~minute 7) for clean independent calibration observation
            mid_snap = path[len(path) // 2]
            preds.append((mid_snap[3], y))
            ask = mid_snap[2]
            taker_pnls.append((y - ask - fee_for(venue, ask)) * 100.0)
            for r in replay_pessimistic_vs_optimistic(path, y):
                if r["opt_filled"] or r["pess_filled"]:
                    opt_pnls.append(r["opt_pnl_c"])
                    pess_pnls.append(r["pess_pnl_c"])
                    diffs.append(r["opt_pnl_c"] - r["pess_pnl_c"])
                    if r["pess_markout_15s_c"] is not None:
                        m15_pess.append(r["pess_markout_15s_c"])
                    if r["pess_markout_60s_c"] is not None:
                        m60_pess.append(r["pess_markout_60s_c"])
        calibration[venue] = murphy_brier(preds)
        taker_ev[venue] = {
            "n_contracts": len(taker_pnls),
            "mean_net_pnl_c": round(sum(taker_pnls) / len(taker_pnls), 4) if taker_pnls else None,
        }
        replay_summary[venue] = {
            "n_events": len(diffs),
            "mean_opt_pnl_c": round(sum(opt_pnls) / len(opt_pnls), 4) if opt_pnls else None,
            "mean_pess_pnl_c": round(sum(pess_pnls) / len(pess_pnls), 4) if pess_pnls else None,
            "mean_opt_minus_pess_c": round(sum(diffs) / len(diffs), 4) if diffs else None,
            "mean_pess_markout_15s_c": round(sum(m15_pess) / len(m15_pess), 4) if m15_pess else None,
            "mean_pess_markout_60s_c": round(sum(m60_pess) / len(m60_pess), 4) if m60_pess else None,
        }

    def _avg(xs):
        return round(sum(xs) / len(xs), 4) if xs else None

    return {
        "aspredicted_id": "334,051",
        "pair_key": pair_key,
        "total_snapshot_rows": total_rows,
        "exclusions": exclusions,
        "matched_pair_snapshots": len(abs_basis),
        "h1_basis_and_liquidity": {
            "mean_abs_basis_c": _avg(abs_basis),
            "mean_net_arb_edge_c": _avg(arb_edges),
            "pct_positive_arb_edge": round(100.0 * sum(1 for e in arb_edges if e > 0) / len(arb_edges), 3) if arb_edges else None,
            "kalshi_mean_spread_c": _avg(k_spreads),
            "polymarket_mean_spread_c": _avg(p_spreads),
            "kalshi_mean_depth2c": _avg(k_depth2),
            "polymarket_mean_depth2c": _avg(p_depth2),
        },
        "h1_calibration": calibration,
        "h2_price_discovery": vecm_price_discovery(list(matched_paths.values())),
        "h3_pessimistic_vs_optimistic": replay_summary,
        "h4_taker_ev": taker_ev,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db", help="Path to wp02_cross_venue_l2.db")
    ap.add_argument("--pair", default="BTC15M", help="Pair key to analyze (default: BTC15M)")
    ap.add_argument("--json-out", default=None, help="Optional JSON output path")
    args = ap.parse_args(argv)
    res = analyze(args.db, pair_key=args.pair)
    text = json.dumps(res, indent=2)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
