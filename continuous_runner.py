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
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

import requests

SCAN_INTERVAL_SECONDS = 0
# Keep the session below GitHub Actions' 360-minute job limit.
SESSION_MINUTES = 350
SESSION_SECONDS = SESSION_MINUTES * 60
SCANNER_PATH = Path(__file__).resolve().with_name("scanner.py")
CONTROL_PATH = Path(os.getenv("SCAN_CONTROL_PATH", Path(__file__).resolve().with_name("scan_control.json")))
STATE_PATH = Path(os.getenv("STATE_PATH", Path(__file__).resolve().with_name("state.json")))
STATE_KEY = "scanner3_independent_dual_engine_v1"
STATE_LOCK_PATH = STATE_PATH.with_suffix(".lock")
REPORT_TIMEZONE = ZoneInfo("Asia/Tehran")


def clear_daily_signal_history() -> int:
    """Clear only today's signal history, safely against an active scan process."""
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with STATE_LOCK_PATH.open("a+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            try:
                state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
                if not isinstance(state, dict):
                    state = {}
            except (FileNotFoundError, json.JSONDecodeError):
                state = {}
            data = state.setdefault(STATE_KEY, {})
            if not isinstance(data, dict):
                data = {}
                state[STATE_KEY] = data
            previous = data.get("daily_signal_history", [])
            deleted_count = len(previous) if isinstance(previous, list) else 0
            today = datetime.now(REPORT_TIMEZONE).date().isoformat()
            data["daily_signal_history"] = []
            data["daily_signal_history_date_tehran"] = today
            data["daily_signal_history_reset_generation"] = int(
                data.get("daily_signal_history_reset_generation", 0) or 0
            ) + 1
            data["daily_signal_count_tehran_date"] = today
            data["daily_signal_count"] = 0
            temporary = STATE_PATH.with_suffix(STATE_PATH.suffix + ".tmp")
            temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            temporary.replace(STATE_PATH)
            return deleted_count
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)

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
        self.manual_report_process: subprocess.Popen | None = None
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
                    {"text": "🗑 حذف سیگنال های روزانه", "callback_data": "scanner3_clear_daily_signals"},
                ]]
            },
        })
        LOG.info("Telegram START/STOP control panel sent (status=%s)", status)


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
        elif action == "scanner3_clear_daily_signals":
            try:
                deleted_count = clear_daily_signal_history()
                # Refresh this message's keyboard so the current controls remain visible.
                self._api("editMessageReplyMarkup", {
                    "chat_id": self.chat_id,
                    "message_id": message.get("message_id"),
                    "reply_markup": {"inline_keyboard": [
                        [
                            {"text": "▶ START SCAN", "callback_data": "scanner3_start"},
                            {"text": "■ STOP SCAN", "callback_data": "scanner3_stop"},
                        ],
                        [{"text": "📋 MANUAL REPORT", "callback_data": "scanner3_manual_report"}],
                        [{"text": "🗑 حذف سیگنال های روزانه", "callback_data": "scanner3_clear_daily_signals"}],
                    ]},
                })
                LOG.warning("Daily signal history manually cleared; deleted=%d", deleted_count)
                answer = f"Daily signal history cleared ({deleted_count} records). New signals will be saved from zero."
            except Exception:
                LOG.exception("Could not clear daily signal history")
                answer = "Could not clear daily signal history; check the Scanner 3 action logs."
        elif action in ("scanner3_manual_report", "scanner3_filter_report"):
            # The legacy FILTER REPORT callback self-cleans its old Telegram
            # keyboard, replacing it with the current control buttons.
            if action == "scanner3_filter_report":
                try:
                    self._api("editMessageReplyMarkup", {
                        "chat_id": self.chat_id,
                        "message_id": message.get("message_id"),
                        "reply_markup": {"inline_keyboard": [
                            [
                                {"text": "▶ START SCAN", "callback_data": "scanner3_start"},
                                {"text": "■ STOP SCAN", "callback_data": "scanner3_stop"},
                            ],
                            [{"text": "📋 MANUAL REPORT", "callback_data": "scanner3_manual_report"}],
                            [{"text": "🗑 حذف سیگنال های روزانه", "callback_data": "scanner3_clear_daily_signals"}],
                        ]},
                    })
                    LOG.info("Removed legacy FILTER REPORT button from its Telegram message")
                except Exception:
                    LOG.exception("Could not remove legacy FILTER REPORT button from Telegram message")
            # Both callbacks lead to the one combined Manual Report process.
            try:
                if self.manual_report_process is not None and self.manual_report_process.poll() is None:
                    answer = "Manual report is already being prepared."
                else:
                    self.manual_report_process = subprocess.Popen(
                        [sys.executable, "-u", str(SCANNER_PATH), "--manual-report-only"],
                        cwd=str(SCANNER_PATH.parent),
                    )
                    LOG.info("Immediate combined manual report launched from saved state (pid=%s)",
                             self.manual_report_process.pid)
                    answer = "Combined manual report is being prepared and will be sent shortly."
            except Exception:
                LOG.exception("Could not launch immediate Scanner 3 manual report")
                answer = "Could not start the manual report; check the Scanner 3 action logs."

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
                if manual_report:
                    command.append("--manual-report")
                elif cycle == 1:
                    LOG.info("First cycle of this Actions session: the scanner sends its initial status report without daily history.")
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
        assert any("scanner3_manual_report" in str(value) for value in TelegramScanControl._handle_update.__code__.co_consts)
        assert "scanner3_clear_daily_signals" in TelegramScanControl._handle_update.__code__.co_consts
        assert "scanner3_clear_daily_signals" in TelegramScanControl.send_panel.__code__.co_consts
        assert "scanner3_filter_report" in TelegramScanControl._handle_update.__code__.co_consts
        assert "editMessageReplyMarkup" in TelegramScanControl._handle_update.__code__.co_consts
        assert "--manual-report-only" in TelegramScanControl._handle_update.__code__.co_consts
        assert "FILTER REPORT" not in TelegramScanControl.send_panel.__code__.co_consts
        original_state_path, original_lock_path = STATE_PATH, STATE_LOCK_PATH
        try:
            with tempfile.TemporaryDirectory() as directory:
                STATE_PATH = Path(directory) / "state.json"
                STATE_LOCK_PATH = STATE_PATH.with_suffix(".lock")
                STATE_PATH.write_text(json.dumps({STATE_KEY: {
                    "daily_signal_history": [{"symbol": "TEST", "direction": "BUY"}],
                    "daily_signal_history_reset_generation": 4,
                    "daily_signal_count": 1,
                    "signal_cooldowns_until": {"keep": 123},
                }}), encoding="utf-8")
                assert clear_daily_signal_history() == 1
                cleared = json.loads(STATE_PATH.read_text(encoding="utf-8"))[STATE_KEY]
                assert cleared["daily_signal_history"] == []
                assert cleared["daily_signal_history_reset_generation"] == 5
                assert cleared["daily_signal_count"] == 0
                assert cleared["signal_cooldowns_until"] == {"keep": 123}
        finally:
            STATE_PATH, STATE_LOCK_PATH = original_state_path, original_lock_path
        print("Scanner 3 Continuous Runner self-tests: OK")
        raise SystemExit(0)
    raise SystemExit(run_session())
