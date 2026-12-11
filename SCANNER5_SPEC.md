# Scanner 5 — independent production contract

## Scope and isolation
- Scanner 5 lives only in this repository. Scanner 7.97 is not modified or imported.
- Kraken Futures only: scan every active, tradeable Futures instrument. No baskets, rankings, spot instruments, order execution, or inherited Scanner 4/7.97 signal engines.
- BTC (PF_XBTUSD) and XAUT (PF_XAUTUSD) are permanent report-context symbols.

## Signal engine
1. Use closed Kraken Futures candles only; the still-forming candle is discarded.
2. On 1h, detect the cross of LazyBear Impulse MACD MD and its 9-period SMA signal line.
3. Normal entry eligibility is the symbol's own latest 1h cross candle plus the next five closed 1h candles (age 0–5). A newer cross replaces the older cross. Emit at most one signal per symbol/BTC-cross key.
4. **BTC golden-time exception:** while BTC's latest 1h Impulse MACD cross is age 0–5, an altcoin may bypass only its own independent-cross/age requirement when its current closed 1h Impulse MD is on the same side of its 9-period signal line as BTC's cross direction. BTC and XAUT are excluded from this bypass. The bypass uses the BTC cross timestamp/age for deduplication and reporting. If alignment is absent, the symbol must satisfy the normal independent-cross rule.
5. Calculate RSI(14), then EMA(9) of the RSI values as the RSI Signal line. The latest closed Signal-line value must be higher than its prior value for BUY, or lower for SELL, simultaneously on 1h, 5m and 1m. This and every following filter remain mandatory during golden time.
6. Dual SMC confirmation is required: the latest still-active, unmitigated 15m order block for the symbol AND the latest still-active, unmitigated 15m order block for BTC must both have the signal direction. Internal and Swing OBs are considered; the newest surviving block across those types wins. Missing or opposite-direction blocks reject the signal. BTC data is fetched once per scan cycle and reused.
7. Symbol and BTC anti-contact confirmations are both required: none of the last five fully closed 15m candles for either the symbol or BTC may touch any active opposing-direction Internal or Swing order block that existed before that candle. The complete candle range (wicks included) is checked against the OB zone; boundary contact counts. Insufficient history or an indeterminate result blocks the signal.
8. No ADX/ER, Technical Rating, RSI-fatigue, basket, or market-phase condition blocks a signal. Technical Ratings and BTC/XAUT market phase are report-only.

## Reports and controls
- Telegram controls: START SCAN, STOP SCAN, MANUAL DAILY REPORT, CLEAR TODAY SIGNALS.
- Manual reports remain available while market scanning is stopped or running. Manual and scheduled reports run independently of the market scan.
- Automatic signal reports are sent when a new signal is emitted; the daily aggregate report runs from 23:50 Tehran time and is marked sent only after successful Telegram delivery.
- Manual/daily reports include today's Tehran-time signal history, entry and current prices (current price is N/A when no live ticker is available), movement against signal direction, per-symbol Technical Rating and Impulse status on 5m/15m/30m/1h/4h/1d, and BTC/XAUT 1h context. Golden-time history entries retain the gold circle. The last-cycle funnel reports native symbol crosses separately from BTC golden-bypass entries.
- Historical records without the dual-SMC engine metadata are explicitly labeled as legacy; they are not retroactively represented as dual-SMC-confirmed.

## Charts
Each BTC, XAUT and signaled-symbol chart has five stacked panels:
1. 1h price candles with active 15m Internal/Swing SMC order-block overlays.
2. 1h Impulse MD and Signal lines.
3. 1h RSI(14) and RSI Signal EMA(9).
4. 15m Impulse MD and Signal lines.
5. 5m Impulse MD and Signal lines.

## Technical calculations
- Impulse MD uses typical price, SMMA(34) of highs/lows, ZLEMA(34), and the difference outside the SMMA channel; the signal is SMA(9) of MD.
- RSI(14) uses Wilder smoothing: initial average gain/loss is the simple average of the first 14 close-to-close gains/losses; each later average is `(prior_average * 13 + current_gain_or_loss) / 14`; RSI is `100 - 100/(1 + average_gain/average_loss)` with explicit 50/100 edge cases. The RSI Signal is EMA(9) of valid RSI values, seeded from the first valid RSI value, with alpha `2/(9+1)=0.2` and recurrence `Signal_t = 0.2*RSI_t + 0.8*Signal_(t-1)`. Directional slope is the sign of `Signal_t - Signal_(t-1)` using the two latest closed-candle values; it is a one-bar direction test, not a regression slope.
- Technical Rating is an internal TradingView-style approximation using 15 moving-average and 11 oscillator votes; it is informational, not an entry gate.
- BTC/XAUT hourly phase uses ADX(14), ER(20), volatility compression, EMA(20/50), RSI(14), Impulse alignment/histogram and 48-bar range location. It is informational only.

## State and safety
- Runtime signal history is stored under the scanner5_v1 namespace; the daily-report receipt is stored separately so a live scan cannot overwrite the 23:50 delivery marker.
- Existing legacy signal history is retained but labeled.
- No orders are ever placed.


## Added BTC 15m anti-contact confirmation (v3)
A directional signal now also requires that none of the last five fully closed BTC 15m candles touched any active opposing-direction SMC order block. The test checks the full candle range (wicks included) against every active Internal and Swing order-block zone that existed before that candle. Boundary contact counts as a touch. If 15m history is insufficient to evaluate the five-candle window, the signal is rejected (fail closed). The BTC latest active box must still match the signal direction, and the symbol's latest active 15m box must also match.
