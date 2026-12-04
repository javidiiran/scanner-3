# Scanner 7.96

Kraken Futures scanner with a 120-second continuous runner.

## Signal pipeline
- Initial signal: SQZMOM on closed 5-minute candles.
- Confirmation: SQZMOM 15-minute; unconfirmed candidates wait in a separate 30-minute basket.
- Subsequent filters: ADX 5m/15m, 30m LazyBear Impulse MACD, and 15m exhaustion.
- RSI fatigue uses its own 60-minute pending basket.
- Final confirmation: matching 5-minute Impulse MACD, rechecked on every scan while waiting in its independent 60-minute basket.
- Final BTC gate: Technical Ratings All must agree on 5m, 15m, and 30m; only signals matching that BTC direction can be reported.
- Per-symbol cooldown and pending baskets are persisted in `state.json`.
- Report numbering uses Asia/Tehran.

## Install and test

```bash
pip install -r requirements.txt
python scanner.py --self-test
python continuous_runner.py --self-test
```

## Run

```bash
python continuous_runner.py
```

The runner starts a scan immediately, targets a 120-second start-to-start cadence without overlapping scans, and exits cleanly after a 350-minute session so GitHub Actions can queue the next session.

## GitHub Actions secrets
Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` as repository Actions secrets. Do not commit real credentials.

Optional environment variables: `STATE_PATH`, `SCAN_WORKERS`, and `LOG_LEVEL`.


## Telegram scan controls

The runner sends an inline control panel to the configured Telegram chat:
- **START SCAN** enables future scan cycles.
- **STOP SCAN** pauses future cycles only after the current scan cycle finishes. Any report produced by that in-progress cycle is sent normally; report delivery logic is unchanged.
- The pause state is saved in `scan_control.json` and restored across the automatically queued GitHub Actions sessions.

The bot must be able to receive callback updates via Telegram `getUpdates`. Do not run another polling process for the same bot token at the same time. The existing `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` Actions secrets are used; no additional secret is required.
