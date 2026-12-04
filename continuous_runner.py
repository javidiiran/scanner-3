#!/usr/bin/env python3
"""Continuous runner and Telegram START/STOP controls for Scanner 7.96.

STOP takes effect after the currently running scan cycle completes. Reporting
inside that cycle is untouched. The control state is persisted between
GitHub Actions sessions in scan_control.json.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import requests

SCAN_INTERVAL_SECONDS = 120
SESSION_MINUTES = 350
SESSION_SECONDS = SESSION_MINUTES * 60
SCANNER_PATH = Path(__file__).resolve().with_name("scanner.py")
CONTROL_PATH = Path(os.getenv("SCAN_CONTROL_PATH", "scan_control.json"))
TELEGRAM_API = "https://api.telegram.org"
CONTROL_LOCK = threading.Lock()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S UTC",
)
LOG = logging.getLogger("scanner796-continuous-runner")


class TelegramScanControl:
    def __init__(self, enabled: threading.Event):
        self.enabled = enabled
        self.token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        self.stop_event = threading.Event()
        self.offset = 0
        self.panel_message_id: int | None = None
        self.configured = bool(self.token and self.chat_id)

    def _api(self, method: str, payload: dict, timeout: int = 35) -> dict:
        response = requests.post(
            f"{TELEGRAM_API}/bot{self.token}/{method}",
            json=payload,
            timeout=timeout,
        )
        response.raise_for_status()
        data = response.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram {method} failed: {data}")
        return data["result"]

    def _keyboard(self) -> dict:
        return {"inline_keyboard": [[
            {"text": "▶ START SCAN", "callback_data": "scanner796_start"},
            {"text": "■ STOP SCAN", "callback_data": "scanner796_stop"},
        ]]}

    def _status_text(self) -> str:
        return (
            "Scanner 7.96\n"
            + ("🟢 وضعیت: در حال اسکن" if self.enabled.is_set()
               else "⏸ وضعیت: اسکن متوقف است")
            + "\nتوقف فقط پس از پایان چرخه جاری اعمال می‌شود."
        )

    def _show_panel(self) -> None:
        result = self._api("sendMessage", {
            "chat_id": self.chat_id,
            "text": self._status_text(),
            "reply_markup": self._keyboard(),
        })
        self.panel_message_id = int(result["message_id"])
        LOG.info("Telegram START/STOP control panel is ready")

    def _update_panel(self) -> None:
        if self.panel_message_id is None:
            return
        try:
            self._api("editMessageText", {
                "chat_id": self.chat_id,
                "message_id": self.panel_message_id,
                "text": self._status_text(),
                "reply_markup": self._keyboard(),
            })
        except Exception as exc:
            LOG.warning("Could not update Telegram control panel: %s", exc)

    def _handle_update(self, update: dict) -> None:
        callback = update.get("callback_query")
        if not callback:
            return
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        callback_id = callback.get("id")
        data = callback.get("data")
        if str(chat.get("id", "")) != self.chat_id:
            if callback_id:
                try:
                    self._api("answerCallbackQuery", {
                        "callback_query_id": callback_id,
                        "text": "Unauthorized chat",
                        "show_alert": True,
                    })
                except Exception:
                    pass
            return

        if data == "scanner796_stop":
            self.enabled.clear()
            save_control_state(self.enabled.is_set())
            answer = "اسکن پس از پایان چرخه جاری متوقف می‌شود."
            LOG.warning("STOP SCAN received from the authorized Telegram chat")
        elif data == "scanner796_start":
            self.enabled.set()
            save_control_state(self.enabled.is_set())
            answer = "اسکن فعال شد؛ چرخه بعدی آغاز می‌شود."
            LOG.info("START SCAN received from the authorized Telegram chat")
        else:
            answer = "دستور ناشناخته"
        if callback_id:
            try:
                self._api("answerCallbackQuery", {
                    "callback_query_id": callback_id,
                    "text": answer,
                })
            except Exception as exc:
                LOG.warning("Could not answer Telegram callback: %s", exc)
        self._update_panel()

    def run(self) -> None:
        if not self.configured:
            LOG.warning("Telegram controls disabled: TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID missing")
            return
        while not self.stop_event.is_set() and self.panel_message_id is None:
            try:
                self._show_panel()
            except Exception as exc:
                LOG.warning("Could not initialize Telegram scan-control panel; retrying: %s", exc)
                self.stop_event.wait(10)

        while not self.stop_event.is_set():
            try:
                updates = self._api("getUpdates", {
                    "offset": self.offset,
                    "timeout": 25,
                    "allowed_updates": ["callback_query"],
                }, timeout=35)
                for update in updates:
                    self.offset = max(self.offset, int(update.get("update_id", 0)) + 1)
                    self._handle_update(update)
            except Exception as exc:
                if not self.stop_event.is_set():
                    LOG.warning("Telegram control polling error: %s", exc)
                    self.stop_event.wait(5)

    def stop(self) -> None:
        self.stop_event.set()


def load_control_state() -> bool:
    if not CONTROL_PATH.exists():
        return True
    try:
        data = json.loads(CONTROL_PATH.read_text(encoding="utf-8"))
        return bool(data.get("scan_enabled", True))
    except Exception as exc:
        LOG.warning("Could not read %s; defaulting to enabled: %s", CONTROL_PATH, exc)
        return True


def save_control_state(enabled: bool) -> None:
    with CONTROL_LOCK:
        CONTROL_PATH.parent.mkdir(parents=True, exist_ok=True)
        temporary = CONTROL_PATH.with_suffix(CONTROL_PATH.suffix + ".tmp")
        temporary.write_text(
            json.dumps({"scan_enabled": bool(enabled)}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary.replace(CONTROL_PATH)


def run_session() -> int:
    if not SCANNER_PATH.is_file():
        LOG.error("Scanner engine not found: %s", SCANNER_PATH)
        return 2

    enabled = threading.Event()
    if load_control_state():
        enabled.set()
    else:
        enabled.clear()
    save_control_state(enabled.is_set())

    control = TelegramScanControl(enabled)
    poller = threading.Thread(target=control.run, name="telegram-scan-control", daemon=True)
    poller.start()

    started_at = time.monotonic()
    deadline = started_at + SESSION_SECONDS
    cycle = 0
    child: subprocess.Popen | None = None

    def stop_child(signum, _frame):
        LOG.warning("Received signal %s; finishing the active cycle before exit", signum)
        # External termination is still handled by the workflow/OS. Telegram
        # STOP never terminates this child; it only prevents the next cycle.
        if child is not None and child.poll() is None:
            child.terminate()

    previous_sigint = signal.signal(signal.SIGINT, stop_child)
    previous_sigterm = signal.signal(signal.SIGTERM, stop_child)
    try:
        while time.monotonic() < deadline:
            if not enabled.is_set():
                LOG.info("Scanner 7.96 is PAUSED; waiting for Telegram START SCAN")
                while not enabled.wait(timeout=1):
                    if time.monotonic() >= deadline:
                        break
                if time.monotonic() >= deadline:
                    break

            cycle += 1
            cycle_started = time.monotonic()
            elapsed = cycle_started - started_at
            LOG.info(
                "Starting Scanner 7.96 cycle %d (session elapsed %.1f min; target start interval %ds)",
                cycle, elapsed / 60.0, SCAN_INTERVAL_SECONDS,
            )
            try:
                child = subprocess.Popen([sys.executable, "-u", str(SCANNER_PATH)])
                return_code = child.wait()
                if return_code == 0:
                    LOG.info("Scanner 7.96 cycle %d completed successfully", cycle)
                else:
                    LOG.error("Scanner 7.96 cycle %d exited with code %d; continuing", cycle, return_code)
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
                LOG.exception("Scanner 7.96 cycle %d could not be completed; continuing", cycle)
            finally:
                child = None

            # Do not begin another cycle if STOP arrived while this one ran.
            next_start = cycle_started + SCAN_INTERVAL_SECONDS
            while enabled.is_set() and time.monotonic() < min(next_start, deadline):
                time.sleep(min(1.0, min(next_start, deadline) - time.monotonic()))

        LOG.info(
            "Continuous session ended after %d scan cycles; scan_enabled=%s",
            cycle, enabled.is_set(),
        )
        return 0
    finally:
        save_control_state(enabled.is_set())
        control.stop()
        poller.join(timeout=3)
        signal.signal(signal.SIGINT, previous_sigint)
        signal.signal(signal.SIGTERM, previous_sigterm)


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        assert SCAN_INTERVAL_SECONDS == 120
        assert SESSION_MINUTES == 350
        assert SCANNER_PATH.name == "scanner.py"
        assert CONTROL_PATH.name == "scan_control.json"
        assert load_control_state() in (True, False)
        print("Scanner 7.96 Continuous Runner self-tests: OK")
        raise SystemExit(0)
    raise SystemExit(run_session())
