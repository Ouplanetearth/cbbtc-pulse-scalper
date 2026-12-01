import math
import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

SYMBOL = "CBBTC"
USDC_UNIT = 1_000_000
MIN_CORE_BUY_USDC = 120 * USDC_UNIT
MIN_FILLER_BUY_USDC = 105 * USDC_UNIT
DEFAULT_LOT_USDC = 145 * USDC_UNIT
TREND_INIT_USDC = 210 * USDC_UNIT
FILLER_LOT_USDC = 105 * USDC_UNIT
MAX_BUY_USDC = 250 * USDC_UNIT
MIN_NOTIONAL_FALLBACK = 100 * USDC_UNIT
MAX_SLIPPAGE_BPS = 85
MAX_DRAWDOWN_LIMIT = 0.095

PACE_TARGET_240 = 27
PACE_TARGET_120 = 14
PACE_TARGET_60 = 6
PACE_BASE_GAP = 8
PACE_FORCE_GAP = 15
PACE_EMERGENCY_WAIT = 5
FILLER_TP_BPS = 18.0
CORE_TRIM_TP_BPS = 18.0


class PulseScalper:
    """Deterministic 1-minute cbBTC/USDC scalper with isolated core grid/trend book and pace-aware filler."""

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
        self.last_order_bar = -100
        self.pos_peak_price = 0.0

        # Isolated core accounting so filler pacing never distorts core cost basis
        self.core_lots: list[float] = []
        self.core_qty = 0
        self.core_cost = 0

        # Independent filler lots: [entry_price, qty, entry_seq]
        self.filler_lots: list[list] = []
        self.fill_seqs: deque[int] = deque()
        self.pending_kind: str | None = None
        self.pending_notional = 0
        self.pending_px = 0.0

    def _reconcile_fills(self, state: makefun_bars.BarsState, batch: dict) -> None:
        for f in batch.get("fills", []):
            if f.get("status") == "filled":
                self.fill_seqs.append(state.seq - 1)
                fq = int(f.get("qty", 0))
                if self.pending_kind == "core_buy":
                    self.core_qty += fq
                    self.core_cost += self.pending_notional
                elif self.pending_kind == "core_sell_part":
                    if self.core_qty > 0:
                        sq = min(fq, self.core_qty)
                        self.core_cost -= self.core_cost * sq // self.core_qty
                        self.core_qty -= sq
                elif self.pending_kind == "core_sell_all":
                    self.core_qty = 0
                    self.core_cost = 0
                elif self.pending_kind == "filler_buy":
                    self.filler_lots.append([self.pending_px, fq, state.seq - 1])
                elif self.pending_kind == "filler_sell" and self.filler_lots:
                    self.filler_lots.pop()
            elif self.pending_kind == "core_buy" and self.core_lots:
                self.core_lots.pop()

        self.pending_kind = None
        self.pending_notional = 0
        self.pending_px = 0.0
        while self.fill_seqs and self.fill_seqs[0] <= state.seq - 240:
            self.fill_seqs.popleft()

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

    def _size_core_buy(self, target_usdc: int, min_buy: int, state: makefun_bars.BarsState) -> int:
        reserve = max(0, (FILLER_LOT_USDC + 3 * USDC_UNIT) - len(self.filler_lots) * (FILLER_LOT_USDC // 2))
        room = min(state.cash - reserve, state.weight_room(SYMBOL) - reserve)
        if room < min_buy:
            return 0
        size = max(min_buy, min(MAX_BUY_USDC, target_usdc, room))
        return size if size >= min_buy else 0

    def _sell_order(self, qty: int, seq: int, kind: str) -> list[dict]:
        self.last_sell_bar = seq
        self.last_order_bar = seq
        self.pending_kind = kind
        return [{"side": "sell", "symbol": SYMBOL, "qty": qty, "max_slippage_bps": MAX_SLIPPAGE_BPS}]

    def _buy_order(self, amount: int, seq: int, kind: str, price: float) -> list[dict]:
        self.last_buy_bar = seq
        self.last_order_bar = seq
        self.pending_kind = kind
        self.pending_notional = amount
        self.pending_px = price
        return [{"side": "buy", "symbol": SYMBOL, "notional_quote_units": amount, "max_slippage_bps": MAX_SLIPPAGE_BPS}]

    def _valid_sell_qty(self, sq: int, hq: int, state: makefun_bars.BarsState, min_notional: int) -> bool:
        if sq <= 0 or sq > hq:
            return False
        if sq == hq:
            return True
        return state.value(SYMBOL, sq) >= min_notional and state.value(SYMBOL, hq - sq) >= min_notional

    def on_hello(self, state: makefun_bars.BarsState) -> None:
        self.peak_equity = float(state.equity)

    def on_batch(self, state: makefun_bars.BarsState, batch: dict) -> list[dict]:
        self._reconcile_fills(state, batch)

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
            self.core_lots = []
            self.core_qty = 0
            self.core_cost = 0
            self.filler_lots = []
            self.pos_peak_price = 0.0
        else:
            self.core_qty = min(held_qty, self.core_qty)
            if close > self.pos_peak_price:
                self.pos_peak_price = close

        if state.warming_up or len(self.closes) < 15:
            return []

        min_notional = max(MIN_NOTIONAL_FALLBACK, int(state.hello["fees"]["min_notional_quote_units"]))
        min_buy_core = max(MIN_CORE_BUY_USDC, min_notional)
        min_buy_fill = max(MIN_FILLER_BUY_USDC, min_notional)

        dd = (self.peak_equity - state.equity) / self.peak_equity if self.peak_equity > 0 else 0.0
        if dd >= MAX_DRAWDOWN_LIMIT:
            if held_qty > 0:
                self.core_lots = []
                self.filler_lots = []
                return self._sell_order(held_qty, seq, "core_sell_all")
            return []

        cl = list(self.closes)
        r3_bps = (close - cl[-4]) * 10000.0 / cl[-4]
        r5_bps = (close - cl[-6]) * 10000.0 / cl[-6]
        r15_bps = (close - cl[-16]) * 10000.0 / cl[-16] if len(cl) >= 16 else r5_bps
        uptrend = self.ema_fast > self.ema_slow and self.ema_mid > self.ema_slow

        grid_step_bps = max(14.0, 1.8 * self.vol_bps)
        tp_bps = max(24.0, 2.6 * self.vol_bps)
        filler_qty_sum = sum(x[1] for x in self.filler_lots)

        # --- 1. FILLER PROFIT TAKE ---
        if self.filler_lots and (seq - self.last_sell_bar) >= 1:
            best_i = min(range(len(self.filler_lots)), key=lambda i: self.filler_lots[i][0])
            fpx, fqty, _ = self.filler_lots[best_i]
            fpnl = (close - fpx) * 10000.0 / fpx
            if fpnl >= FILLER_TP_BPS and (close <= cl[-2] or fpnl >= FILLER_TP_BPS + 5.0):
                sq = held_qty if (self.core_qty == 0 and len(self.filler_lots) == 1) else min(fqty, held_qty)
                if self._valid_sell_qty(sq, held_qty, state, min_notional):
                    self.filler_lots[best_i], self.filler_lots[-1] = self.filler_lots[-1], self.filler_lots[best_i]
                    return self._sell_order(sq, seq, "filler_sell")

        # --- 2. CORE EXIT ---
        if self.core_qty > 0 and self.core_cost > 0:
            core_val = state.value(SYMBOL, self.core_qty)
            avg_pnl_bps = (core_val - self.core_cost) * 10000.0 / self.core_cost
            from_peak_bps = (close - self.pos_peak_price) * 10000.0 / self.pos_peak_price if self.pos_peak_price > 0 else 0.0

            if avg_pnl_bps <= -250.0:
                sq = held_qty if filler_qty_sum == 0 else min(self.core_qty, held_qty)
                if self._valid_sell_qty(sq, held_qty, state, min_notional):
                    self.core_lots = []
                    return self._sell_order(sq, seq, "core_sell_all")

            if len(self.core_lots) >= 2 and (seq - self.last_sell_bar) >= 1:
                if (close - self.core_lots[-1]) * 10000.0 / self.core_lots[-1] >= 20.0:
                    sq = int(self.core_qty // len(self.core_lots))
                    if self._valid_sell_qty(sq, held_qty, state, min_notional):
                        self.core_lots.pop()
                        return self._sell_order(sq, seq, "core_sell_part")

            exit_core = (
                (avg_pnl_bps >= 50.0 and from_peak_bps <= -25.0)
                if uptrend
                else ((avg_pnl_bps >= tp_bps and close <= cl[-2]) or avg_pnl_bps >= tp_bps * 1.35)
            )
            if exit_core and (seq - self.last_sell_bar) >= 1:
                sq = held_qty if filler_qty_sum == 0 else min(self.core_qty, held_qty)
                if self._valid_sell_qty(sq, held_qty, state, min_notional):
                    self.core_lots = []
                    return self._sell_order(sq, seq, "core_sell_all")

        # --- 3. CORE ENTRY & GRID / MOMENTUM SCALING ---
        if (seq - self.last_buy_bar) >= 1 and (seq - self.last_sell_bar) >= 1:
            if not self.core_lots:
                dip = (r5_bps <= -6.0 or close < self.ema_fast * (1.0 - 4.0 / 10000.0)) and close >= cl[-2]
                mom = self.ema_fast > self.ema_slow and r15_bps >= 5.0 and close > cl[-2]
                if dip or mom:
                    size = self._size_core_buy(TREND_INIT_USDC if mom else DEFAULT_LOT_USDC, min_buy_core, state)
                    if size > 0:
                        self.core_lots.append(close)
                        if held_qty == 0:
                            self.pos_peak_price = close
                        return self._buy_order(size, seq, "core_buy", close)
            elif len(self.core_lots) < 7:
                size = self._size_core_buy(DEFAULT_LOT_USDC, min_buy_core, state)
                if size > 0:
                    min_px = min(self.core_lots)
                    max_px = max(self.core_lots)
                    if (min_px - close) * 10000.0 / min_px >= grid_step_bps and close >= cl[-2]:
                        self.core_lots.append(close)
                        return self._buy_order(size, seq, "core_buy", close)
                    if self.ema_fast > self.ema_slow and (close - max_px) * 10000.0 / max_px >= grid_step_bps * 0.8 and r5_bps > 0.0:
                        self.core_lots.append(close)
                        return self._buy_order(size, seq, "core_buy", close)
                    if len(self.core_lots) <= 4 and (self.core_lots[-1] - close) * 10000.0 / self.core_lots[-1] >= 6.0 and r3_bps <= -3.0 and close > cl[-2]:
                        self.core_lots.append(close)
                        return self._buy_order(size, seq, "core_buy", close)

        # --- 4. PACE-AWARE LIVE PACING / FILLER ---
        w240 = min(240, seq + 1)
        w120 = min(120, seq + 1)
        w60 = min(60, seq + 1)
        behind = max(
            math.ceil(PACE_TARGET_240 * w240 / 240.0) - len(self.fill_seqs),
            math.ceil(PACE_TARGET_120 * w120 / 120.0) - sum(1 for x in self.fill_seqs if x > seq - 120),
            math.ceil(PACE_TARGET_60 * w60 / 60.0) - sum(1 for x in self.fill_seqs if x > seq - 60),
        )
        idle_bars = seq - self.last_order_bar
        eff_gap = max(3, PACE_BASE_GAP - max(0, behind - 1))

        if (behind > 0 and idle_bars >= eff_gap) or idle_bars >= PACE_FORCE_GAP:
            if self.filler_lots and (seq - self.last_sell_bar) >= 1:
                best_i = min(range(len(self.filler_lots)), key=lambda i: self.filler_lots[i][0])
                fpx, fqty, fbar = self.filler_lots[best_i]
                fpnl = (close - fpx) * 10000.0 / fpx
                if (seq - fbar) >= 3 and (fpnl >= 15.0 or (behind >= 3 and idle_bars >= PACE_FORCE_GAP and fpnl >= 0.0)):
                    sq = held_qty if (self.core_qty == 0 and len(self.filler_lots) == 1) else min(fqty, held_qty)
                    if self._valid_sell_qty(sq, held_qty, state, min_notional):
                        self.filler_lots[best_i], self.filler_lots[-1] = self.filler_lots[-1], self.filler_lots[best_i]
                        return self._sell_order(sq, seq, "filler_sell")

            if self.core_qty > 0 and self.core_cost > 0 and (seq - self.last_sell_bar) >= 1:
                core_val = state.value(SYMBOL, self.core_qty)
                avg_pnl = (core_val - self.core_cost) * 10000.0 / self.core_cost
                if (not uptrend and avg_pnl >= CORE_TRIM_TP_BPS) or avg_pnl >= 32.0:
                    sq = int(self.core_qty * min(0.45, FILLER_LOT_USDC / max(1, core_val)))
                    if self._valid_sell_qty(sq, held_qty, state, min_notional):
                        if len(self.core_lots) > 1:
                            self.core_lots.pop()
                        return self._sell_order(sq, seq, "core_sell_part")

            if len(self.filler_lots) < 3 and (seq - self.last_sell_bar) >= 1:
                room = min(state.cash, state.weight_room(SYMBOL))
                if room >= min_buy_fill:
                    ok_grid = True
                    if self.filler_lots:
                        min_fpx = min(x[0] for x in self.filler_lots)
                        ok_grid = (min_fpx - close) * 10000.0 / min_fpx >= 8.0 or idle_bars >= PACE_FORCE_GAP
                    if ok_grid and (close >= cl[-2] or idle_bars >= eff_gap + 3):
                        size = max(min_buy_fill, min(FILLER_LOT_USDC, room))
                        if held_qty == 0:
                            self.pos_peak_price = close
                        return self._buy_order(size, seq, "filler_buy", close)

            if self.filler_lots and (seq - self.last_sell_bar) >= 1 and (behind >= 3 or idle_bars >= PACE_FORCE_GAP + PACE_EMERGENCY_WAIT):
                best_i = min(range(len(self.filler_lots)), key=lambda i: self.filler_lots[i][0])
                _, fqty, _ = self.filler_lots[best_i]
                sq = held_qty if (self.core_qty == 0 and len(self.filler_lots) == 1) else min(fqty, held_qty)
                if self._valid_sell_qty(sq, held_qty, state, min_notional):
                    self.filler_lots[best_i], self.filler_lots[-1] = self.filler_lots[-1], self.filler_lots[best_i]
                    return self._sell_order(sq, seq, "filler_sell")

        return []


def main() -> None:
    bot = PulseScalper()
    makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)


if __name__ == "__main__":
    main()
