# Scanner 4 — implementation contract

Scanner 4 is built independently on the \`scanner4-build\` branch of
\`javidiiran/scanner-3\`. The current \`main\` branch and Scanner 3 production
workflow remain untouched until Scanner 4 has passed live validation and a
controlled replacement is explicitly approved.

## Market baskets

1. **Basket 1:** the 20 highest-ranked Kraken Futures assets by daily ADX+ER.
2. **Basket 2:** the 20 highest-ranked Kraken Spot assets by daily ADX+ER,
   excluding every underlying asset already present in Basket 1. Continue down
   the Spot ranking until 20 distinct non-overlapping assets are selected.
3. **Basket 3:** the 10 largest positive rolling-24h percentage price movers
   and the 10 largest negative rolling-24h percentage price movers on Kraken
   Futures (20 total). Change is close-to-close over 25 consecutive closed 1h
   candles and is refreshed at each exact UTC-hour basket rebuild. Basket 3 is
   independent of daily ADX/ER availability and may overlap Baskets 1 and 2.
4. **Basket 4:** the 10 Futures underlyings with the largest positive
   percentage growth in traded volume. Compare the latest 24 consecutive
   closed 1h volume candles with the preceding 24 closed 1h volume candles.
   Skip missing/non-finite volume, gaps, or zero previous-window volume.
   Refresh on every exact UTC-hour basket rebuild; Basket 4 may overlap any
   other basket.
5. BTC (PF_XBTUSD) and gold (PF_XAUTUSD) are always scanned by all three motors,
   even when absent from all four baskets. If either is already in a basket,
   it is not scanned a second time under an extra always-watch membership.
   When neither is in a basket, signal provenance is recorded as always_watch
   (permanent BTC/gold monitoring). Their current status is included in the
   initial/automatic signal reports and a compact update is sent at least once
   per UTC hour.
6. The scan universe is the union of the four baskets and any BTC/XAUT assets
   not already represented in a basket. Basket 1 and Basket 2 underlying
   overlap is forbidden; Baskets 3 and 4 may overlap either ranked basket.
4. Daily strength score matches the existing Scanner 3 daily ranking formula:
   \`(clamp(ADX_1d, 0, 100) + 100 * clamp(ER_1d, 0, 1)) / 2\`.
   ER is Kaufman's 14-change efficiency ratio over contiguous closed daily
   candles. Assets are ranked uniquely within each market; ties use asset key
   then symbol for deterministic order.
7. Basket membership is rebuilt on each exact UTC hour. Daily ADX/ER metrics
   for Baskets 1 and 2 are refreshed once per UTC day and cached between daily
   closes; Basket 3 rolling-24h price changes and Basket 4 rolling-24h volume
   growth are refreshed on every hourly rebuild.
   Futures symbols remain eligible for Basket 3 when daily ADX/ER is unavailable.
   A member removed
   by a Telegram delete control is excluded from scanning until the next
   hourly basket rebuild.
6. Each basket report lists weekly, daily, and hourly percentage change,
   daily direction label, ADX/ER score and market-local rank. The weekly
   movement circle is shown before each symbol.

## Direction label

- Display weekly, daily, and hourly percentage changes alongside each symbol.
- All four baskets are evaluated independently for both BUY and SELL on every
  scan cycle. Daily direction derived from the latest three valid closed daily
  candles remains report context only; it never gates either direction.
- Each motor keeps separate pending candidate state for BUY and SELL, so an
  opposite-direction setup cannot overwrite or cancel the other direction.

## Signal state machine

All slope and candle tests use CLOSED candles. No minimum slope magnitude is
imposed: any non-zero slope reversal toward the candidate signal direction is
eligible. The 4h timeframe is never a trigger; it is an alignment filter only.

Each basket membership and each BUY/SELL direction has an independent pending
candidate for each of the three motors:

1. **Motor 1 — 1h trigger:** A fresh 1h MD slope change toward the candidate
   direction is the trigger. The latest 4h MD slope must point in that same
   direction.
2. **Motor 2 — 30m trigger:** A fresh 30m MD slope change toward the candidate
   direction is the trigger. The latest 1h and 4h MD slopes must both point in
   that same direction.
3. **Motor 3 — 15m trigger:** A fresh 15m MD slope change toward the candidate
   direction is the trigger. The latest 30m, 1h, and 4h MD slopes must all point
   in that same direction.
4. **Shared one-way downstream path:** After its trigger and higher-timeframe
   alignment pass, the candidate proceeds in this order and never returns to
   an earlier stage:
   - Latest closed 15m MD slope must align with the signal direction.
   - A direction-aligned LuxAlgo SMC Order Block must be formed after the
     trigger-timeframe candle closes, and the latest closed 15m price candle
     must close through that box in the signal direction.
   - Only after 15m + SMC pass, enter the 5m MACD waiting stage. The latest
     closed 5m MD slope must align with the signal direction within 30 minutes
     of entering this stage. If it does not confirm before the deadline, the
     candidate expires. The 30-minute clock starts only upon entry to this
     5m stage.
   - After 5m confirmation, enter the 1m MACD waiting stage. There is no time
     limit. A fresh closed 1m MD slope change from a non-matching slope to the
     signal direction is required; persistent alignment alone is insufficient.
     On the first such change, emit the signal immediately. Do not re-evaluate
     earlier filters and never move the candidate backward.
5. The pre-5m 15m/SMC stage retains the four-hour lifetime from the motor
   trigger. The 5m stage has its own 30-minute timeout. The 1m stage is
   unlimited. Closed 1m candles after that stage begins are replayed so a turn
   is not lost while other basket symbols are scanned.
6. Each motor preserves the timestamp of its consumed trigger candle after
   completion or expiry. A one-hour duplicate-signal cooldown applies per
   symbol, direction, and motor, keeping the three motors independently
   measurable. Every accepted signal is persisted with the exact 1m
   confirmation candle's close timestamp and close price, plus trigger,
   SMC, 5m, and 1m stage timestamps. Manual diagnostics report each motor
   separately, including 5m waiting/timeout and unlimited 1m waiting; no
   counts are aggregated across motors.


The LuxAlgo OB builder is ported from Scanner 3 / Scanner 10.3, retaining
internal length 5, swing length 50, ATR length 200, ATR volatility parsing,
close-based structure breaks, and high/low mitigation. SMC rejection diagnostics
distinguish insufficient history, no box, no direction-aligned box, no new box
after the trigger, no breakout, and breakout not occurring on the latest
closed 15m candle.

The LuxAlgo OB builder is ported from Scanner 3 / Scanner 10.3, retaining
internal length 5, swing length 50, ATR length 200, ATR volatility parsing,
close-based structure breaks, and high/low mitigation.

## Runtime and reporting

- \`scanner4_engine.py\`: independent Impulse MACD MD calculation, daily
  direction helper, SMC OB logic and candidate state machine.
- \`scanner4_runner.py\`: Kraken Futures/Spot adapters, daily ADX/ER basket
  selection, rolling 24h Futures price/volume comparison, cached candle fetches,
  persistent candidate/signal state,
  automatic and manual report generation, chart delivery and basket deletion.
  It imports Scanner 3's market transport/report indicator helpers only; it
  does not call or import Scanner 3's signal engine.
- \`scanner4_continuous.py\`: 350-minute GitHub Actions session, 1-minute scan
  cadence, Telegram START/STOP/MANUAL REPORT/clear controls, a dedicated «لیست ارزها»
  button, and basket-specific per-member removal controls with immediate
  ranked replacement.
- Each signal explicitly identifies its basket and originating motor. The
  same asset can be independently evaluated in Basket 3 and a ranked basket;
  its signal record preserves that basket provenance.
- Automated reports show the control panel, BTC/XAUT status, current-cycle signals,
  signal basket/motor provenance, and per-signal six-timeframe indicator details;
  they do not include basket member lists or per-symbol delete buttons.
- Manual reports alone show all four basket member lists with per-symbol delete
  controls, filter/cycle statistics, BTC/XAUT status, and today's full signal
  history with issue time, issue price, current price, adverse-direction ❌,
  and the originating basket and motor for each signal. Filter diagnostics are
  split into three independent motor sections; each trigger/alignment, 15m,
  5m, SMC-box/breakout, and 1m factor shows its own accepted/rejected count.
  Pending candidates and emitted signals are also shown per motor, never as
  an aggregate across motors.
- Each automated signal line displays the originating motor and basket:
  Motor 1 is labeled «تریگر تغییر شیب MACD یک‌ساعته + هم‌جهتی چهار‌ساعته»;
  Motor 2 is labeled «تریگر تغییر شیب MACD نیم‌ساعته + هم‌جهتی یک‌ساعته و چهار‌ساعته»;
  Motor 3 is labeled «تریگر تغییر شیب MACD پانزده‌دقیقه‌ای + هم‌جهتی نیم‌ساعته، یک‌ساعته و چهار‌ساعته»;
  the basket is explicitly labeled 1, 2, 3, or 4.
  The automatic report also retains weekly/daily/hourly price changes and both
  six-timeframe indicator rows for every signal: Technical Ratings and Impulse
  MACD direction/status at 5m, 15m, 30m, 1h, 4h, and 1d.
- The automatic BTC/XAUT always-watch status displays the same weekly/daily/hourly
  changes and the same six-timeframe Technical Ratings and Impulse MACD rows
  as signal entries. For both BTC/XAUT status and signal entries, each of the
  six timeframe states is represented only by a direction circle: 🟢 bullish,
  🔴 bearish, ⚪ neutral/unavailable. Indicator rows are report-only and must
  never be used by either motor as a signal gate or trigger.
- In the manual daily-signal history, each signal row contains only issue time,
  symbol/direction, motor type, basket type, issue price, current price, and
  the adverse-direction ❌ when applicable. It does not show weekly/daily/hourly
  changes or six-timeframe MACD/Technical Ratings details.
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
