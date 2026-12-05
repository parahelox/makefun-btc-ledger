"""BTC Ledger bot: Volatility-Sized Dislocation Reversion + Broad Alt-Bull Wave.

Speaks the agent-fun/btc-ledger/v1 lockstep NDJSON protocol on stdin/stdout using
only the Python 3.13 standard library. Deterministic, zero network, exact integer
shadow ledger mirroring the exchange accounting to the single pBTC.
"""

from __future__ import annotations

import json
import math
import sys

PBTC_PER_BTC = 10**12
QTY_PER_UNIT = 10**12
BPS = 10_000
FEE_BPS = 30
STEP_MS = 15 * 60_000
HOLD_DECISION = {"action": "hold"}

# Strategy parameters (plateau-validated on historical 15m ETH/SOL/RAY vs BTC windows)
DIP_LOOKBACK = 36
DIP_THRESHOLD = -0.035
DIP_CRASH_24 = -0.016
DIP_CRASH_48 = -0.020
DIP_BAR_MAX = 0.022
DIP_STOP_LOSS = -0.038
DIP_TP1 = 0.050
DIP_TP2 = 0.150
DIP_RUNNER_TRAIL = 0.024
DIP_RUNNER_LOCK = 0.006
DIP_MAX_HOLD = 96
DIP_BASE_SIZE = 65
DIP_TARGET_VOL = 0.0040
DIP_MAX_INIT_RISK = 0.022

MAC_MED48_MIN = 0.020
MAC_MIN24_MIN = 0.004
MAC_R48_MIN = 0.012
MAC_ER48_MIN = 0.35
MAC_DD16_MIN = -0.012
MAC_BASE_SIZE = 55
MAC_STOP_LOSS = -0.022
MAC_TP1 = 0.055
MAC_TP2 = 0.180
MAC_RUNNER_TRAIL = 0.022
MAC_RUNNER_LOCK = 0.006

HOUSE_MONEY_EQ = 1.015
HOUSE_MONEY_BOOST = 1.35
MIN_TRADE_SIZE = 25
MAX_TRADE_SIZE = 80
MAX_LOSSES_PER_WINDOW = 1
DD_HALT_THRESHOLD = 0.026
COOLDOWN_STEPS = 6
LAST_ENTRY_STEP = 260
GUARD_STEP = 284
LAST_WINDOW_STEP = 287


def _value(qty: int, price: int) -> int:
    return (qty * price) // QTY_PER_UNIT


def _after_fee(amount: int) -> int:
    return (amount * (BPS - FEE_BPS)) // BPS


def _median(vals: list[float]) -> float:
    s = sorted(vals)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return s[mid]
    return 0.5 * (s[mid - 1] + s[mid])


class AssetHistory:
    __slots__ = ("closes", "opens", "lrets", "ema12", "ema48")

    def __init__(self) -> None:
        self.closes: list[float] = []
        self.opens: list[float] = []
        self.lrets: list[float] = []
        self.ema12: float = 0.0
        self.ema48: float = 0.0

    def push(self, o_f: float, c_f: float) -> None:
        if not self.closes:
            lr = math.log(c_f / o_f) if o_f > 0.0 and c_f > 0.0 else 0.0
            self.ema12 = c_f
            self.ema48 = c_f
        else:
            prev = self.closes[-1]
            lr = math.log(c_f / prev) if prev > 0.0 and c_f > 0.0 else 0.0
            self.ema12 = (2.0 / 13.0) * c_f + (11.0 / 13.0) * self.ema12
            self.ema48 = (2.0 / 49.0) * c_f + (47.0 / 49.0) * self.ema48
        self.opens.append(o_f)
        self.closes.append(c_f)
        self.lrets.append(lr)

    def ret(self, lb: int) -> float:
        m = len(self.closes)
        if m == 0:
            return 0.0
        if m <= lb:
            return self.closes[-1] / self.opens[0] - 1.0
        return self.closes[-1] / self.closes[-1 - lb] - 1.0

    def dd_from_high(self, lb: int) -> float:
        if not self.closes:
            return 0.0
        hi = max(self.closes[-lb:])
        return self.closes[-1] / hi - 1.0 if hi > 0.0 else 0.0

    def rvol(self, lb: int) -> float:
        m = len(self.lrets)
        if m < 4:
            return 0.0030
        sl = self.lrets[-lb:]
        n = len(sl)
        mu = sum(sl) / n
        var = sum((x - mu) ** 2 for x in sl) / max(1, n - 1)
        return max(1e-5, math.sqrt(var))

    def er_signed(self, lb: int) -> float:
        m = len(self.closes)
        if m <= lb:
            return 0.0
        base = self.closes[-1 - lb]
        if base <= 0.0 or self.closes[-1] <= 0.0:
            return 0.0
        net = math.log(self.closes[-1] / base)
        tot = sum(abs(x) for x in self.lrets[-lb:]) + 1e-12
        return net / tot


