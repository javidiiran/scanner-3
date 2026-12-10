# Scanner 4 — production contract

## Market universe and four baskets

Scanner 4 scans Kraken Futures and Kraken Spot. No orders are placed.

1. **Basket 1 — Futures ADX+ER:** the 20 highest-ranked Futures underlyings by the daily combined ADX+ER score.
2. **Basket 2 — Spot ADX+ER:** the 20 highest-ranked Spot underlyings, excluding every underlying already present in Basket 1. The two ranked baskets must not overlap.
3. **Basket 3 — Futures price movers:** the 10 strongest positive and 10 strongest negative rolling-24-hour Futures price changes. Calculate close-to-close change from 25 consecutive closed 1h candles. This basket may overlap Baskets 1, 2, and 4.
4. **Basket 4 — Futures volume growth:** the 10 Futures underlyings with the largest positive percentage growth in traded volume, comparing the latest 24 consecutive closed 1h candles with the preceding 24 closed 1h candles. Reject gaps, invalid volume, and zero prior volume. This basket may overlap the other baskets.

All four baskets are rebuilt on the exact UTC hour. Daily ADX+ER ranks are refreshed once per UTC day; rolling 24h price and volume metrics are refreshed on each hourly rebuild. Basket 3 does not require an ADX+ER score. A member removed from a basket through Telegram is excluded from that membership until the next hourly rebuild; replacement must come from the same basket and, for Basket 3, the same gain/loss side.

BTC and XAUT are always scanned. If either underlying already appears in a basket, it is not scanned again under a separate always-watch membership. Basket 1 and Basket 2 are asset-unique against each other; Basket 3 and Basket 4 may overlap any basket.

## Direction and MACD slope definition

Every member of all four baskets is evaluated for **both BUY and SELL**. Daily direction is derived from the latest three valid closed daily candles and is report context only; it is not a gate that blocks either direction.

All signal calculations use closed candles. The slope reference is the LazyBear Impulse MACD histogram (MD bars), not the MD/Signal crossover and not the relative position of MD versus Signal:

- Calculate the LazyBear MD histogram using SMMA(high/low, 34), ZLEMA(HLC3, 34), and the published neutral value of zero while ZLEMA remains inside the SMMA band.
- Treat each MD histogram bar value as its endpoint. Connect consecutive bar endpoints to form the slope line.
- Positive slope means the latest MD endpoint is higher than the preceding endpoint; negative slope means it is lower. A flat slope is neither BUY nor SELL.
- A slope turn toward BUY means the latest slope becomes positive after a non-positive slope; toward SELL means it becomes negative after a non-negative slope.
- The same endpoint-line definition is used on 4h, 1h, 30m, 15m, 5m, and 1m.

## Three motors

The 4h timeframe is **never a trigger**. It is only a direction-alignment filter.

- **Motor 1:** fresh 1h histogram-slope turn is the initial trigger; the 4h histogram slope must already align with the candidate direction.
- **Motor 2:** fresh 30m histogram-slope turn is the initial trigger; both 1h and 4h slopes must align.
- **Motor 3:** fresh 15m histogram-slope turn is the initial trigger; 30m, 1h, and 4h slopes must align.

The three motors differ only in their initial trigger and its required higher-timeframe alignment. Once triggered, all three use the exact same downstream sequence.

### Four-closed-candle trigger window

A trigger is not limited to the newest candle. On every scan, each motor replays its closed trigger-timeframe candles and admits any fresh slope-turn event whose trigger candle has closed and whose four-interval validity window has not expired:

- Motor 1: 1h trigger; up to four additional 1h intervals (maximum four hours from trigger close).
- Motor 2: 30m trigger; up to four additional 30m intervals (maximum two hours from trigger close).
- Motor 3: 15m trigger; up to four additional 15m intervals (maximum one hour from trigger close).

Each symbol/motor/direction has its own persistent waiting candidate. During that window, the required higher-timeframe slope alignment and the 15m SMC Order Block price breakout are evaluated independently. Either condition may occur first; once observed on closed candles, that pass is retained. The candidate advances to the shared 5m entry stage only after both have completed before the four-interval deadline. Otherwise it expires. BUY and SELL states are independent, and the same symbol may be active in more than one motor.

## Shared sequential confirmation path

