"""Does the live bot do what the backtest does? READ-ONLY; safe beside the running bot.

Replays the exact live rule (ema_trend 30/150, ATR x2, H4) over the bot's live period on fresh broker
candles, and lines each backtest trade up against the positions the bot actually opened and closed
(from cTrader deal history). A faithful bot matches on direction and timing (within one bar) with entry
prices a few basis points apart. Gaps are expected around the outages (29 Nov - 6 Dec, 23 - 25 Dec).

    cd ~/edgelab && source .venv/bin/activate && set -a; source .env; set +a
    nice -n 19 python examples/replay_check.py

The $5k Pepperstone bot (EUR+BTC, 0.75% risk, live from 25 Nov), with its own .env:
    cd ~/edgelab && source .venv/bin/activate && set -a; source ~/edgelab-eurbtc/.env; set +a
    nice -n 19 python examples/replay_check.py --symbols EURUSD BTCUSD --risk-pct 0.75 --since 2026-11-25
"""
from __future__ import annotations

import argparse
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).parent))
from research_small_account import fetch_h4  # noqa: E402

from edgelab.backtest import run_backtest
from edgelab.config import load_config
from edgelab.models import Instrument
from edgelab.risk import RiskConfig
from edgelab.strategies import make_strategy

SYMBOLS = ["EURUSD", "GBPUSD", "XAUUSD", "BTCUSD"]
ASSET = {"BTCUSD": "crypto"}
BAR = pd.Timedelta(hours=4)


def replay(df: pd.DataFrame, sym: str, start: pd.Timestamp | None = None, risk_pct: float = 0.5) -> pd.DataFrame:
    _, cost, _ = load_config(asset_class=ASSET.get(sym, "fx"))
    risk = RiskConfig(risk_per_trade_pct=risk_pct, daily_loss_limit_pct=100.0,
                      max_drawdown_halt_pct=100.0, max_leverage=500.0)
    strat = make_strategy("ema_trend", fast=30, slow=150, atr_mult=2.0)
    inst = Instrument(sym, ASSET.get(sym, "fx"), min_qty=1e-6, qty_step=1e-6)
    # Like the bot: no trading before it was switched on, then take whatever the signal says.
    first = 0 if start is None else int(df.index.searchsorted(start))
    return run_backtest(df, strat, inst, cost, risk, 100_000.0, trade_from=first, reentry_cooldown_bars=1).trades


def live_positions(client, account_id: int, since_ms: int) -> dict[str, list[dict]]:
    """{symbol: [{open, dir, price, close, close_price}]} from the broker's deal history."""
    names = {i: n for n, i in client.symbols.items()}
    deals, frm, until = [], since_ms, int(datetime.now(timezone.utc).timestamp() * 1000)
    while frm < until:                                         # the API caps one request at a week
        to = min(until, frm + 7 * 86400 * 1000)
        res = client._call(client._req("ProtoOADealListReq", ctidTraderAccountId=account_id,
                                       fromTimestamp=frm, toTimestamp=to, maxRows=1000))
        deals += list(res.deal)
        frm = to
    pos = {}
    for d in sorted(deals, key=lambda d: d.executionTimestamp):
        at = pd.Timestamp(d.executionTimestamp, unit="ms", tz="UTC")
        if d.HasField("closePositionDetail"):
            p = pos.setdefault(d.positionId, {"symbol": names.get(d.symbolId, str(d.symbolId)), "open": None,
                                              "dir": -1 if d.tradeSide == 1 else 1, "price": d.closePositionDetail.entryPrice})
            p.update(close=at, close_price=d.executionPrice)
        else:
            pos.setdefault(d.positionId, {"symbol": names.get(d.symbolId, str(d.symbolId)),
                                          "open": at, "dir": 1 if d.tradeSide == 1 else -1,
                                          "price": d.executionPrice, "close": None, "close_price": None})
    out = defaultdict(list)
    for p in pos.values():
        out[p["symbol"]].append(p)
    return out


