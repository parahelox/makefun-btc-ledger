"""BTC Ledger bot: Scale-Adaptive Dislocation Reversion + Cross-Sectional Leader Breakout.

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
RT_FEE = 0.006
HOLD_DECISION = {"action": "hold"}

# Engine 1: Volatility-Adapted + Wick-Rejection Dislocation Reversion
DIP_LOOKBACK = 36
DIP_VOL_Z = 1.80
DIP_FLOOR = 0.035
DIP_CAP = 0.048
DIP_CPOS_MIN = 0.35
DIP_BAR_MAX = 0.022
DIP_CRASH_24 = -0.016
DIP_CRASH_48 = -0.020
DIP_BASE_SIZE = 65
DIP_TARGET_VOL = 0.0040
DIP_STOP_LOSS = 0.038
DIP_TP1 = 0.050
DIP_TP2 = 0.150
DIP_RUNNER_TRAIL = 0.024
DIP_RUNNER_LOCK = 0.006
DIP_MAX_HOLD = 96
DIP_STALE_GAIN = 0.015

# Engine 2: Cross-Sectional #1 Relative-Strength Leader Wave & 24h Donchian Breakout
MAC_MED48_MIN = 0.020
MAC_MIN24_MIN = 0.004
MAC_R48_MIN = 0.014
MAC_ER48_MIN = 0.35

DON_LOOKBACK = 96
DON_ABS_MIN = 0.035
DON_Z_MIN = 1.85
DON_ER_MIN = 0.30
DON_MED24_MIN = -0.006

LEAD_DD16_MIN = -0.012
LEAD_MAX_BAR_Z = 3.6
LEAD_BASE_SIZE = 72
LEAD_TARGET_VOL = 0.0045
LEAD_STOP_LOSS = 0.023
LEAD_TP1 = 0.055
LEAD_TP2 = 0.200
LEAD_RUNNER_TRAIL = 0.023
LEAD_RUNNER_LOCK = 0.0065

# Portfolio Drawdown-Budget & Scratch-Forgiving Risk Governor
HOUSE_MONEY_EQ = 1.015
HOUSE_MONEY_BOOST = 1.35
MAX_INIT_RISK = 0.022
MIN_TRADE_SIZE = 25
MAX_TRADE_SIZE = 88
MAX_REAL_LOSSES = 1
STRIKE_LOSS_THR = 0.015
DD_HALT_THRESHOLD = 0.026
COOLDOWN_STEPS = 6
LAST_ENTRY_STEP = 262

# Compliance Guard (Pigeonhole-safe across <=5 missing BTC + <=5 missing asset steps)
GUARD_START_STEP = 274
GUARD_PARALLEL_STEP = 276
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
    __slots__ = ("opens", "highs", "lows", "closes", "lrets", "ema12", "ema48")

    def __init__(self) -> None:
        self.opens: list[float] = []
        self.highs: list[float] = []
        self.lows: list[float] = []
        self.closes: list[float] = []
        self.lrets: list[float] = []
        self.ema12: float = 0.0
        self.ema48: float = 0.0

    def push(self, o_f: float, h_f: float, l_f: float, c_f: float) -> None:
        if not self.closes:
            lr = math.log(c_f / o_f) if o_f > 0.0 and c_f > 0.0 else 0.0
            self.ema12 = c_f
            self.ema48 = c_f
        else:
            prev = self.closes[-1]
            lr = math.log(c_f / prev) if prev > 0.0 and c_f > 0.0 else 0.0
            self.ema12 += (2.0 / 13.0) * (c_f - self.ema12)
            self.ema48 += (2.0 / 49.0) * (c_f - self.ema48)
        self.opens.append(o_f)
        self.highs.append(h_f)
        self.lows.append(l_f)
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

    def sigma(self, lb: int = 24) -> float:
        sl = self.lrets[-lb:]
        n = len(sl)
        if n < 4:
            return 0.0030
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
        self.pending: list[tuple[str, str, int, int, str]] = []
        self.peak_equity: int = PBTC_PER_BTC
        self.keep_num: int = 1
        self.keep_den: int = 1
        self.trades: int = 0
        self.real_losses: int = 0

        self.t0: int | None = None
        self.cur_t: int | None = None
        self.step_lines: int = 0
        self.saw_missing: bool = False

        self.hist: dict[str, AssetHistory] = {}
        self.pos: dict[str, dict] = {}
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

    def _cur_dd(self) -> float:
        eq = self._equity()
        return max(0.0, (self.peak_equity - eq) / self.peak_equity) if self.peak_equity > 0 else 0.0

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
        pct = min(int(target_pct), self._max_buy_pct())
        if pct < 20:
            return HOLD_DECISION
        want = (self._equity() * pct) // 100
        self.pending.append((asset, "buy", want, t, mode))
        return {"action": "buy", "pct": pct}

    def _submit_sell(self, asset: str, pct: int, t: int, tag: str = "exit") -> dict:
        close_int = self.latest.get(asset, 0)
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
        return {"action": "sell", "pct": pct}

    def _advance_step(self, t: int) -> None:
        if self.cur_t is not None and t != self.cur_t:
            if self.step_lines < 3 or t != self.cur_t + STEP_MS:
                self.saw_missing = True
            self.step_lines = 0
            eq = self._equity()
            if eq > self.peak_equity:
                self.peak_equity = eq
            if eq * self.keep_den < self.keep_num * self.peak_equity:
                self.keep_num = eq
                self.keep_den = self.peak_equity
            self.pending = [p for p in self.pending if p[3] + STEP_MS == t]
        self.cur_t = t
        self.step_lines += 1

    def _fill_asset_pending(self, asset: str, open_int: int, close_f: float, t: int, step: int) -> None:
        if not self.pending:
            return
        remaining: list[tuple[str, str, int, int, str]] = []
        for p in self.pending:
            pa, side, amount, pt, tag = p
            if pa != asset or pt + STEP_MS != t:
                remaining.append(p)
                continue
            if side == "buy":
                q = (_after_fee(amount) * QTY_PER_UNIT) // open_int
                if q > 0:
                    prev_q = self.qty.get(pa, 0)
                    self.btc -= amount
                    self.qty[pa] = prev_q + q
                    self.trades += 1
                    if prev_q == 0:
                        self.pos[pa] = {
                            "ep": float(open_int),
                            "step": step,
                            "pk": max(float(open_int), close_f),
                            "mode": tag,
                            "tp1": False,
                        }
                    else:
                        ps = self.pos[pa]
                        ps["ep"] = (ps["ep"] * prev_q + float(open_int) * q) / (prev_q + q)
            else:
                proceeds = _after_fee(_value(amount, open_int))
                self.btc += proceeds
                new_q = max(0, self.qty.get(pa, 0) - amount)
                self.qty[pa] = new_q
                self.trades += 1
                ps = self.pos.get(pa)
                if new_q == 0:
                    if ps is not None and float(open_int) < ps["ep"] * (1.0 - STRIKE_LOSS_THR):
                        self.real_losses += 1
                    self.pos.pop(pa, None)
                    self.last_exit_step[pa] = step
                elif tag == "tp1" and ps is not None:
                    ps["tp1"] = True
        self.pending = remaining

    def _sig_dip(self, asset: str) -> float | None:
        h = self.hist.get(asset)
        if h is None or len(h.closes) < DIP_LOOKBACK + 1:
            return None
        dd_val = h.dd_from_high(DIP_LOOKBACK)
        sig72 = h.sigma(72)
        thr = -min(DIP_CAP, max(DIP_FLOOR, DIP_VOL_Z * sig72 * math.sqrt(DIP_LOOKBACK)))
        if dd_val > thr:
            return None
        o_f, h_f, l_f, c_f = h.opens[-1], h.highs[-1], h.lows[-1], h.closes[-1]
        bar_ret = c_f / o_f - 1.0
        if not (0.0 < bar_ret <= DIP_BAR_MAX):
            return None
        if h_f > l_f and (c_f - l_f) / (h_f - l_f) < DIP_CPOS_MIN:
            return None
        return -dd_val / (sig72 * math.sqrt(DIP_LOOKBACK))

    def _size_inv_vol(self, base_sz: float, target_vol: float, stop_loss: float, h: AssetHistory, eq_f: float) -> int:
        hm = HOUSE_MONEY_BOOST if eq_f >= HOUSE_MONEY_EQ else 1.0
        v24 = h.sigma(24)
        sz = base_sz * hm * (target_vol / max(0.0022, v24))
        if eq_f < HOUSE_MONEY_EQ:
            eff_stop = max(stop_loss, 2.8 * v24)
            room = max(0.0, DD_HALT_THRESHOLD + 0.006 - max(self._worst_dd(), self._cur_dd()))
            risk_budget = min(MAX_INIT_RISK, room)
            sz = min(sz, 100.0 * risk_budget / (eff_stop + RT_FEE))
        return int(round(max(MIN_TRADE_SIZE, min(MAX_TRADE_SIZE, sz))))

    def _manage_open(self, asset: str, ps: dict, pos_qty: int, med24: float, step: int, t: int) -> dict:
        h = self.hist[asset]
        c_f = h.closes[-1]
        mode = ps["mode"]
        if mode == "guard":
            if step - ps["step"] >= 1:
                return self._submit_sell(asset, 100, t, "guard_close")
            return HOLD_DECISION

        gain = c_f / ps["ep"] - 1.0
        from_pk = c_f / ps["pk"] - 1.0
        held = step - ps["step"]
        tp1_done = ps["tp1"]

        if mode == "dip":
            stop_lvl = -DIP_STOP_LOSS if not tp1_done else DIP_RUNNER_LOCK
            if gain <= stop_lvl:
                return self._submit_sell(asset, 100, t, "stop")
            if not tp1_done:
                if gain >= DIP_TP1:
                    eq = self._equity()
                    wp = int(round(100.0 * _value(pos_qty, self.latest[asset]) / max(1, eq)))
                    if wp <= 38:
                        return self._submit_sell(asset, 100, t, "tp1")
                    return self._submit_sell(asset, max(20, wp // 2), t, "tp1")
            else:
                if gain >= DIP_TP2 or from_pk <= -DIP_RUNNER_TRAIL:
                    return self._submit_sell(asset, 100, t, "runner")
            if held >= DIP_MAX_HOLD and gain < DIP_STALE_GAIN:
                return self._submit_sell(asset, 100, t, "stale")
        else:
            stop_lvl = -LEAD_STOP_LOSS if not tp1_done else LEAD_RUNNER_LOCK
            if gain <= stop_lvl:
                return self._submit_sell(asset, 100, t, "stop")
            if not tp1_done:
                if gain >= LEAD_TP1:
                    eq = self._equity()
                    wp = int(round(100.0 * _value(pos_qty, self.latest[asset]) / max(1, eq)))
                    if wp <= 38:
                        return self._submit_sell(asset, 100, t, "tp1")
                    return self._submit_sell(asset, max(20, wp // 2), t, "tp1")
                if held >= 16 and med24 < -0.010 and gain < 0.010:
                    return self._submit_sell(asset, 100, t, "macro_fail")
                if held >= 12 and h.ema12 < h.ema48 and gain < 0.008:
                    return self._submit_sell(asset, 100, t, "ema_fail")
            else:
                if gain >= LEAD_TP2 or from_pk <= -LEAD_RUNNER_TRAIL:
                    return self._submit_sell(asset, 100, t, "runner")

        return HOLD_DECISION

    def decide_line(self, line: str) -> dict:
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD_DECISION
        if not isinstance(obj, dict):
            return HOLD_DECISION
        asset = obj.get("asset")
        t = obj.get("t")
        if not isinstance(asset, str) or type(t) is not int:
            return HOLD_DECISION

        vals: list[int] = []
        for key in ("open", "high", "low", "close"):
            s = obj.get(key)
            if not (isinstance(s, str) and s.isascii() and s.isdigit() and len(s) <= 24):
                return HOLD_DECISION
            vals.append(int(s))
        open_int, high_int, low_int, close_int = vals
        if open_int <= 0 or close_int <= 0:
            return HOLD_DECISION
        high_int = max(high_int, open_int, close_int)
        low_int = min(low_int, open_int, close_int) if low_int > 0 else min(open_int, close_int)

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
        h.push(open_f, float(high_int), float(low_int), close_f)

        pos_qty = self.qty[asset]
        ps = self.pos.get(asset)
        if pos_qty > 0 and ps is not None and close_f > ps["pk"]:
            ps["pk"] = close_f

        # Final compliance guard: 1-bar 20% round-trip ONLY when 0 alpha trades occurred
        if step >= GUARD_START_STEP:
            if pos_qty > 0 and ps is not None and ps["mode"] == "guard":
                if not any(p[0] == asset for p in self.pending) and step < LAST_WINDOW_STEP:
                    return self._submit_sell(asset, 100, t, "guard_close")
                return HOLD_DECISION
            if self.trades == 0:
                if step < LAST_WINDOW_STEP:
                    if step >= GUARD_PARALLEL_STEP:
                        if not any(p[0] == asset for p in self.pending):
                            return self._submit_buy(asset, 20, t, "guard")
                    elif not self.pending and (asset == "ETH" or step >= GUARD_START_STEP + 1):
                        return self._submit_buy(asset, 20, t, "guard")
                return HOLD_DECISION
        if step >= LAST_WINDOW_STEP:
            return HOLD_DECISION

        peers24 = [hx.ret(24) for hx in self.hist.values() if len(hx.closes) > 24]
        peers48 = [hx.ret(48) for hx in self.hist.values() if len(hx.closes) > 48]
        med24 = _median(peers24) if peers24 else 0.0
        med48 = _median(peers48) if peers48 else 0.0

        if pos_qty > 0 and ps is not None:
            if any(p[0] == asset for p in self.pending):
                return HOLD_DECISION
            return self._manage_open(asset, ps, pos_qty, med24, step, t)

        if step > LAST_ENTRY_STEP or step - self.last_exit_step[asset] < COOLDOWN_STEPS:
            return HOLD_DECISION
        if self.real_losses >= MAX_REAL_LOSSES or self._worst_dd() >= DD_HALT_THRESHOLD:
            return HOLD_DECISION
        if any(q > 0 for q in self.qty.values()) or self.pending:
            return HOLD_DECISION

        eq_f = self._equity() / PBTC_PER_BTC
        bar_ret = close_f / open_f - 1.0
        m_bars = len(h.closes)

        # Engine 1: Volatility-Adapted + Wick-Rejection Dislocation Reversion
        if step >= DIP_LOOKBACK + 2 and m_bars >= DIP_LOOKBACK + 1:
            if med24 >= DIP_CRASH_24 and (step < 50 or med48 >= DIP_CRASH_48):
                s_dip = self._sig_dip(asset)
                if s_dip is not None:
                    if any((self._sig_dip(b) or 0.0) > s_dip for b in self.hist if b != asset):
                        return HOLD_DECISION
                    sz = self._size_inv_vol(DIP_BASE_SIZE, DIP_TARGET_VOL, DIP_STOP_LOSS, h, eq_f)
                    return self._submit_buy(asset, sz, t, "dip")

        # Engine 2: Cross-Sectional #1 Leader Broad Wave & 24h Donchian Breakout
        if step >= 50 and m_bars >= 49:
            sig72 = h.sigma(72)
            if bar_ret > 0.0 and bar_ret / sig72 <= LEAD_MAX_BAR_Z and h.ema12 > h.ema48 and h.dd_from_high(16) >= LEAD_DD16_MIN:
                r48 = h.ret(48)
                other_r48 = [hx.ret(48) for b, hx in self.hist.items() if b != asset and len(hx.closes) > 48]
                is_top1_48 = (not other_r48) or (r48 >= max(other_r48) - 0.001)

                fire_mac = (
                    len(peers48) >= 3
                    and sum(1 for x in peers48 if x > 0.008) >= 3
                    and med48 >= MAC_MED48_MIN
                    and min(peers24) >= MAC_MIN24_MIN
                    and r48 >= MAC_R48_MIN
                    and h.er_signed(48) >= MAC_ER48_MIN
                    and is_top1_48
                )

                fire_don = False
                if m_bars >= DON_LOOKBACK + 1 and med24 >= DON_MED24_MIN:
                    r_don = h.ret(DON_LOOKBACK)
                    z_don = math.log(1.0 + max(-0.5, r_don)) / (sig72 * math.sqrt(DON_LOOKBACK))
                    other_rd = [hx.ret(DON_LOOKBACK) for b, hx in self.hist.items() if b != asset and len(hx.closes) > DON_LOOKBACK]
                    is_top1_don = (not other_rd) or (r_don >= max(other_rd))
                    fire_don = (
                        r_don >= DON_ABS_MIN
                        and z_don >= DON_Z_MIN
                        and h.er_signed(DON_LOOKBACK) >= DON_ER_MIN
                        and close_f >= max(h.closes[-1 - DON_LOOKBACK : -1])
                        and is_top1_don
                    )

                if fire_mac or fire_don:
                    sz = self._size_inv_vol(LEAD_BASE_SIZE, LEAD_TARGET_VOL, LEAD_STOP_LOSS, h, eq_f)
                    return self._submit_buy(asset, sz, t, "lead")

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