1. **15m SMC Internal Order Block confirmation:** after the motor trigger candle has closed, inspect only the newest active, confirmed **Internal** Order Block produced by the LuxAlgo SMC builder. Its bias/color must match the candidate direction (bullish for BUY, bearish for SELL). Use the latest closed 15m candle only: BUY is confirmed when its close is on or above the box's upper edge; SELL is confirmed when its close is on or below the box's lower edge. Equality at the edge counts. Do not fall back to an older internal box, do not use Swing Order Blocks for this gate, and do not accept an unconfirmed/inactive box. The candle must be closed before evaluation. The confirmation can be recognized only inside the candidate's existing four-trigger-candle window. **There is no separate 15m MACD-slope confirmation at this stage.** For Motor 3, the 15m MACD slope has already served as its initial trigger.
2. **5m entry stage:** only after the 15m SMC price breakout, wait for a fresh closed 5m candle where the histogram-endpoint slope changes into the signal direction (the preceding 5m slope must not already be in that direction). This alignment must occur within 30 minutes of the 15m SMC breakout close. If it does not, expire that candidate.
3. **1m:** after 5m confirmation, wait without a time limit for the first closed 1m candle where the histogram-endpoint slope changes toward the signal direction. The slope may turn toward the signal even if the MD value is above or below zero. This is the final stage and emits the signal immediately.
4. No completed stage is revisited. After the candidate advances, earlier alignment, 15m, and SMC gates are not rechecked.

The SMC implementation retains the LuxAlgo internal and swing Order Block construction used by Scanner 3: internal length 5, swing length 50, ATR length 200, volatility parsing, close-based structure breaks, and high/low mitigation. When several eligible boxes exist, an older box that broke on an earlier candle must not hide a different eligible box whose valid breakout is on the latest closed candle.

## Duplicate control and signal records

A one-hour cooldown applies to the same underlying symbol, motor, and direction, regardless of basket membership. BUY and SELL candidate states remain independent. A symbol appearing in multiple baskets is evaluated by the same motor state, not independent copies of that motor.

Every final signal records:
- symbol, BUY/SELL, basket provenance, and motor;
- trigger candle time and trigger close time;
- 15m SMC breakout close time and Order Block bounds/type;
- 5m confirmation close time;
- final 1m confirmation close time and the close price of that exact 1m candle.

Signal history and a pending-delivery queue are persisted before Telegram delivery. If Telegram delivery fails, the undelivered signal report remains queued and is retried on the next scan cycle. Daily signal history resets at Tehran midnight. No raw OHLC candle archive or research dataset is written to GitHub; the persisted state contains basket metrics, pending candidate state, per-symbol/motor/direction cooldowns, signal history, and any undelivered signal report only.

## Telegram and runtime

- The continuous runner scans every 60 seconds during a 350-minute GitHub Actions session.
- The live workflow is scheduled every six hours and can also be started manually. Concurrency must not cancel the active Scanner 4 run; old-run cleanup must never cancel the current run.
- START/STOP, manual report, basket list, basket-member removal, and daily-signal clear controls remain available.
- Automatic reports identify all three motors and all four baskets, show signal price/time and stage timestamps, and retain report-only Technical Ratings and Impulse MACD status circles.
- Manual reports show per-motor/per-filter rejection counts separately, current BTC/XAUT status, and today's signals with issue price/time, current price, basket, and motor.
- Indicator report rows are informational only; they are not signal gates.
- Scanner 4 does not execute trades and does not run a historical backtest as part of its live workflow.

## Code boundaries and validation

- `scanner4_engine.py`: histogram-endpoint slope, daily direction helper, LuxAlgo SMC Order Block lifecycle, and the shared three-motor state machine.
- `scanner4_runner.py`: Kraken market access through the existing market adapter, four basket selection, persistent state, per-motor cooldown, diagnostics, and Telegram reporting.
- `scanner4_continuous.py`: 350-minute live session and Telegram control polling.
- `scanner.py` is imported for Kraken transport, candle utilities, ADX/ER, and report/chart helpers only; Scanner 4 does not invoke Scanner 3's signal engines or entry point.
- `.github/workflows/scanner4-validation.yml` compiles the modules and runs deterministic engine, basket/runner, and continuous-control tests.
- `.github/workflows/scanner4-continuous.yml` is the only live Scanner 4 workflow and persists `state.json` and `scan_control.json`.
- Passing CI proves syntax and deterministic self-tests. It does not by itself prove that Telegram secrets are configured, Kraken data is available for every symbol, or that a live market has completed the full signal sequence.
