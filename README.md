# Scanner 3

Scanner 3 is an independent Kraken Futures scanner. It inherits Scanner 7.97 Telegram controls, reporting, signal history, charts, and continuous-runner infrastructure while using its own hourly baskets and two independent signal engines.

- Daily movers: top 10 positive and top 10 negative 24h changes.
- Daily strength basket: top 20 by combined daily ADX + Efficiency Ratio.
- BTC and XAUT are always scanned.
- Engine 1 scans both directions across all basket members.
- Engine 2 scans only the top-20 ADX+ER basket for daily-aligned multi-day trend starts, with 1h setup and 5m/1m entry timing.
- No order execution.
