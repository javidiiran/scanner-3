# Scanner 4 — implementation contract

Scanner 4 is built independently on the \`scanner4-build\` branch of
\`javidiiran/scanner-3\`. The current \`main\` branch and Scanner 3 production
workflow remain untouched until Scanner 4 has passed live validation and a
controlled replacement is explicitly approved.

## Market baskets

1. Build the 20-member Kraken Futures basket first, ranked by daily ADX+ER.
2. Build the 20-member Kraken Spot basket second, skipping every underlying
   asset already selected for Futures and continuing down the Spot ranking
   until 20 unique Spot assets have been selected.
3. The scanner universe is exactly those selected basket members (up to 40
   where Kraken has enough valid daily data). No BTC/XAUT symbol is force-added.
4. Daily strength score matches the existing Scanner 3 daily ranking formula:
   \`(clamp(ADX_1d, 0, 100) + 100 * clamp(ER_1d, 0, 1)) / 2\`.
   ER is Kaufman's 14-change efficiency ratio over contiguous closed daily
   candles. Assets are ranked uniquely within each market; ties use asset key
   then symbol for deterministic order.
5. Basket membership is rebuilt on each exact UTC hour. Daily ADX/ER metrics
   are refreshed once per UTC day and cached between daily closes; newly
   listed/missing symbols are calculated when encountered. A member removed
   by a Telegram delete control is excluded from scanning until the next
   hourly basket rebuild.
6. Each basket report lists weekly, daily, and hourly percentage change,
   daily direction label, ADX/ER score and market-local rank. The weekly
   movement circle is shown before each symbol.

## Direction label

- Display weekly, daily, and hourly percentage changes alongside each symbol.
- The allowed signal direction is determined by the colors of the latest
  three CLOSED daily candles: at least two green candles => BUY; at least two
  red candles => SELL. If neither side has a majority (including doji
  combinations), there is no allowed direction.
- No signal may be emitted against the allowed direction.
- A change in the allowed daily direction invalidates an opposite pending
  candidate, including a candidate in Stage 2.

## Signal state machine

All slope and candle tests use CLOSED candles. No minimum slope magnitude is
imposed: any non-zero slope reversal toward the allowed direction is eligible.

1. **4h trigger** — A fresh change in the Impulse MACD main line (MD) slope
   toward the allowed daily direction starts Stage 1. No MD/Signal crossover
   is used.
2. **1h confirmation** — The first fresh 1h MD slope change confirmed by a
   1h candle that CLOSED after the 4h trigger is required.
3. **15m + 5m + SMC gate** — Latest closed 15m and 5m MD slopes must both point
   in the allowed direction on the same scan evaluation. A direction-aligned
   LuxAlgo SMC Order Block must be formed after the confirming 1h candle has
   CLOSED. The latest closed 15m price candle itself must close through the OB
   in the signal direction. Any later re-entry invalidates the breakout.
4. **Stage 2** — After the 1h + 15m + 5m + SMC gate passes, wait without a time
   limit for the first fresh 1m MD slope change toward the same direction.
   Closed 1m candles after Stage 2 starts are replayed so a turn is not lost
   while the other basket symbols are being scanned. That event emits the
   signal; earlier filters are not re-evaluated.
5. Stage 1 expires four hours after the 4h trigger in either Stage-1 waiting
   state. A consumed 4h candle cannot arm another candidate.

The LuxAlgo OB builder is ported from Scanner 3 / Scanner 10.3, retaining
internal length 5, swing length 50, ATR length 200, ATR volatility parsing,
close-based structure breaks, and high/low mitigation.

## Runtime and reporting

- \`scanner4_engine.py\`: independent Impulse MACD MD calculation, daily
  direction helper, SMC OB logic and candidate state machine.
- \`scanner4_runner.py\`: Kraken Futures/Spot adapters, daily ADX/ER basket
  selection, cached candle fetches, persistent candidate/signal state,
  automatic and manual report generation, chart delivery and basket deletion.
  It imports Scanner 3's market transport/report indicator helpers only; it
  does not call or import Scanner 3's signal engine.
- \`scanner4_continuous.py\`: 350-minute GitHub Actions session, 1-minute scan
  cadence, Telegram START/STOP/MANUAL REPORT/clear controls and per-member
  basket removal controls.
- Automated reports include six-timeframe Technical Ratings and Impulse MACD
  status for each signal (5m, 15m, 30m, 1h, 4h, 1d). Manual reports omit those
  six-timeframe details and instead show all today's signals with issue price,
  current price, adverse-direction marker, and last-cycle filter counts.
- Daily signal history resets at Tehran midnight. Every confirmed signal is
  persisted with its issue timestamp and price before report delivery.
- Report text and controls are sent before supplemental signal charts.

## Validation and activation

- \`.github/workflows/scanner4-validation.yml\` compiles all Scanner 4 modules
  and runs engine, basket-selection, and Telegram-control self-tests.
- \`.github/workflows/scanner4-continuous.yml\` is the separate scheduled and
  manually triggerable live scanner action. It persists \`state.json\` and
  \`scan_control.json\` on the Scanner 4 branch.
- CI passing proves syntax and deterministic self-tests only. It does not
  prove that Telegram secrets are present, that Kraken returns all required
  history for every selected market, or that a live market has already
  produced the full multi-timeframe setup.
- Scanner 3's legacy Python source remains as a rollback/reference layer only;
  its old continuous workflow is no longer active.
