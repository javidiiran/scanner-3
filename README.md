# Scanner 9 — Kraken Futures

Independent scanner based on Scanner 7's SQZMOM_LB and Pure Momentum calculations and signal-color rules.

## Locked behavior

- BTC only for signal detection and confirmation.
- SQZMOM_LB: 15-minute candles; the same three-closed-candle color patterns used by Scanner 7.
- Pure Momentum: 15-minute candles; confirms only when its latest closed-candle direction agrees with SQZMOM.
- Polling: every 5 minutes through GitHub Actions.
- No confirmed BTC signal: no Telegram report.
- On a newly detected confirmed BTC signal: one combined report, BTC first, followed by up to 30 tradable non-BTC Kraken Futures contracts ranked by 24-hour change in the BTC signal direction.
- Every reported contract shows 24-hour and 1-hour percentage changes. BUY uses green circles; SELL uses red circles.
- The same 15-minute signal is reported only once, even though the scanner polls every 5 minutes. State is persisted in `state.json`.
- No altcoin SQZMOM or Pure Momentum signal scanning is performed.

## GitHub setup

1. Upload the contents of this folder to a separate repository (do not replace Scanner 7 files).
2. In repository **Settings → Secrets and variables → Actions**, add:
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
3. Ensure GitHub Actions is enabled and the repository allows Actions to write repository contents (the workflow persists `state.json`).
4. Run **Actions → Scanner 9 → Run workflow** once to test, then the schedule runs every five minutes.

GitHub scheduled workflows are not guaranteed to start at the exact minute; GitHub may delay scheduled jobs during high load. Telegram delivery requires valid secrets and successful network/API access.

## Local checks

```bash
pip install -r requirements.txt
python scanner.py --self-test
python scanner.py
```

`python scanner.py` performs one scan. The GitHub Actions workflow supplies the recurring five-minute schedule.