def show(t):
    return "-" if t is None or pd.isna(t) else f"{t:%m-%d %H:%M}"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2026-11-09", help="first trading bar the live bot saw (UTC date)")
    ap.add_argument("--symbols", nargs="+", default=SYMBOLS)
    ap.add_argument("--risk-pct", type=float, default=0.5)
    a = ap.parse_args()
    since = pd.Timestamp(a.since, tz="UTC")

    from edgelab.brokers.ctrader import CTraderClient, CTraderConfig
    cfg = CTraderConfig(os.environ["CTRADER_CLIENT_ID"], os.environ["CTRADER_CLIENT_SECRET"],
                        os.environ.get("CTRADER_ACCESS_TOKEN", ""), int(os.environ["CTRADER_ACCOUNT_ID"]), host_type="demo",
                        refresh_token=os.environ.get("CTRADER_REFRESH_TOKEN", ""),
                        token_store=os.environ.get("CTRADER_TOKEN_STORE", ".ctrader_refresh_token"),
                        read_only=True)   # never refresh: that would knock the running bot offline
    client = CTraderClient(cfg)
    client.connect()
    live = live_positions(client, cfg.account_id, int(since.timestamp() * 1000) - 30 * 86400 * 1000)

    matched = mismatched = 0
    for sym in a.symbols:
        df = fetch_h4(client, sym, since.year)            # whole year: enough bars to warm up the 150 EMA
        bt = replay(df[["open", "high", "low", "close"]], sym, since, a.risk_pct)
        bt = bt[bt["exit_time"] >= since]
        lv = sorted((p for p in live.get(sym, []) if (p["close"] or pd.Timestamp.max.tz_localize("UTC")) >= since),
                    key=lambda p: p["open"] or since)
        tests = [p for p in lv if p["open"] is not None and p["close"] is not None
                 and p["close"] - p["open"] < pd.Timedelta(minutes=15)]
        lv = [p for p in lv if p not in tests]      # opened and closed within minutes: manual test orders
        if tests:
            print(f"\n{sym}: left out {len(tests)} test orders (opened and closed within 15 minutes)")
        print(f"\n{sym}\n  {'':10}{'dir':>5}{'opened':>13}{'entry':>12}{'closed':>13}{'exit':>12}  note")
        used = set()
        for _, t in bt.iterrows():
            still_open = t["exit_reason"] == "end_of_data"
            hit = next((i for i, p in enumerate(lv) if i not in used and p["dir"] == t["direction"]
                        and (p["open"] is None or abs(p["open"] - t["entry_time"]) <= BAR + pd.Timedelta(hours=1))), None)
            print(f"  {'backtest':10}{'S' if t['direction'] < 0 else 'L':>5}{show(t['entry_time']):>13}"
                  f"{t['entry_price']:>12.5g}{'(open)' if still_open else show(t['exit_time']):>13}"
                  f"{'' if still_open else format(t['exit_price'], '.5g'):>12}")
            if hit is None:
                mismatched += 1
                print(f"  {'live':10}{'':>5}{'NO MATCHING LIVE POSITION':>38}  <- check: outage, or a bug")
                continue
            used.add(hit)
            p = lv[hit]
            bps = abs(p["price"] / t["entry_price"] - 1) * 1e4
            exit_ok = (p["close"] is None) == still_open
            ok = exit_ok and bps < 30
            matched += ok
            mismatched += not ok
            print(f"  {'live':10}{'S' if p['dir'] < 0 else 'L':>5}{show(p['open']):>13}{p['price']:>12.5g}"
                  f"{'(open)' if p['close'] is None else show(p['close']):>13}"
                  f"{'' if p['close_price'] is None else format(p['close_price'], '.5g'):>12}"
                  f"  {'MATCH' if ok else 'DIFFERENT'} (entry {bps:.0f} bps apart)")
        for i, p in enumerate(lv):
            if i not in used:
                mismatched += 1
                print(f"  {'live':10}{'S' if p['dir'] < 0 else 'L':>5}{show(p['open']):>13}{p['price']:>12.5g}"
                      f"{'(open)' if p['close'] is None else show(p['close']):>13}  <- live trade the backtest did not take")
    print(f"\n{matched} trades match, {mismatched} differ.")
    print("Read as: all match -> the live bot is a faithful copy of the tested strategy. A difference near an\n"
          "outage is expected; any other difference is worth a look before real money. Places no orders.")


if __name__ == "__main__":
    main()
