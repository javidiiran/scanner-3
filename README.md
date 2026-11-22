# Scanner 10

Kraken Futures scanner using closed 5-minute candles only.

## Signal conditions
- Scanner 7.3 SQZMOM color-pattern logic over the latest six closed 5m candles.
- Latest active, valid combined Internal/Swing Order Block must align with the signal.
- At least one of the latest six closed candles must touch that exact OB by body or wick.
- The latest closed candle must close beyond that same OB: above its top for BUY, below its bottom for SELL.
- Wilder ADX(14) on the latest closed 5m candle must be strictly greater than 20.
- FVG is not used.
- Same-symbol, same-direction cooldown blocks the next six closed candles; opposite direction remains independent.
- Duplicate-prevention and cooldown timestamps are persisted in `state.json`.

## Install and run

```bash
pip install -r requirements.txt
python scanner.py --self-test
python scanner.py
```

## Environment variables
- `TELEGRAM_BOT_TOKEN`: Telegram bot token.
- `TELEGRAM_CHAT_ID`: destination chat ID.
- `STATE_PATH`: optional state file path (defaults to `state.json`).
- `SCAN_WORKERS`: optional concurrent worker count (defaults to 12, max 24).
- `LOG_LEVEL`: optional logging level (defaults to INFO).

The script does not include credentials. Keep the same GitHub Actions workflow and repository secrets already used by the existing Scanner 10 project; this package does not replace or modify them.
