# Strategy: Volatility-Sized Dislocation Reversion & Broad Alt-Bull Wave

## 1. Objective & Microstructure Physics

The competition scores each entry over a 72-hour window (288 fifteen-minute candles of `ETH`, `SOL`, and `RAY` quoted in `BTC`) by:

$$\text{Score} = \left\lfloor F \times (1 - D) \right\rfloor \text{ pBTC}$$

where $F$ is final BTC equity after closing positions (0.3% fee per side, 0.6% round-trip) and $D = \max_t (\text{peak}_t - e_t) / \text{peak}_t$ is the worst peak-to-trough equity drawdown.

Two structural properties govern optimal design under this metric:

1. **Asymmetric Drawdown Penalty (2x Loss Cost):** Because $D$ is an irreversible supremum ratchet, a losing trade starting near an equity peak reduces both $F$ and $(1 - D)$, costing roughly **2x its percentage loss** in final score. Meanwhile, a wide trailing stop of width $T$ mechanically injects at least $T + 0.3\%$ peak-to-trough drawdown into winning trades.
2. **High Fee Hurdle vs 15-Minute Noise:** A 60 bps round-trip fee exceeds typical 15-minute volatility (25–46 bps), making high-frequency trading strongly negative-EV. Positive after-fee edge concentrates in multi-hour structural dislocations and synchronized cross-asset regime shifts.

## 2. Architecture (`main.py`)

`main.py` runs strictly on the Python 3.13 standard library (`json`, `math`, `sys`) with zero randomness and an **exact integer shadow ledger** mirroring the exchange's `BigInt` accounting (`pBTC`, `10^-12` quantities, exact 30 bps floor fees, next-open fills, missing-candle expiry, and exact worst-drawdown tracking).

### Engine 1: Volatility-Sized Dislocation Reversion (`dip`)
- **Entry:** Triggers when an asset has pulled back at least `-3.5%` from its 36-bar (9-hour) closing high (`dd36 <= -0.035`) and prints a confirmed stabilization/bounce candle (`0 < (close - open) / open <= +2.2%`), while **cross-asset crash guards** confirm the market is not in a synchronized altcoin waterfall (`median 6h return >= -1.6%` and `median 12h return >= -2.0%`).
- **Inverse-Volatility Risk-Parity Sizing:** Scales allocation inversely with realized 24-bar log-return volatility (`base 65% * 0.0040 / max(0.0022, v24)`), shrinking exposure on high-volatility `RAY` dislocations while giving cleaner `ETH`/`SOL` reversals appropriate weight. Before establishing a profit cushion (`equity < 1.015 BTC`), initial position size is strictly capped so a single stop-out risks at most `2.2%` of portfolio equity. Once equity reaches `>= 1.015 BTC` ("house money"), allocation scales by `1.35x` (capped at `80%`).
- **Sell-Into-Strength Partial Exit:** Hard stop at `-3.8%`. At `+5.0%` profit (`TP1`), banks half the position into strength (avoiding wide trailing-stop drawdown on the banked leg) and raises the remaining runner's stop to `+0.6%` profit lock, trailing the runner `-2.4%` from peak (hard cap `+15.0%`, stale exit after 96 bars if gain `< +1.5%`).

### Engine 2: Broad 3-Asset Alt-Bull Wave (`macro`)
- **Entry:** Captures broad BTC-dominance breakdowns / alt-season waves where no prior deep dip occurred. Requires **all three assets** (`ETH`, `SOL`, `RAY`) to confirm a positive 12-hour trend (`pos_b48 == 3`, `median 12h return >= +2.0%`, `min 6h return >= +0.4%`) alongside clean directional efficiency (`r48 >= +1.2%`, signed Efficiency Ratio `er48 >= 0.35`, `EMA12 > EMA48`, shallow pullback `dd16 >= -1.2%`, and a positive bar).
- **Sizing & Exit:** Allocates `55%` (up to `75%` with house-money cushion), with a `-2.2%` stop-loss, partial profit-taking at `+5.5%` (moving stop to `+0.6%`, runner trail `-2.2%`, hard cap `+18.0%`), and a macro-failure exit if broad 6h median momentum reverses below `-1.0%`.

### Portfolio Drawdown Governor & Compliance Guard
- **Single-Position Focus & Circuit Breakers:** Holds at most 1 active position at a time, enforces a 6-bar post-exit cooldown per asset, halts new entries after 1 stop-out loss in the 72-hour window (`MAX_LOSSES_PER_WINDOW = 1`) or if worst drawdown reaches `2.6%`, and stops opening speculative entries after step `260`.
- **Missing-Candle Safety:** Pending state mutations (`mode_of`, `took_tp1`) commit only upon verified next-open fill, and no new entry opens while any prior-step order awaits fill confirmation—yielding zero avoidable order rejections.
- **Minimum-Trade Compliance Guard:** On flat or monotonic bear windows where neither alpha engine fires (`trades == 0`), executes a minimal `20%` buy at step `284` (`ETH` preferred, any available asset at step `285–286` as missing-candle fallback), guaranteeing `trades >= 1` prize eligibility with minimal exposure (~`0.12%` fee impact).

## 3. Anti-Overfitting & Out-of-Sample Validation

All design and parameter choices were developed strictly on **120 days of historical 15-minute Binance USD candles** (`BTCUSDT`, `ETHUSDT`, `SOLUSDT`, `RAYUSDT`, quoted via exact `btcQuotedCandle` math; 38 disjoint / 113 rolling 72h windows) before unsealing completely untouched out-of-sample test sets:

- **Blind OOS Validation (Oct–Nov 2026, 20 disjoint 72h windows, negative `-0.28%` average alt drift):** Mean score `0.99088`, mean worst drawdown `1.39%`, `20%` of windows `> 1.000`, `alt_bull = 1.0379`, `alt_bear = 0.9721`, `0` rejected orders.
- **Blind Weekend OOS (9 exact Fri 12:00Z → Mon 12:00Z windows matching the Final schedule, `-0.95%` average alt drift):** Mean score `0.98643`, mean drawdown `1.39%`, `22%` `> 1.000`.
- **Real Solana DEX Pools (GeckoTerminal, 4 rolling 72h windows):** Mean score `1.00584`.
- **Untouched Practice Window (`kit_dev`, Dec 1–4 2026):** Score `1.02213` (`1,022,130,000,000+ pBTC`, Final BTC `1.03613`, worst drawdown `1.35%`, `4` trades, `0` rejected).
- **Stress & Plateau Tests:** Perturbing every parameter by `±15–30%` maintained stable OOS performance (`0.987–0.993` VAL mean); 10-seed Solana DEX noise Monte Carlo (`±5 bp` open/close, `±15 bp` H/L) averaged `0.99081`; 10-seed missing-candle stress tests (up to 5 drops/asset + end-of-window ETH dropouts) maintained `100%` `trades >= 1` compliance and `0.99066` mean score.
