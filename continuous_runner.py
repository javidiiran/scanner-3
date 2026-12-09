#!/usr/bin/env python3
"""Continuous execution wrapper for the unchanged Scanner 3 engine."""
from __future__ import annotations

import json
import logging
import fcntl
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import requests

SCAN_INTERVAL_SECONDS = 0
# Keep the session below GitHub Actions' 360-minute job limit.
SESSION_MINUTES = 350
SESSION_SECONDS = SESSION_MINUTES * 60
SCANNER_PATH = Path(__file__).resolve().with_name("scanner.py")
CONTROL_PATH = Path(os.getenv("SCAN_CONTROL_PATH", Path(__file__).resolve().with_name("scan_control.json")))
STATE_PATH = Path(os.getenv("STATE_PATH", Path(__file__).resolve().with_name("state.json")))
STATE_KEY = "scanner3_independent_pending_baskets_v1"
STATE_LOCK_PATH = STATE_PATH.with_suffix(".lock")

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S UTC",
)
LOG = logging.getLogger("scanner3-continuous-runner")


class TelegramScanControl:
    """Telegram START/STOP controls the scan loop, never the active scan child."""

    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = str(chat_id)
        self.base_url = f"https://api.telegram.org/bot{token}"
        self.enabled = self._load_state()
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.manual_report_requested = threading.Event()
        self.offset = 0
        self.thread: threading.Thread | None = None

    def _load_state(self) -> bool:
        try:
            data = json.loads(CONTROL_PATH.read_text(encoding="utf-8"))
            return bool(data.get("scan_enabled", True))
        except FileNotFoundError:
            return True
        except Exception:
            LOG.exception("Could not read scan-control state; defaulting to enabled")
            return True

    def _save_state(self) -> None:
        CONTROL_PATH.parent.mkdir(parents=True, exist_ok=True)
        temporary = CONTROL_PATH.with_suffix(CONTROL_PATH.suffix + ".tmp")
        with self.lock:
            temporary.write_text(
                json.dumps({"scan_enabled": self.enabled}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            temporary.replace(CONTROL_PATH)

    def _permanently_remove_symbol(self, symbol: str) -> bool:
        """Atomically blacklist a symbol and invalidate the daily basket for same-side refill."""
        symbol = str(symbol).strip().upper()
        if not symbol or len(symbol) > 40:
            return False
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        with STATE_LOCK_PATH.open("a+", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            try:
                try:
                    state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    state = {"schema_version": 797, STATE_KEY: {}}
                if not isinstance(state, dict):
                    raise RuntimeError("state.json must contain a JSON object")
                data = state.setdefault(STATE_KEY, {})
                excluded = {str(x).upper() for x in data.get("permanently_excluded_symbols", []) if isinstance(x, str)}
                already = symbol in excluded
                excluded.add(symbol)
                data["permanently_excluded_symbols"] = sorted(excluded)
                weekly_basket = [str(x).upper() for x in data.get("daily_basket", [])]
                trend_basket = [str(x).upper() for x in data.get("daily_trend_basket", [])]
                mover_basket = [str(x).upper() for x in data.get("daily_mover_basket", [])]
                was_weekly = symbol in weekly_basket
                was_trend = symbol in trend_basket
                was_mover = symbol in mover_basket
                data["daily_basket"] = [x for x in weekly_basket if x != symbol]
                data["daily_trend_basket"] = [x for x in trend_basket if x != symbol]
                data["daily_mover_basket"] = [x for x in mover_basket if x != symbol]
                daily_metrics = data.get("daily_strength_metrics")
                if isinstance(daily_metrics, dict):
                    daily_metrics.pop(symbol, None)
                # Refill only the independent filter(s) from which this symbol was removed.
                if was_weekly:
                    data["daily_basket_complete"] = False
                if was_trend:
                    data["daily_trend_basket_complete"] = False
                if was_mover:
                    data["daily_mover_basket_complete"] = False
                daily_mover_changes = data.get("daily_mover_changes")
                if isinstance(daily_mover_changes, dict):
                    daily_mover_changes.pop(symbol, None)
                for key in ("pending_sqzmom15", "pending_rsi_fatigue", "pending_final_impulse5",
                            "pending_final_impulse1m", "last_initial_sqzmom5_candle", "signal_cooldowns_until"):
                    bucket = data.get(key)
                    if isinstance(bucket, dict):
                        bucket.pop(symbol, None)
                temporary = STATE_PATH.with_suffix(STATE_PATH.suffix + ".tmp")
                temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                temporary.replace(STATE_PATH)
                return not already
            finally:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)

    def _persist_state_to_github(self) -> None:
        """Persist Telegram exclusions immediately so a restarted Actions job cannot restore old baskets."""
        try:
            state_path = STATE_PATH.resolve()
            repo_root = Path.cwd().resolve()
            relative_state_path = state_path.relative_to(repo_root)
            branch = os.getenv("GITHUB_REF_NAME", "main").strip() or "main"

            subprocess.run(
                ["git", "config", "user.name", "github-actions[bot]"],
                check=True, capture_output=True, text=True,
            )
            subprocess.run(
                ["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"],
                check=True, capture_output=True, text=True,
            )
            subprocess.run(
                ["git", "add", "--", str(relative_state_path)],
                check=True, capture_output=True, text=True,
            )
            changed = subprocess.run(
                ["git", "diff", "--cached", "--quiet", "--", str(relative_state_path)],
                check=False, capture_output=True, text=True,
            )
            if changed.returncode == 0:
                LOG.info("Scanner 3 state already persisted; no Git commit needed")
                return
            if changed.returncode != 1:
                raise RuntimeError(changed.stderr.strip() or "Could not inspect staged Scanner 3 state")

            subprocess.run(
                ["git", "commit", "-m", "Persist Scanner 3 permanent basket exclusions [skip ci]",
                 "--", str(relative_state_path)],
                check=True, capture_output=True, text=True,
            )
            subprocess.run(
                ["git", "push", "origin", f"HEAD:refs/heads/{branch}"],
                check=True, capture_output=True, text=True,
            )
            LOG.info("Scanner 3 permanent basket exclusions persisted to GitHub branch %s", branch)
        except Exception:
            LOG.exception("Could not immediately persist Scanner 3 basket exclusions to GitHub")
            raise

    def _api(self, method: str, payload: dict, timeout: int = 20) -> dict:
        response = requests.post(
            f"{self.base_url}/{method}", json=payload, timeout=timeout
        )
        response.raise_for_status()
        result = response.json()
        if not result.get("ok"):
            raise RuntimeError(f"Telegram {method} failed: {result}")
        return result

    def send_panel(self) -> None:
        status = "ENABLED" if self.enabled else "STOPPED"
        self._api("sendMessage", {
            "chat_id": self.chat_id,
            "text": f"Crypto Scanner 3 control panel — scan status: {status}",
            "reply_markup": {
                "inline_keyboard": [[
                    {"text": "▶ START SCAN", "callback_data": "scanner3_start"},
                    {"text": "■ STOP SCAN", "callback_data": "scanner3_stop"},
                ], [
                    {"text": "📋 MANUAL REPORT", "callback_data": "scanner3_manual_report"},
                ], [
                    {"text": "🧰 FILTER REPORT", "callback_data": "scanner3_filter_report"},
                ]]
            },
        })
        LOG.info("Telegram START/STOP control panel sent (status=%s)", status)

    def send_filter_report(self) -> None:
        """Send live statistics from the most recently completed scanner cycle."""
        try:
            state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            data = state.get(STATE_KEY, {}) if isinstance(state, dict) else {}
            counts = data.get("last_cycle_filter_rejections", {})
            if not isinstance(counts, dict) or not counts:
                counts = {}
        except FileNotFoundError:
            data, counts = {}, {}
        except Exception:
            LOG.exception("Could not read Scanner 3 filter-report state")
            raise

        def count(key: str) -> int:
            try:
                return max(0, int(counts.get(key, 0) or 0))
            except (TypeError, ValueError, OverflowError):
                return 0

        checked_at = data.get("last_cycle_filter_rejections_at_ms")
        if checked_at:
            try:
                checked_label = time.strftime(
                    "%Y-%m-%d %H:%M:%S UTC", time.gmtime(float(checked_at) / 1000)
                )
            except (TypeError, ValueError, OverflowError, OSError):
                checked_label = "نامشخص"
        else:
            checked_label = "هنوز چرخه‌ای ثبت نشده"

        weekly = data.get("daily_basket", [])
        trend = data.get("daily_trend_basket", [])
        movers = data.get("daily_mover_basket", [])
        weekly_n = len(weekly) if isinstance(weekly, list) else 0
        trend_n = len(trend) if isinstance(trend, list) else 0
        movers_n = len(movers) if isinstance(movers, list) else 0
        unique_basket = len({
            str(symbol).upper()
            for basket in (weekly, trend, movers) if isinstance(basket, list)
            for symbol in basket
        })
        complete = (
            data.get("daily_basket_complete") is True
            and data.get("daily_trend_basket_complete") is True
            and data.get("daily_mover_basket_complete") is True
        )

        if counts:
            pipeline = (
                f"زمان آخرین چرخه: {checked_label}\n"
                f"ارزهای اسکن‌شده: {count('symbols_scanned')} | خطای دریافت/تحلیل: {count('data_errors')}\n\n"
                "نتیجه مراحل در آخرین چرخه (تعداد رخدادهای همین چرخه، نه مجموع روز):\n"
                f"• رویداد اولیه SQZMOM پنج‌دقیقه: {count('sqzmom5_events')}\n"
                f"• تأیید SQZMOM پانزده‌دقیقه: {count('sqzmom15_confirmed')} | هنوز تأیید نشده در این چرخه: {count('sqzmom15_rejected')}\n"
                f"• رد به‌علت ADX: {count('adx_rejected')}\n"
                f"• رد به‌علت Impulse یک‌ساعته: {count('impulse1h_rejected')}\n"
                f"• رد به‌علت فرسودگی روند ۱۵دقیقه: {count('exhaustion_rejected')}\n"
                f"• عبور از فیلترهای میانی: {count('downstream_passed')}\n"
                f"• حذف دائمی به‌علت RSI یک‌ساعته: {count('rsi_rejected')}\n"
                f"• انتظار/انقضای Impulse پانزده‌دقیقه: {count('final15_waiting')} / {count('final15_expired')}\n"
                f"• عبور از Impulse پانزده‌دقیقه: {count('final_impulse_confirmed')}\n"
                f"• مسدودشده با Cooldown: {count('cooldown_blocked')}\n"
                f"• انتظار/انقضای Technical Ratings: {count('technical_rating_waiting')} / {count('technical_rating_expired')}\n"
                f"• انتظار/تأیید Impulse یک‌دقیقه: {count('final1m_waiting')} / {count('final1m_confirmed')}\n\n"
                "موارد در انتظار در پایان چرخه:\n"
                f"• SQZMOM پانزده‌دقیقه: {count('pending_15m')}\n"
                f"• Impulse پانزده‌دقیقه: {count('pending_final15')}\n"
                f"• Technical Ratings: {count('pending_technical_ratings')}\n"
                f"• Impulse یک‌دقیقه: {count('pending_final1m')}"
            )
        else:
            pipeline = "هنوز آمار هیچ چرخه اسکن معتبری در state.json ثبت نشده است."

        message = (
            "🧰 گزارش عملکرد فیلترها — Scanner 3\n\n"
            f"سبدها: هفتگی {weekly_n}/20 | ADX+ER {trend_n}/10 | تغییرات ۲۴ساعته {movers_n}/10\n"
            f"تکمیل هر سه سبد: {'بله' if complete else 'خیر'} | اعضای یکتای سبدها: {unique_basket}\n"
            f"BTC و XAUT نیز مستقل از سبدها اسکن می‌شوند.\n\n"
            f"{pipeline}\n\n"
            "ترتیب فیلترها: SQZMOM 5m → SQZMOM 15m → ADX 5m/15m → Impulse 1h "
            "→ فرسودگی 15m → RSI 1h (حذف، بدون انتظار) → Impulse 15m "
            "→ Technical Ratings 5m/15m/30m (حداکثر 30 دقیقه) "
            "→ رنگ هیستوگرام Impulse 1m (بدون مهلت).\n"
            "این گزارش آمار آخرین چرخه ثبت‌شده را نشان می‌دهد؛ شمارش‌ها تجمعی روزانه نیستند."
        )
        self._api("sendMessage", {
            "chat_id": self.chat_id,
            "text": message,
            "disable_web_page_preview": True,
        })

    def start(self) -> None:
        # Telegram can transiently reject or time out the first sendMessage call.
        # Retry the control panel instead of silently continuing without controls.
        panel_sent = False
        for attempt in range(1, 6):
            try:
                self.send_panel()
                panel_sent = True
                break
            except Exception:
                LOG.exception(
                    "Could not send Telegram scan-control panel (attempt %d/5)",
                    attempt,
                )
                if attempt < 5:
                    time.sleep(5)
        if not panel_sent:
            LOG.error(
                "TELEGRAM CONTROL PANEL NOT DELIVERED after 5 attempts; "
                "check TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, and bot access to the chat."
            )
        self.thread = threading.Thread(
            target=self._poll, name="telegram-scan-control", daemon=True
        )
        self.thread.start()

    def _poll(self) -> None:
        while not self.stop_event.is_set():
            try:
                result = self._api("getUpdates", {
                    "offset": self.offset,
                    "timeout": 10,
                    "allowed_updates": ["callback_query"],
                }, timeout=15)
                for update in result.get("result", []):
                    self.offset = max(self.offset, int(update.get("update_id", 0)) + 1)
                    self._handle_update(update)
            except Exception:
                LOG.exception("Telegram control polling failed; retrying")
                self.stop_event.wait(5)

    def _handle_update(self, update: dict) -> None:
        callback = update.get("callback_query") or {}
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        if str(chat.get("id", "")) != self.chat_id:
            return

        action = callback.get("data")
        if action == "scanner3_stop":
            self.enabled = False
            self._save_state()
            LOG.warning("STOP SCAN received; current cycle will finish before pausing")
            answer = "Scan paused after the current cycle finishes."
        elif action == "scanner3_start":
            was_enabled = self.enabled
            self.enabled = True
            self._save_state()
            if not was_enabled:
                # A STOP -> START transition is a fresh activation: force the
                # same complete initial/status report as the first session cycle,
                # even when the cycle produces no BUY/SELL signals.
                self.manual_report_requested.set()
                LOG.info("START SCAN received after pause; queued a complete initial status report")
                answer = "Scanning enabled. A complete status report will be sent after the next scan cycle, even if there are no signals."
            else:
                LOG.info("START SCAN received; scanning is already enabled")
                answer = "Scanning is already enabled."
        elif action == "scanner3_manual_report":
            self.manual_report_requested.set()
            LOG.info("Manual no-signal-capable report requested; queued for the next scan cycle")
            answer = "Manual report queued. It will be sent after the next scan cycle, even if there are no signals."
        elif action == "scanner3_filter_report":
            try:
                self.send_filter_report()
                answer = "Filter report sent."
            except Exception:
                LOG.exception("Could not send Scanner 3 filter report")
                answer = "Could not send the filter report; check Telegram delivery."
        elif isinstance(action, str) and action.startswith("scanner3_remove:"):
            symbol = action.split(":", 1)[1].strip().upper()
            try:
                newly_removed = self._permanently_remove_symbol(symbol)
                if newly_removed:
                    self._persist_state_to_github()
                answer = (f"{symbol} permanently removed and saved. The next-ranked eligible symbol will refill "
                          f"each affected independent basket on the next scan cycle." if newly_removed else
                          f"{symbol} was already permanently excluded.")
                LOG.warning("Telegram permanent basket removal: %s (new=%s)", symbol, newly_removed)
            except Exception as exc:
                LOG.exception("Could not permanently remove basket symbol %s", symbol)
                answer = f"Could not remove {symbol}: state update failed."
        else:
            return

        callback_id = callback.get("id")
        if callback_id:
            try:
                self._api("answerCallbackQuery", {
                    "callback_query_id": callback_id,
                    "text": answer,
                })
            except Exception:
                LOG.exception("Could not acknowledge Telegram button press")

    def wait_until_enabled(self, deadline: float) -> bool:
        while not self.stop_event.is_set() and time.monotonic() < deadline:
            if self.enabled or self.manual_report_requested.is_set():
                return True
            LOG.info("Scanner 3 is PAUSED; waiting for Telegram START SCAN or a manual report request")
            self.stop_event.wait(min(5, max(0.1, deadline - time.monotonic())))
        return self.enabled and time.monotonic() < deadline

    def close(self) -> None:
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=2)


def run_session() -> int:
    if not SCANNER_PATH.is_file():
        LOG.error("Scanner engine not found: %s", SCANNER_PATH)
        return 2

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    control = TelegramScanControl(token, chat_id) if token and chat_id else None
    if control:
        control.start()
    else:
        LOG.warning("Telegram scan controls disabled: TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID missing")

    started_at = time.monotonic()
    deadline = started_at + SESSION_SECONDS
    cycle = 0
    child: subprocess.Popen | None = None

    def stop_child(signum, _frame):
        LOG.warning("Received OS signal %s; stopping active child cleanly", signum)
        if child is not None and child.poll() is None:
            child.terminate()

    previous_sigint = signal.signal(signal.SIGINT, stop_child)
    previous_sigterm = signal.signal(signal.SIGTERM, stop_child)
    try:
        while time.monotonic() < deadline:
            if control and not control.wait_until_enabled(deadline):
                break

            manual_report = bool(control and control.manual_report_requested.is_set())
            if manual_report and control:
                control.manual_report_requested.clear()
            cycle += 1
            cycle_started = time.monotonic()
            elapsed = cycle_started - started_at
            LOG.info(
                "Starting Scanner 3 cycle %d (session elapsed %.1f min; target start interval %ds)",
                cycle, elapsed / 60.0, SCAN_INTERVAL_SECONDS,
            )
            try:
                command = [sys.executable, "-u", str(SCANNER_PATH)]
                if manual_report or cycle == 1:
                    command.append("--manual-report")
                    if cycle == 1 and not manual_report:
                        LOG.info("First cycle of this Actions session: forcing the initial basket/status report.")
                child = subprocess.Popen(command)
                return_code = child.wait()
                if return_code == 0:
                    LOG.info("Scanner 3 cycle %d completed successfully", cycle)
                else:
                    LOG.error("Scanner 3 cycle %d exited with code %d; continuing", cycle, return_code)
            except KeyboardInterrupt:
                LOG.info("Stop requested by keyboard; ending continuous session")
                if child is not None and child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
                return 130
            except Exception:
                LOG.exception("Scanner 3 cycle %d could not be completed; continuing", cycle)
            finally:
                child = None

            # STOP is deliberately honored only after this child has exited,
            # so the current cycle and its normal Telegram report can finish.
            if control and not control.enabled:
                LOG.info("STOP SCAN active: current cycle finished; no further cycles until START")
                continue

            # Start the next scan immediately after the previous cycle exits.
            # A failed or incomplete symbol is retried in the next independent cycle.

        LOG.info(
            "Continuous session ended after %d scan cycles (session limit or paused state)",
            cycle,
        )
        return 0
    finally:
        if control:
            control.close()
        signal.signal(signal.SIGINT, previous_sigint)
        signal.signal(signal.SIGTERM, previous_sigterm)


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        assert SCAN_INTERVAL_SECONDS == 0
        assert SESSION_MINUTES == 350
        assert SCANNER_PATH.name == "scanner.py"
        assert CONTROL_PATH.name == "scan_control.json"
        assert "scanner3_manual_report" in TelegramScanControl._handle_update.__code__.co_consts
        print("Scanner 3 Continuous Runner self-tests: OK")
        raise SystemExit(0)
    raise SystemExit(run_session())
