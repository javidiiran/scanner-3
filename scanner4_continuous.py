#!/usr/bin/env python3
"""Long-running Scanner 4 session and Telegram control polling."""
from __future__ import annotations

import json
import logging
import os
import signal
import sys
import tempfile
import threading
import time
from pathlib import Path

import scanner4_runner as app

LOG = logging.getLogger("scanner4-continuous")
CONTROL_PATH = Path(os.getenv("SCAN_CONTROL_PATH", "scan_control.json"))
SESSION_MINUTES = 350
CYCLE_SECONDS = 60


class TelegramControl:
    def __init__(self):
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.enabled = self._load_enabled()
        self.offset = 0
        self.thread = None

    def _load_enabled(self):
        try:
            return bool(json.loads(CONTROL_PATH.read_text(encoding="utf-8")).get("scan_enabled", True))
        except FileNotFoundError:
            return True
        except Exception:
            LOG.exception("Could not read scan-control state; defaulting to enabled")
            return True

    def _save_enabled(self):
        CONTROL_PATH.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="scanner4-control-", suffix=".tmp", dir=str(CONTROL_PATH.parent))
        os.close(fd)
        temp = Path(name)
        temp.write_text(json.dumps({"scan_enabled": self.enabled}, indent=2) + "\n", encoding="utf-8")
        temp.replace(CONTROL_PATH)

    def start(self):
        app.send_control_panel()
        self.thread = threading.Thread(target=self._poll, name="scanner4-telegram-control", daemon=True)
        self.thread.start()

    def _answer(self, callback_id, text):
        if callback_id:
            try:
                app._telegram_post("answerCallbackQuery", {
                    "callback_query_id": callback_id, "text": text,
                })
            except Exception:
                LOG.exception("Could not acknowledge Telegram callback")

    def _poll(self):
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = str(os.getenv("TELEGRAM_CHAT_ID", "").strip())
        if not token or not chat_id:
            LOG.warning("Telegram controls disabled: TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID missing")
            return
        url = f"https://api.telegram.org/bot{token}/getUpdates"
        while not self.stop_event.is_set():
            try:
                response = app.TG.post(url, json={
                    "offset": self.offset, "timeout": 10,
                    "allowed_updates": ["callback_query"],
                }, timeout=15)
                response.raise_for_status()
                result = response.json()
                if not result.get("ok"):
                    raise RuntimeError(f"Telegram getUpdates rejected: {result}")
                for update in result.get("result", []):
                    self.offset = max(self.offset, int(update.get("update_id", 0)) + 1)
                    self._handle_update(update, chat_id)
            except Exception:
                LOG.exception("Scanner 4 Telegram polling failed")
                self.stop_event.wait(5)

    def _handle_update(self, update, chat_id):
        callback = update.get("callback_query") or {}
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        if str(chat.get("id", "")) != chat_id:
            return
        action = str(callback.get("data") or "")
        answer = "درخواست ناشناخته"
        if action == "scanner4_start":
            was_enabled = self.enabled
            self.enabled = True
            self._save_enabled()
            answer = "اسکن فعال شد." if not was_enabled else "اسکن از قبل فعال است."
        elif action == "scanner4_stop":
            self.enabled = False
            self._save_enabled()
            answer = "پس از پایان چرخهٔ جاری متوقف می‌شود."
        elif action == "scanner4_manual_report":
            threading.Thread(target=app.send_manual_report, name="scanner4-manual-report", daemon=True).start()
            answer = "گزارش دستی در حال آماده‌سازی است."
        elif action == "scanner4_basket_list":
            threading.Thread(target=app.send_basket_list, name="scanner4-basket-list", daemon=True).start()
            answer = "فهرست سه سبد در حال ارسال است."
        elif action == "scanner4_clear_daily_signals":
            count = app.clear_daily_signals()
            answer = f"تاریخچهٔ امروز پاک شد: {count} سیگنال."
        elif action.startswith("scanner4_remove:"):
            parts = action.split(":", 2)
            if len(parts) == 3:
                removed, replacement = app.handle_remove(parts[1], parts[2])
                answer = (f"از سبد حذف شد؛ جایگزین: {replacement}" if replacement
                          else "از سبد حذف شد؛ جایگزین واجدشرایطی در رتبه‌بندی موجود نبود.") if removed else "نماد در این سبد پیدا نشد."
            else:
                answer = "دکمه قدیمی است؛ فهرست ارزها را دوباره باز کنید."
        self._answer(callback.get("id"), answer)

    def close(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=3)


def run_session():
    control = TelegramControl()
    control.start()
    deadline = time.monotonic() + SESSION_MINUTES * 60
    cycle = 0
    try:
        while time.monotonic() < deadline:
            if not control.enabled:
                time.sleep(5)
                continue
            cycle += 1
            started = time.monotonic()
            LOG.info("Scanner 4 cycle %d started", cycle)
            try:
                app.run_cycle()
            except Exception:
                LOG.exception("Scanner 4 cycle %d failed; will retry next cycle", cycle)
            elapsed = time.monotonic() - started
            pause = max(1.0, CYCLE_SECONDS - elapsed)
            if control.enabled and time.monotonic() < deadline:
                time.sleep(min(pause, max(0.0, deadline - time.monotonic())))
        LOG.info("Scanner 4 session ended after %d cycles", cycle)
        return 0
    finally:
        control.close()


def _self_test():
    assert SESSION_MINUTES == 350
    assert CYCLE_SECONDS == 60
    assert "scanner4_remove:" in TelegramControl._handle_update.__code__.co_consts
    assert "scanner4_clear_daily_signals" in TelegramControl._handle_update.__code__.co_consts
    assert "scanner4_manual_report" in TelegramControl._handle_update.__code__.co_consts
    assert "scanner4_basket_list" in TelegramControl._handle_update.__code__.co_consts
    print("Scanner 4 continuous runner self-tests: OK")


if __name__ == "__main__":
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s")
    if "--self-test" in sys.argv:
        _self_test()
        raise SystemExit(0)
    raise SystemExit(run_session())
