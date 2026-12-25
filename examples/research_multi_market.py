"""Does the live H4 trend rule work on MORE markets, unchanged? (2026-12-25)

The rule is the one the live bot trades: ema_trend fast=30 slow=150, ATR x2 stop, H4. No re-tuning.

Decided BEFORE any result was seen:
  * the new markets are the fixed list in MARKETS below, chosen for being liquid and available on cTrader,
    not for how they performed. Every market that has data is kept in the verdict, good or bad.
  * the verdict is the basket of ALL new markets together (no picking), and then the live 4 + all new.
  * a new basket is worth adding only if, at 0.25% risk per trade, it has PF >= 1.3, max drawdown under 15%,
    still PF >= 1.0 with doubled costs, and is positive in BOTH halves of its history.
  * index and energy costs are assumptions (config costs.index / costs.energy); measure them before trading.

Read-only (never refreshes the token): safe beside the live bot. Run ON THE SERVER:

    cd ~/edgelab && source .venv/bin/activate && set -a; source .env; set +a
    python examples/research_multi_market.py --fetch      # first time: downloads H4 candles
    python examples/research_multi_market.py              # later: reuses data/<SYMBOL>_h4.parquet
"""
from __future__ import annotations

import argparse
import os
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).parent))
from research_small_account import fetch_h4, pooled_account  # noqa: E402

from edgelab.backtest import run_backtest
from edgelab.config import load_config
from edgelab.data.storage import load_candles, save_candles
from edgelab.models import Instrument
from edgelab.risk import RiskConfig
from edgelab.strategies import make_strategy

LIVE = {"EURUSD": "fx", "GBPUSD": "fx", "XAUUSD": "metal", "BTCUSD": "crypto"}
# market -> (sector, cost class, broker names to try in order)
MARKETS = {
    "USDJPY": ("FX", "fx", ["USDJPY"]),          "AUDUSD": ("FX", "fx", ["AUDUSD"]),
    "NZDUSD": ("FX", "fx", ["NZDUSD"]),          "USDCAD": ("FX", "fx", ["USDCAD"]),
    "USDCHF": ("FX", "fx", ["USDCHF"]),          "EURJPY": ("FX", "fx", ["EURJPY"]),
    "GBPJPY": ("FX", "fx", ["GBPJPY"]),          "EURGBP": ("FX", "fx", ["EURGBP"]),
    "XAGUSD": ("Metals", "metal", ["XAGUSD"]),
    "ETHUSD": ("Crypto", "crypto", ["ETHUSD"]),  "SOLUSD": ("Crypto", "crypto", ["SOLUSD"]),
    "XRPUSD": ("Crypto", "crypto", ["XRPUSD"]),  "LTCUSD": ("Crypto", "crypto", ["LTCUSD"]),
    "US500":  ("Indices", "index", ["US500", "SPX500", "US500CASH", "SP500"]),
    "US100":  ("Indices", "index", ["US100", "NAS100", "USTEC", "NDX100", "US100CASH"]),
    "GER40":  ("Indices", "index", ["GER40", "DE40", "GER30", "DAX40", "GER40CASH"]),
    "UK100":  ("Indices", "index", ["UK100", "FTSE100", "UK100CASH"]),
    "JP225":  ("Indices", "index", ["JP225", "JPN225", "NIKKEI225", "JP225CASH"]),
    "WTI":    ("Energy", "energy", ["XTIUSD", "USOIL", "WTI", "OILUSD", "CLUSD"]),
    "BRENT":  ("Energy", "energy", ["XBRUSD", "UKOIL", "BRENT"]),
    "NATGAS": ("Energy", "energy", ["XNGUSD", "NATGAS", "NGAS"]),
}
# Measured on this demo 2026-11-05 where known; the rest are cautious assumptions in basis points.
COSTS = {
    "fx": dict(spread_bps=1.0, fee_bps_per_side=0.0, slippage_bps_per_side=0.2),
    "metal": dict(spread_bps=1.5, fee_bps_per_side=0.0, slippage_bps_per_side=0.5),
    "crypto": dict(spread_bps=8.0, fee_bps_per_side=0.0, slippage_bps_per_side=2.0),
    "index": dict(spread_bps=2.0, fee_bps_per_side=0.0, slippage_bps_per_side=0.5),
    "energy": dict(spread_bps=4.0, fee_bps_per_side=0.0, slippage_bps_per_side=1.0),
}
NOTIONAL, RISK, KILL = 100_000.0, 0.0025, 0.20


def trades_for(df, cost_class, stress=1.0):
    _, base, _ = load_config(asset_class="fx")
    c = {k: v * stress for k, v in COSTS[cost_class].items()}
    cost = replace(base, **c)
    risk = RiskConfig(risk_per_trade_pct=0.75, daily_loss_limit_pct=100.0,
                      max_drawdown_halt_pct=100.0, max_leverage=1e6)
    strat = make_strategy("ema_trend", fast=30, slow=150, atr_mult=2.0)
    inst = Instrument("X", "fx", min_qty=1e-6, qty_step=1e-6)     # never size-rejected; R is scale-free
    return run_backtest(df, strat, inst, cost, risk, NOTIONAL, reentry_cooldown_bars=1).trades


def stats(t):
    if len(t) == 0:
        return dict(n=0, pf=float("nan"), exp=float("nan"))
    r = t["r_multiple"].to_numpy(float)
    pf = r[r > 0].sum() / -r[r < 0].sum() if (r < 0).any() else float("inf")
    return dict(n=len(t), pf=pf, exp=float(r.mean()))


def fmt(x):
    return "inf" if x == float("inf") else ("-" if x != x else f"{x:.2f}")