class BtcLedgerBot:
    def __init__(self) -> None:
        self.btc: int = PBTC_PER_BTC
        self.qty: dict[str, int] = {}
        self.latest: dict[str, int] = {}
        # Pending orders: list of (asset, side, amount, decided_t, tag)
        self.pending: list[tuple[str, str, int, int, str]] = []
        self.peak_equity: int = PBTC_PER_BTC
        self.keep_num: int = 1
        self.keep_den: int = 1
        self.trades: int = 0
        self.loss_count: int = 0

        self.t0: int | None = None
        self.cur_t: int | None = None

        self.hist: dict[str, AssetHistory] = {}
        self.entry_price: dict[str, float] = {}
        self.entry_step: dict[str, int] = {}
        self.peak_price: dict[str, float] = {}
        self.mode_of: dict[str, str] = {}
        self.took_tp1: dict[str, bool] = {}
        self.last_exit_step: dict[str, int] = {}

    def _equity(self) -> int:
        eq = self.btc
        for a, q in self.qty.items():
            if q > 0:
                p = self.latest.get(a, 0)
                if p > 0:
                    eq += _value(q, p)
        return eq

    def _worst_dd(self) -> float:
        return (self.keep_den - self.keep_num) / self.keep_den if self.keep_den > 0 else 0.0

    def _max_buy_pct(self) -> int:
        eq = self._equity()
        if eq <= 0:
            return 0
        waiting = sum(p[2] for p in self.pending if p[1] == "buy")
        avail = max(0, self.btc - waiting)
        pct = min(100, (avail * 100) // eq)
        while pct >= 20 and (eq * pct) // 100 > avail:
            pct -= 1
        return pct if pct >= 20 else 0

    def _submit_buy(self, asset: str, target_pct: int, t: int, mode: str) -> dict:
        pct = min(target_pct, self._max_buy_pct())
        if pct < 20:
            return HOLD_DECISION
        want = (self._equity() * pct) // 100
        self.pending.append((asset, "buy", want, t, mode))
        return {"action": "buy", "pct": int(pct)}

    def _submit_sell(self, asset: str, pct: int, close_int: int, t: int, tag: str = "exit") -> dict:
        selling = sum(p[2] for p in self.pending if p[1] == "sell" and p[0] == asset)
        left = self.qty.get(asset, 0) - selling
        if left <= 0 or close_int <= 0:
            return HOLD_DECISION
        pct = max(20, min(100, int(pct)))
        want = (self._equity() * pct) // 100
        q = (want * QTY_PER_UNIT) // close_int
        if q <= 0:
            return HOLD_DECISION
        self.pending.append((asset, "sell", left if q >= left else q, t, tag))
        return {"action": "sell", "pct": int(pct)}

    def _advance_step(self, t: int) -> None:
        if self.cur_t is not None and t != self.cur_t:
            eq = self._equity()
            if eq > self.peak_equity:
                self.peak_equity = eq
            if eq * self.keep_den < self.keep_num * self.peak_equity:
                self.keep_num = eq
                self.keep_den = self.peak_equity
            # Retain only pending orders from immediately preceding step (others missed their candle)
            self.pending = [p for p in self.pending if p[3] + STEP_MS == t]
        self.cur_t = t

    def _fill_asset_pending(self, asset: str, open_int: int, close_f: float, t: int, step: int) -> None:
        if not self.pending:
            return
        remaining: list[tuple[str, str, int, int, str]] = []
        for p in self.pending:
            pa, side, amount, pt, tag = p
            if pa == asset and pt + STEP_MS == t:
                if side == "buy":
                    q = (_after_fee(amount) * QTY_PER_UNIT) // open_int
                    if q > 0:
                        prev_q = self.qty.get(pa, 0)
                        self.btc -= amount
                        self.qty[pa] = prev_q + q
                        self.trades += 1
                        if prev_q == 0:
                            self.entry_price[pa] = float(open_int)
                            self.entry_step[pa] = step
                            self.peak_price[pa] = close_f
                            self.mode_of[pa] = tag
                            self.took_tp1[pa] = False
                        else:
                            old_ep = self.entry_price.get(pa, float(open_int))
                            self.entry_price[pa] = (old_ep * prev_q + float(open_int) * q) / (prev_q + q)
                else:
                    proceeds = _after_fee(_value(amount, open_int))
                    self.btc += proceeds
                    new_q = max(0, self.qty.get(pa, 0) - amount)
                    self.qty[pa] = new_q
                    self.trades += 1
                    if new_q == 0:
                        old_ep = self.entry_price.get(pa, float(open_int))
                        if float(open_int) < old_ep * 0.996:
                            self.loss_count += 1
                        self.entry_price.pop(pa, None)
                        self.entry_step.pop(pa, None)
                        self.peak_price.pop(pa, None)
                        self.mode_of.pop(pa, None)
                        self.took_tp1.pop(pa, None)
                        self.last_exit_step[pa] = step
                    elif tag == "tp1":
                        self.took_tp1[pa] = True
            else:
                remaining.append(p)
        self.pending = remaining

    def decide_line(self, line: str) -> dict:
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD_DECISION
        if not isinstance(obj, dict):
            return HOLD_DECISION
        asset = obj.get("asset")
        t = obj.get("t")
        open_s = obj.get("open")
        close_s = obj.get("close")
        if not isinstance(asset, str) or type(t) is not int:
            return HOLD_DECISION
        if not (
            isinstance(open_s, str)
            and open_s.isascii()
            and open_s.isdigit()
            and len(open_s) <= 20
            and isinstance(close_s, str)
            and close_s.isascii()
            and close_s.isdigit()
            and len(close_s) <= 20
        ):
            return HOLD_DECISION

        open_int = int(open_s)
        close_int = int(close_s)
        if open_int <= 0 or close_int <= 0:
            return HOLD_DECISION

        if self.t0 is None:
            self.t0 = t
        step = max(0, (t - self.t0) // STEP_MS)

        self._advance_step(t)
        self.qty.setdefault(asset, 0)
        self.last_exit_step.setdefault(asset, -999)

        close_f = float(close_int)
        open_f = float(open_int)
        self._fill_asset_pending(asset, open_int, close_f, t, step)
        self.latest[asset] = close_int

        h = self.hist.get(asset)
        if h is None:
            h = AssetHistory()
            self.hist[asset] = h
        h.push(open_f, close_f)

        pos_qty = self.qty[asset]
        if pos_qty > 0:
            self.peak_price[asset] = max(self.peak_price.get(asset, close_f), close_f)

        # Final compliance guard: ensure >= 1 filled trade before window ends
        if step >= GUARD_STEP:
            if step < LAST_WINDOW_STEP and self.trades == 0 and not self.pending:
                if asset == "ETH" or step >= GUARD_STEP + 1:
                    return self._submit_buy(asset, 20, t, "guard")
            return HOLD_DECISION

        # Cross-asset synchronized metrics (strictly causal)
        peer_r24: list[float] = []
        peer_r48: list[float] = []
        for hx in self.hist.values():
            m = len(hx.closes)
            if m > 24:
                peer_r24.append(hx.ret(24))
            if m > 48:
                peer_r48.append(hx.ret(48))
        med_r24 = _median(peer_r24) if peer_r24 else 0.0
        min_r24 = min(peer_r24) if peer_r24 else 0.0
        med_r48 = _median(peer_r48) if peer_r48 else 0.0
        pos_b48 = sum(1 for x in peer_r48 if x > 0.008)

        eq = self._equity()
        eq_f = eq / PBTC_PER_BTC

        # Manage existing open position on this asset
        if pos_qty > 0:
            ep = self.entry_price.get(asset, open_f)
            pk = self.peak_price.get(asset, close_f)
            ret_e = close_f / ep - 1.0
            ret_pk = close_f / pk - 1.0
            held = step - self.entry_step.get(asset, step)
            mode = self.mode_of.get(asset, "dip")
            tp1_done = self.took_tp1.get(asset, False)

            if mode == "dip":
                stop_lvl = DIP_STOP_LOSS if not tp1_done else DIP_RUNNER_LOCK
                if ret_e <= stop_lvl:
                    return self._submit_sell(asset, 100, close_int, t)
                if not tp1_done:
                    if ret_e >= DIP_TP1:
                        wp = int(round(100.0 * _value(pos_qty, close_int) / max(1, eq)))
                        if wp <= 38:
                            return self._submit_sell(asset, 100, close_int, t, "exit")
                        return self._submit_sell(asset, max(20, wp // 2), close_int, t, "tp1")
                else:
                    if ret_e >= DIP_TP2 or ret_pk <= -DIP_RUNNER_TRAIL:
                        return self._submit_sell(asset, 100, close_int, t, "exit")
                if held >= DIP_MAX_HOLD and ret_e < 0.015:
                    return self._submit_sell(asset, 100, close_int, t, "exit")
            else:
                stop_lvl = MAC_STOP_LOSS if not tp1_done else MAC_RUNNER_LOCK
                if ret_e <= stop_lvl:
                    return self._submit_sell(asset, 100, close_int, t, "exit")
                if not tp1_done:
                    if ret_e >= MAC_TP1:
                        wp = int(round(100.0 * _value(pos_qty, close_int) / max(1, eq)))
                        if wp <= 38:
                            return self._submit_sell(asset, 100, close_int, t, "exit")
                        return self._submit_sell(asset, max(20, wp // 2), close_int, t, "tp1")
                    if held >= 16 and med_r24 < -0.010 and ret_e < 0.010:
                        return self._submit_sell(asset, 100, close_int, t, "exit")
                else:
                    if ret_e >= MAC_TP2 or ret_pk <= -MAC_RUNNER_TRAIL:
                        return self._submit_sell(asset, 100, close_int, t, "exit")
            return HOLD_DECISION

        # Global entry & risk gates
        if step > LAST_ENTRY_STEP:
            return HOLD_DECISION
        if step - self.last_exit_step[asset] < COOLDOWN_STEPS:
            return HOLD_DECISION
        if self.loss_count >= MAX_LOSSES_PER_WINDOW:
            return HOLD_DECISION
        if self._worst_dd() >= DD_HALT_THRESHOLD:
            return HOLD_DECISION
        # Wait if any position is open or any order (from prev or current step) is pending
        if any(q > 0 for q in self.qty.values()) or self.pending:
            return HOLD_DECISION

        hm = HOUSE_MONEY_BOOST if eq_f >= HOUSE_MONEY_EQ else 1.0
        bar_ret = close_f / open_f - 1.0
        m_bars = len(h.closes)

        # Engine 1: Volatility-Sized Dislocation Reversion
        if step >= DIP_LOOKBACK + 2 and m_bars >= DIP_LOOKBACK + 1:
            dd_val = h.dd_from_high(DIP_LOOKBACK)
            if (
                dd_val <= DIP_THRESHOLD
                and 0.0 < bar_ret <= DIP_BAR_MAX
                and med_r24 >= DIP_CRASH_24
                and (step < 50 or med_r48 >= DIP_CRASH_48)
            ):
                v24 = h.rvol(24)
                sz = int(round(DIP_BASE_SIZE * hm * (DIP_TARGET_VOL / max(0.0022, v24))))
                if eq_f < HOUSE_MONEY_EQ:
                    risk_cap_sz = int(round(100.0 * DIP_MAX_INIT_RISK / (abs(DIP_STOP_LOSS) + 0.006)))
                    sz = min(sz, risk_cap_sz)
                sz = max(MIN_TRADE_SIZE, min(MAX_TRADE_SIZE, sz))
                return self._submit_buy(asset, sz, t, "dip")

        # Engine 2: Broad 3-Asset Alt-Bull Wave
        if step >= 50 and m_bars >= 49 and len(peer_r48) >= 3:
            r48 = h.ret(48)
            er48 = h.er_signed(48)
            dd16 = h.dd_from_high(16)
            if (
                pos_b48 >= 3
                and med_r48 >= MAC_MED48_MIN
                and min_r24 >= MAC_MIN24_MIN
                and r48 >= MAC_R48_MIN
                and er48 >= MAC_ER48_MIN
                and h.ema12 > h.ema48
                and dd16 >= MAC_DD16_MIN
                and bar_ret > 0.0
            ):
                sz = int(round(MAC_BASE_SIZE * hm))
                sz = max(MIN_TRADE_SIZE, min(MAX_TRADE_SIZE, sz))
                return self._submit_buy(asset, sz, t, "macro")

        return HOLD_DECISION


def main() -> None:
    bot = BtcLedgerBot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        dec = bot.decide_line(line)
        out.write(json.dumps(dec, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
