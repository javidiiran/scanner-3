# Scanner 5

Independent Kraken Futures scanner. Every active Futures contract is scanned; no baskets and no order execution.

- Trigger: 1h LazyBear Impulse MACD MD/signal crossover.
- Validity: cross candle plus the next three closed 1h candles.
- Sole confirmation: RSI(14) EMA(9) signal-line slope agrees on 1h, 5m and 1m.
- SMC order blocks are visual chart overlays only.
- Telegram START/STOP, manual daily report, clear daily history and automatic 23:50 Tehran report.

See SCANNER5_SPEC.md.
