# Scanner 4 — implementation contract

Scanner 4 is being built independently on the `scanner4-build` branch of
`javidiiran/scanner-3`. The current `main` branch and its running Scanner 3
workflow remain untouched until Scanner 4 is complete, validated, and ready
for a controlled replacement.

## Reused product behavior (not reused engine code)

The final Scanner 4 entry point and runner must reproduce Scanner 3's Telegram
panel, button order and button behavior, manual/automatic report separation,
state/history handling, Tehran-time daily reset, and report delivery behavior.
These parts will be reimplemented cleanly for Scanner 4; Scanner 3's signal
engine will not be imported or called.

## Market baskets

1. Build the 20-member Kraken Futures basket first, ranked by the combined
   daily ADX + daily ER criterion.
2. Build the 20-member Kraken Spot basket second, using its own daily ADX + ER
   ranking, skipping every symbol already selected for Futures and continuing
   down the Spot ranking until 20 unique Spot symbols are selected.
3. The scanner universe is exactly those 40 unique symbols. Basket membership
   is user-removable; removals must be respected by the scan loop and refreshed
   on the next basket rebuild.
4. Exact ADX/ER calculation, tie-break, refresh cadence, and deletion UX are
   pending the user's remaining specifications.

## Direction label

- Display weekly, daily, and hourly percentage changes alongside each symbol.
- The allowed signal direction is determined by the colors of the latest
  three CLOSED daily candles: at least two green candles => BUY; at least two
  red candles => SELL. If neither side has a majority (e.g. doji combination),
  there is no allowed direction.
- No signal may be emitted against the allowed direction.
- The weekly change value is a display metric; it does not override this
  explicit three-daily-candle direction rule.

## Signal state machine

All slope and candle tests use CLOSED candles. No minimum slope magnitude is
imposed: any non-zero slope reversal toward the allowed direction is eligible.

1. **4h trigger / stage 1 start**
   - Read the main line (MD) of Impulse MACD on 4h; do not use a MACD/Signal
     crossover.
   - A reversal of the MD line's slope toward the symbol's allowed direction
     starts stage 1.
2. **Stage 1 filters (maximum four hours)**
   - 1h: both of the last two closed-candle MD slopes must match the direction.
   - 15m: latest closed-candle MD slope must match.
   - 5m: latest closed-candle MD slope must match.
   - All three conditions must be true together to advance.
   - If they do not all confirm within four hours, stage 1 expires.
3. **Stage 2 (unlimited wait)**
   - After stage 1 confirmation, wait without a time limit for the first new
     1m MD slope reversal toward the same direction.
   - That reversal emits the signal and removes the candidate from waiting.
4. A change in the symbol's allowed daily direction invalidates an opposite
   pending candidate. A single 4h candle event must never create duplicate
   candidates or duplicate signals.

## Current implementation status

- `scanner4_engine.py` contains pure indicator helpers, the three-candle
  direction label, slope-reversal detection, the two-stage candidate state
  machine, and self-tests.
- Exchange data adapters, daily ADX/ER ranking and unique basket assembly,
  Telegram panel/report implementation, persistent state integration,
  basket deletion controls, and workflow replacement are not yet implemented.
- Do not activate Scanner 4 or delete/disable Scanner 3 workflows until the
  remaining requirements are supplied and the new implementation passes
  validation.
