# Scanner 5

Independent Kraken Futures scanner. Every active, tradeable Futures contract is scanned; no baskets and no order execution.

- Trigger: 1h LazyBear Impulse MACD MD / SMA(9) Signal cross.
- Validity: cross candle plus the next five closed 1h candles (age 0–5).
- Confirmation: RSI(14) with EMA(9) Signal-line slope aligned on 1h, 5m and 1m.
- Additional confirmation: latest active/unmitigated 15m SMC order block for both the symbol and BTC must align.
- Technical Rating and BTC/XAUT market phase are report-only, not signal filters.
- Telegram START/STOP, independent manual report, clear daily history and independent 23:50 Tehran daily report.
- Five-panel chart: 1h price + 15m SMC, 1h Impulse, 1h RSI Signal, 15m Impulse, 5m Impulse.

See SCANNER5_SPEC.md for the full contract.
