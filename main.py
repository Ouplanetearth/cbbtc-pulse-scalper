import math
import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

SYMBOL = "CBBTC"
USDC_UNIT = 1_000_000
MIN_BUY_USDC = 120 * USDC_UNIT
DEFAULT_LOT_USDC = 135 * USDC_UNIT
TREND_INIT_USDC = 190 * USDC_UNIT
MAX_BUY_USDC = 250 * USDC_UNIT
MIN_NOTIONAL_FALLBACK = 100 * USDC_UNIT
MAX_SLIPPAGE_BPS = 85
MAX_DRAWDOWN_LIMIT = 0.22


class PulseScalper:
    """Deterministic 1-minute cbBTC/USDC scalper combining vol-adaptive micro-grid, momentum, and dip-reversion."""

    def __init__(self) -> None:
        self.closes: deque[float] = deque(maxlen=150)
        self.ret_bps: deque[float] = deque(maxlen=60)
        self.ema_fast = 0.0
        self.ema_mid = 0.0
        self.ema_slow = 0.0
        self.vol_bps = 6.0
        self.peak_equity = 0.0
        self.last_buy_bar = -100
        self.last_sell_bar = -100
        self.pos_peak_price = 0.0
        self.lots: list[float] = []

    def _update_indicators(self, bar: dict) -> float:
        close = float(int(bar["c"]))
        if self.closes:
            prev = self.closes[-1]
            r_bps = (close - prev) * 10000.0 / prev if prev > 0 else 0.0
            self.ret_bps.append(r_bps)
        self.closes.append(close)

        n = len(self.closes)
        if n == 1:
            self.ema_fast = close
            self.ema_mid = close
            self.ema_slow = close
        else:
            self.ema_fast += (2.0 / 13.0) * (close - self.ema_fast)
            self.ema_mid += (2.0 / 25.0) * (close - self.ema_mid)
            self.ema_slow += (2.0 / 61.0) * (close - self.ema_slow)

        if len(self.ret_bps) >= 12:
            mean_r = sum(self.ret_bps) / len(self.ret_bps)
            var_r = sum((x - mean_r) ** 2 for x in self.ret_bps) / len(self.ret_bps)
            self.vol_bps = max(3.5, min(30.0, math.sqrt(var_r)))
        return close

    def _size_buy(self, target_usdc: int, state: makefun_bars.BarsState, min_notional: int) -> int:
        room = min(state.cash, state.weight_room(SYMBOL))
        floor = max(min_notional, MIN_BUY_USDC)
        if room < floor:
            return 0
        size = max(floor, min(MAX_BUY_USDC, target_usdc, room))
        if state.cash - size < floor and state.cash <= MAX_BUY_USDC and state.cash <= room:
            size = state.cash
        return size if size >= floor else 0

    def on_hello(self, state: makefun_bars.BarsState) -> None:
        self.peak_equity = float(state.equity)

    def on_batch(self, state: makefun_bars.BarsState, batch: dict) -> list[dict]:
        bar = None
        for b in batch["bars"]:
            if b["symbol"] == SYMBOL:
                bar = b
                break
        if bar is None:
            return []

        close = self._update_indicators(bar)
        seq = state.seq
        if state.equity > self.peak_equity:
            self.peak_equity = float(state.equity)

        held = state.positions.get(SYMBOL)
        held_qty = held.qty if held else 0
        if held_qty == 0:
            self.lots = []
            self.pos_peak_price = 0.0
        elif close > self.pos_peak_price:
            self.pos_peak_price = close

        if state.warming_up or len(self.closes) < 15:
            return []

        min_notional = max(
            MIN_NOTIONAL_FALLBACK,
            int(state.hello["fees"]["min_notional_quote_units"]),
        )
        dd = (self.peak_equity - state.equity) / self.peak_equity if self.peak_equity > 0 else 0.0
        if dd >= MAX_DRAWDOWN_LIMIT:
            if held_qty > 0:
                self.last_sell_bar = seq
                return [{"side": "sell", "symbol": SYMBOL, "qty": held_qty, "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            return []

        cl = list(self.closes)
        r3_bps = (close - cl[-4]) * 10000.0 / cl[-4]
        r5_bps = (close - cl[-6]) * 10000.0 / cl[-6]
        r15_bps = (close - cl[-16]) * 10000.0 / cl[-16] if len(cl) >= 16 else r5_bps
        uptrend = self.ema_fast > self.ema_slow and self.ema_mid > self.ema_slow

        grid_step_bps = max(14.0, 1.8 * self.vol_bps)
        tp_bps = max(24.0, 2.6 * self.vol_bps)
        lot_tp_bps = 20.0

        # --- EXIT LOGIC ---
        if held_qty > 0 and held is not None:
            pos_val = state.value(SYMBOL, held_qty)
            avg_pnl_bps = (pos_val - held.cost) * 10000.0 / held.cost if held.cost > 0 else 0.0
            from_peak_bps = (close - self.pos_peak_price) * 10000.0 / self.pos_peak_price if self.pos_peak_price > 0 else 0.0

            if avg_pnl_bps <= -250.0:
                self.last_sell_bar = seq
                return [{"side": "sell", "symbol": SYMBOL, "qty": held_qty, "max_slippage_bps": MAX_SLIPPAGE_BPS}]

            # Partial LIFO profit-taking on grid/dip sub-lots
            if len(self.lots) >= 2 and (seq - self.last_sell_bar) >= 1:
                newest_px = self.lots[-1]
                if (close - newest_px) * 10000.0 / newest_px >= lot_tp_bps:
                    sell_qty = int(held_qty // len(self.lots))
                    if sell_qty > 0 and state.value(SYMBOL, sell_qty) >= min_notional and state.value(SYMBOL, held_qty - sell_qty) >= min_notional:
                        self.lots.pop()
                        self.last_sell_bar = seq
                        return [{"side": "sell", "symbol": SYMBOL, "qty": sell_qty, "max_slippage_bps": MAX_SLIPPAGE_BPS}]

            # Full exit: trailing stop in uptrend, clean TP otherwise
            if uptrend:
                if avg_pnl_bps >= 50.0 and from_peak_bps <= -25.0:
                    self.last_sell_bar = seq
                    return [{"side": "sell", "symbol": SYMBOL, "qty": held_qty, "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            else:
                if (avg_pnl_bps >= tp_bps and close <= cl[-2]) or avg_pnl_bps >= tp_bps * 1.35:
                    self.last_sell_bar = seq
                    return [{"side": "sell", "symbol": SYMBOL, "qty": held_qty, "max_slippage_bps": MAX_SLIPPAGE_BPS}]

        # --- ENTRY & GRID / MOMENTUM SCALING ---
        if (seq - self.last_buy_bar) >= 1 and (seq - self.last_sell_bar) >= 1:
            if held_qty == 0:
                dip = (r5_bps <= -6.0 or close < self.ema_fast * (1.0 - 4.0 / 10000.0)) and close >= cl[-2]
                mom = self.ema_fast > self.ema_slow and r15_bps >= 5.0 and close > cl[-2]
                if dip or mom:
                    target = TREND_INIT_USDC if mom else DEFAULT_LOT_USDC
                    size = self._size_buy(target, state, min_notional)
                    if size > 0:
                        self.lots.append(close)
                        self.pos_peak_price = close
                        self.last_buy_bar = seq
                        return [{"side": "buy", "symbol": SYMBOL, "notional_quote_units": size, "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            elif len(self.lots) < 7:
                size = self._size_buy(DEFAULT_LOT_USDC, state, min_notional)
                if size > 0:
                    min_px = min(self.lots)
                    max_px = max(self.lots)
                    # Vol-adaptive grid scale-in on dips
                    if (min_px - close) * 10000.0 / min_px >= grid_step_bps and close >= cl[-2]:
                        self.lots.append(close)
                        self.last_buy_bar = seq
                        return [{"side": "buy", "symbol": SYMBOL, "notional_quote_units": size, "max_slippage_bps": MAX_SLIPPAGE_BPS}]
                    # Momentum pyramid in confirmed uptrend
                    if self.ema_fast > self.ema_slow and (close - max_px) * 10000.0 / max_px >= grid_step_bps * 0.8 and r5_bps > 0.0:
                        self.lots.append(close)
                        self.last_buy_bar = seq
                        return [{"side": "buy", "symbol": SYMBOL, "notional_quote_units": size, "max_slippage_bps": MAX_SLIPPAGE_BPS}]
                    # Micro dip-reversion bounce inside active grid
                    if len(self.lots) <= 4 and (self.lots[-1] - close) * 10000.0 / self.lots[-1] >= 6.0 and r3_bps <= -3.0 and close > cl[-2]:
                        self.lots.append(close)
                        self.last_buy_bar = seq
                        return [{"side": "buy", "symbol": SYMBOL, "notional_quote_units": size, "max_slippage_bps": MAX_SLIPPAGE_BPS}]

        return []


def main() -> None:
    bot = PulseScalper()
    makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)


if __name__ == "__main__":
    main()
