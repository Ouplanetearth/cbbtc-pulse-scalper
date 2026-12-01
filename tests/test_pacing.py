import gzip
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "vendor"))
sys.path.insert(0, ROOT)

import makefun_bars  # noqa: E402
from main import PulseScalper  # noqa: E402

KIT_BARS = os.path.join(
    os.path.dirname(ROOT),
    "btc-scalp-4h-kit",
    "btc-race-4h-20261201-1000-kit",
    "dataset",
    "bars",
    "CBBTC.ndjson.gz",
)

HELLO = {
    "type": "hello",
    "protocol": "agent-fun/bars-replay/v1",
    "seed": "1",
    "symbols": [{"symbol": "CBBTC", "mint": "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij", "price_scale": 5, "qty_scale": 8}],
    "capital": {"quote": "USDC", "quote_scale": 6, "quote_units": "1000000000"},
    "bar_interval": "1m",
    "first_close_ms": 0,
    "caps": {"max_open_positions": 1, "max_orders_per_bar": 16, "max_weight_bps": 10000, "shorts": False, "leverage": False},
    "fees": {"fee_bps": 4, "slippage_bps": 2, "min_notional_quote_units": "100000000"},
    "latency_bars": 1,
}


def run_window(bars: list[dict]) -> dict:
    hello = dict(HELLO, first_close_ms=bars[0]["t"])
    state = makefun_bars.BarsState(hello)
    bot = PulseScalper()
    bot.on_hello(state)

    pending: list[dict] = []
    cash = 1_000_000_000
    qty = 0
    cost = 0
    trades = 0
    rejected = 0
    fees_paid = 0
    min_buy = None
    peak = cash
    max_dd = 0.0
    trade_bars: list[int] = []
    scale_div = 10**7

    for seq, b in enumerate(bars):
        o = int(b["o"])
        c = int(b["c"])
        od = int(b["o_depth"][0])
        fills = []
        for ord_ in pending:
            if ord_["side"] == "buy":
                amt = int(ord_["notional_quote_units"])
                min_buy = amt if min_buy is None else min(min_buy, amt)
                if amt > cash or amt < 100_000_000:
                    rejected += 1
                    fills.append({"status": "rejected", "reason": "invalid"})
                    continue
                fee = amt * 4 // 10000
                fees_paid += fee
                net = amt - fee
                dq = int(net * scale_div // (o * 1.0002 * (1.0 + net / od)))
                cash -= amt
                qty += dq
                cost += amt
                trades += 1
                trade_bars.append(seq)
                fills.append({"status": "filled", "side": "buy", "qty": str(dq), "notional_quote_units": str(amt)})
            else:
                sq = min(qty, int(ord_["qty"]))
                if sq <= 0:
                    rejected += 1
                    fills.append({"status": "rejected", "reason": "invalid"})
                    continue
                vo = sq * o // scale_div
                gross = int(sq * (o * 0.9998 / (1.0 + vo / od)) // scale_div)
                fee = gross * 4 // 10000
                fees_paid += fee
                cash += gross - fee
                cost -= cost * sq // qty
                qty -= sq
                trades += 1
                trade_bars.append(seq)
                fills.append({"status": "filled", "side": "sell", "qty": str(sq)})

        eq = cash + qty * c // scale_div
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak
        if dd > max_dd:
            max_dd = dd

        pos_list = [{"symbol": "CBBTC", "qty": str(qty), "cost_quote_units": str(cost)}] if qty > 0 else []
        batch = {
            "type": "batch",
            "seq": seq,
            "t": b["t"],
            "bars": [b],
            "fills": fills,
            "account": {"cash_quote_units": str(cash), "positions": pos_list, "equity_quote_units": str(eq)},
        }
        state.apply_batch(batch)
        pending = bot.on_batch(state, batch) or []

    if qty > 0:
        lc = int(bars[-1]["c"])
        ld = int(bars[-1]["c_depth"][0])
        vc = qty * lc // scale_div
        gross = int(qty * (lc * 0.9998 / (1.0 + vc / ld)) // scale_div)
        fee = gross * 4 // 10000
        fees_paid += fee
        cash += gross - fee

    sliding_counts = (
        [sum(1 for x in trade_bars if st <= x < st + 240) for st in range(len(bars) - 240 + 1)]
        if len(bars) >= 240
        else [trades]
    )
    pnl_1x = (cash - 1_000_000_000) / 1e6
    return {
        "pnl_1x": pnl_1x,
        "pnl_2x": pnl_1x - fees_paid / 1e6,
        "trades": trades,
        "rejected": rejected,
        "max_dd": max_dd,
        "min_buy_usdc": (min_buy or 0) / 1e6,
        "min_sliding_240": min(sliding_counts),
        "max_sliding_240": max(sliding_counts),
    }


def main() -> None:
    with gzip.open(KIT_BARS, "rt") as fh:
        bars = [dict(json.loads(line), symbol="CBBTC") for line in fh]

    full = run_window(bars)
    standalone = [run_window(bars[s : s + 240])["trades"] for s in range(0, len(bars) - 240 + 1, 120)]
    print("Full 24h:", full)
    print("Standalone 240-bar slices trades:", standalone, "min:", min(standalone))

    assert full["rejected"] == 0, f"unexpected rejections: {full['rejected']}"
    assert full["min_buy_usdc"] >= 105.0, f"buy below 105 USDC: {full['min_buy_usdc']}"
    assert full["max_dd"] <= 0.10, f"drawdown above 10%: {full['max_dd']}"
    assert full["trades"] >= 180, f"total trades below 180: {full['trades']}"
    assert full["min_sliding_240"] >= 24, f"min sliding 240-bar trades < 24: {full['min_sliding_240']}"
    assert min(standalone) >= 24, f"min standalone 240-bar trades < 24: {min(standalone)}"
    assert full["pnl_1x"] > 0.0 and full["pnl_2x"] > 0.0, f"non-positive PnL: {full}"
    print("ALL SLIDING-WINDOW & PACING CHECKS PASSED")


if __name__ == "__main__":
    main()
