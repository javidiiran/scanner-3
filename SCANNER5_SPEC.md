# Scanner 5 — independent production contract

## Scope and isolation
- Only this repository hosts Scanner 5. Scanner 7.97 is not modified or imported.
- Kraken Futures only: every active/tradeable Futures instrument is scanned. No baskets, rankings, spot instruments, order execution, or inherited Scanner 4/7.97 signal engines.
- BTC (PF_XBTUSD) and XAUT (PF_XAUTUSD) remain permanent report-context symbols.

## Signal engine
1. Closed Kraken Futures candles only.
2. On 1h, detect the cross of LazyBear Impulse MACD MD and its 9-period SMA signal line.
3. The cross direction is eligible on its own closed 1h cross candle and the next three closed 1h candles (age 0–3). A later opposite cross replaces the active cross because only the latest closed 1h cross is considered.
4. Sole confirmation: slope of RSI Signal, calculated as EMA(9) of RSI(14), the two-line RSI construction. The latest closed EMA(9) value must be higher than its prior closed value for BUY, or lower for SELL, simultaneously on 1h, 5m and 1m.
5. No other filter, gate, score, basket, cooldown, SMC condition or market-state condition blocks a signal.

## Display and reports
- Telegram control buttons, manual report, automatic 23:50 Tehran daily report, BTC/XAUT context, per-signal charts and chart overlays.
- SMC is display-only. The 15m order-block overlay is drawn on the 1h price chart; it is not read by the engine.
- Charts include 1h price with 15m SMC boxes, 1h Impulse MD + signal, 1h RSI + EMA(9) signal, 15m Impulse and 5m Impulse.
- Daily history stores signal time and entry price for the manual report. No orders are placed.

## State
All Scanner 4/7.97 state is discarded; Scanner 5 starts with a fresh scanner5_v1 state namespace.