def basket(name, by_sym, syms, stressed=None):
    syms = [s for s in syms if s in by_sym and len(by_sym[s])]
    if not syms:
        return None
    r = pooled_account(by_sym, syms, 10_000.0, RISK, KILL)
    exits = pd.concat([by_sym[s]["exit_time"] for s in syms]).sort_values()
    cut = exits.iloc[len(exits) // 2]
    halves = [pooled_account({s: by_sym[s][(by_sym[s]["exit_time"] < cut) == first] for s in syms},
                             syms, 10_000.0, RISK, KILL) for first in (True, False)]
    st = pooled_account(stressed, syms, 10_000.0, RISK, KILL) if stressed else None
    ok = (r["pf"] >= 1.3 and r["maxdd_pct"] < 15 and (st is None or st["pf"] >= 1.0)
          and all(h["trades"] and h["net_pct"] > 0 for h in halves))
    print(f"{name:30}{len(syms):>4}{r['trades']:>7}{fmt(r['pf']):>7}{r['exp_r']:>7.2f}{r['net_pct']:>8.1f}"
          f"{r['maxdd_pct']:>8.1f}{fmt(st['pf']) if st else '-':>9}{halves[0]['net_pct']:>8.1f}"
          f"{halves[1]['net_pct']:>8.1f}  {'PASS' if ok else 'fail'}")
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fetch", action="store_true")
    ap.add_argument("--start-year", type=int, default=2015)
    ap.add_argument("--data-dir", default="data")
    a = ap.parse_args()
    ddir = Path(a.data_dir)
    names = {s: s for s in LIVE}
    if a.fetch:
        from edgelab.brokers.ctrader import CTraderClient, CTraderConfig
        client = CTraderClient(CTraderConfig(
            os.environ["CTRADER_CLIENT_ID"], os.environ["CTRADER_CLIENT_SECRET"], os.environ["CTRADER_ACCESS_TOKEN"],
            int(os.environ["CTRADER_ACCOUNT_ID"]), host_type="demo",
            refresh_token=os.environ.get("CTRADER_REFRESH_TOKEN", ""),
            token_store=os.environ.get("CTRADER_TOKEN_STORE", ".ctrader_refresh_token"), read_only=True))
        client.connect()
        for m, (_, _, tries) in MARKETS.items():
            hit = next((t for t in tries if t in client.symbols), None)
            if not hit:
                near = [n for n in client.symbols if any(t[:3] in n for t in tries)][:8]
                print(f"   {m}: not on this account (similar names: {', '.join(near) or 'none'})")
                continue
            names[m] = hit
        for m, sym in names.items():
            out = ddir / f"{m}_h4.parquet"
            if m in LIVE and out.exists():
                continue
            print(f"fetching {m} ({sym}) H4 ...")
            df = fetch_h4(client, sym, a.start_year)
            save_candles(df[["open", "high", "low", "close"]], out)
            print(f"   {m}: {len(df)} bars  {df.index[0]:%Y-%m-%d} -> {df.index[-1]:%Y-%m-%d}")

    classes = {**LIVE, **{m: c for m, (_, c, _) in MARKETS.items()}}
    sectors = {**{s: "live" for s in LIVE}, **{m: sec for m, (sec, _, _) in MARKETS.items()}}
    by, by2 = {}, {}
    print(f"\n{'='*96}\nMULTI-MARKET TEST  rule: ema_trend 30/150 ATR x2 H4, unchanged  |  pooled at "
          f"{RISK:.2%} risk/trade, 20% kill\n{'='*96}")
    print(f"{'market':10}{'sector':9}{'bars':>7}{'from':>12}{'trades':>8}{'PF':>7}{'exp_R':>8}{'PF 2x cost':>12}")
    for m in classes:
        p = ddir / f"{m}_h4.parquet"
        if not p.exists():
            continue
        df = load_candles(p)
        by[m], by2[m] = trades_for(df, classes[m]), trades_for(df, classes[m], 2.0)
        s, s2 = stats(by[m]), stats(by2[m])
        print(f"{m:10}{sectors[m]:9}{len(df):>7}  {df.index[0]:%Y-%m-%d}{s['n']:>8}{fmt(s['pf']):>7}"
              f"{s['exp']:>8.2f}{fmt(s2['pf']):>12}")
    new = [m for m in MARKETS if m in by]
    if not new:
        raise SystemExit("no new-market data: run once with --fetch")
    print(f"\n{'basket':30}{'mkts':>4}{'trades':>7}{'PF':>7}{'exp_R':>7}{'net%':>8}{'maxDD%':>8}{'PF 2x':>9}"
          f"{'1st%':>8}{'2nd%':>8}  verdict")
    basket("live 4 (reference)", by, list(LIVE), by2)
    verdict = basket("ALL new markets (the test)", by, new, by2)
    basket("live 4 + ALL new", by, list(LIVE) + new, by2)
    print("\nby sector, for understanding only (not for picking):")
    for sec in ("FX", "Metals", "Crypto", "Indices", "Energy"):
        basket(f"  {sec}", by, [m for m in new if sectors[m] == sec], by2)
    print(f"\nVERDICT on the pre-registered test: {'PASS - worth adding to the demo' if verdict else 'FAIL - keep the live 4 as they are'}")
    print("Caveats: pooled by exit time (ignores overlapping open positions, so real drawdown is somewhat worse);"
          "\ncrypto coins move together, so several of them add less diversity than the count suggests;"
          "\nindex/energy costs are assumptions; history is only what this broker serves (about 6 years).")


if __name__ == "__main__":
    main()
