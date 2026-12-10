# Scanner 4

Scanner 4 is the live Kraken Futures + Spot market scanner. It evaluates four hourly-rebuilt baskets in both BUY and SELL directions using three independent trigger motors and a shared sequential confirmation path.

- Basket 1: top 20 Futures by daily ADX+ER.
- Basket 2: top 20 Spot by daily ADX+ER, excluding Basket 1 underlyings.
- Basket 3: 10 top positive + 10 top negative rolling-24h Futures price movers.
- Basket 4: top 10 Futures by percentage growth in rolling 24h traded volume.
- Motor 1: 1h histogram-slope trigger; 4h alignment.
- Motor 2: 30m histogram-slope trigger; 1h + 4h alignment.
- Motor 3: 15m histogram-slope trigger; 30m + 1h + 4h alignment.
- Shared confirmation: 15m slope + confirmed LuxAlgo SMC breakout, then 5m slope within 30 minutes, then unlimited 1m slope turn.
- MACD slope is measured by connecting the endpoints of LazyBear Impulse-MACD histogram (MD) bars.
- One-hour cooldown per symbol, motor, and direction, shared across basket memberships.
- Telegram automatic/manual reports and basket controls. No order execution and no live-workflow backtest.

See [SCANNER4_SPEC.md](SCANNER4_SPEC.md) for the full production contract.
