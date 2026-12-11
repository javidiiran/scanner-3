#!/usr/bin/env python3
"""Scanner 5 Telegram controls and independent scan/report scheduler."""
from __future__ import annotations
import json, logging, os, subprocess, sys, threading, time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import requests

ROOT=Path(__file__).resolve().parent
CONTROL=ROOT/"scan_control.json"
STATE=ROOT/"state.json"
DAILY_STATE=ROOT/"daily_report_state.json"
KEY="scanner5_v1"
SCANNER=ROOT/"scanner.py"
LOG=logging.getLogger("scanner5-continuous")
SESSION_MINUTES=350
TEHRAN=ZoneInfo("Asia/Tehran")


def read_control():
    try:
        data=json.loads(CONTROL.read_text())
        return data if isinstance(data,dict) else {"scan_enabled":True}
    except Exception:
        return {"scan_enabled":True}


def write_control(data):
    tmp=CONTROL.with_suffix(".tmp")
    tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2)+"\n")
    tmp.replace(CONTROL)


class TelegramControl:
    def __init__(self):
        self.token=os.getenv("TELEGRAM_BOT_TOKEN","").strip()
        self.chat=str(os.getenv("TELEGRAM_CHAT_ID","")).strip()
        self.base=f"https://api.telegram.org/bot{self.token}"
        self.enabled=bool(read_control().get("scan_enabled",True))
        self.offset=0
        self.stop=threading.Event()
        self.manual=threading.Event()
        self.status=threading.Event()
        self.status.set()
        self.state_dirty=threading.Event()
        self.thread=None

    def api(self,method,params=None):
        response=requests.post(f"{self.base}/{method}",data=params or {},timeout=35)
        response.raise_for_status()
        payload=response.json()
        if not payload.get("ok"):
            raise RuntimeError(f"Telegram {method} returned ok=false")
        return payload

    def panel(self):
        keyboard={"inline_keyboard":[
            [{"text":"▶ START SCAN","callback_data":"s5_start"},
             {"text":"■ STOP SCAN","callback_data":"s5_stop"}],
            [{"text":"📋 MANUAL DAILY REPORT","callback_data":"s5_manual"}],
            [{"text":"🗑 CLEAR TODAY SIGNALS","callback_data":"s5_clear"}]
        ]}
        self.api("sendMessage",{"chat_id":self.chat,
            "text":f"Scanner 5 control panel — scan status: {'ENABLED' if self.enabled else 'DISABLED'}",
            "reply_markup":json.dumps(keyboard,ensure_ascii=False)})

    def clear_history(self):
        try:
            data=json.loads(STATE.read_text())
            if not isinstance(data,dict):data={}
        except Exception:
            data={}
        state=data.get(KEY,{})
        if not isinstance(state,dict):state={}
        count=len(state.get("daily_signal_history",[]))
        state["daily_signal_history"]=[]
        state["daily_signal_history_date_tehran"]=datetime.now(TEHRAN).date().isoformat()
        data[KEY]=state
        tmp=STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2)+"\n")
        tmp.replace(STATE)
        self.state_dirty.set()
        self.manual.set()
        self.api("sendMessage",{"chat_id":self.chat,
            "text":f"Daily signal history cleared: {count}"})

    def handle(self,update):
        callback=update.get("callback_query") or {}
        message=callback.get("message") or {}
        if str((message.get("chat") or {}).get("id"))!=self.chat:
            return
        action=callback.get("data","")
        if action=="s5_start":
            was_enabled=self.enabled
            self.enabled=True
            write_control({"scan_enabled":True})
            self.state_dirty.set()
            if not was_enabled:
                self.status.set()
                response="Scanner 5 ENABLED; a full status report will be sent in the next scan cycle."
            else:
                response="Scanner 5 is already ENABLED; no duplicate startup report was queued."
            self.api("sendMessage",{"chat_id":self.chat,"text":response})
        elif action=="s5_stop":
            self.enabled=False
            write_control({"scan_enabled":False})
            self.state_dirty.set()
            self.api("sendMessage",{"chat_id":self.chat,"text":"Scanner 5 DISABLED; the active scan will be stopped."})
        elif action=="s5_manual":
            self.manual.set()
            self.api("sendMessage",{"chat_id":self.chat,"text":"Manual daily report queued; it runs independently of the market scan."})
        elif action=="s5_clear":
            self.clear_history()
        if callback.get("id"):
            try:self.api("answerCallbackQuery",{"callback_query_id":callback["id"]})
            except Exception:pass

    def poll(self):
        if not self.token or not self.chat:
            return
        try:
            response=requests.get(f"{self.base}/getUpdates",
                params={"offset":self.offset,"timeout":20,
                        "allowed_updates":json.dumps(["callback_query"])},timeout=30)
            response.raise_for_status()
            for update in response.json().get("result",[]):
                self.offset=max(self.offset,int(update.get("update_id",0))+1)
                self.handle(update)
        except Exception as exc:
            LOG.warning("Telegram polling: %s",exc)

    def loop(self):
        while not self.stop.is_set():
            self.poll()

    def start(self):
        if not self.token or not self.chat:
            LOG.warning("Telegram credentials are missing; control panel is disabled")
            return
        self.thread=threading.Thread(target=self.loop,daemon=True)
        self.thread.start()
        for attempt in range(5):
            try:
                self.panel()
                return
            except Exception as exc:
                LOG.warning("Control panel delivery attempt %d/5 failed: %s",attempt+1,exc)
                if attempt<4:time.sleep(5)
        LOG.error("Scanner 5 control panel could not be delivered after five attempts")


def daily_report_sent(day):
    try:
        data=json.loads(DAILY_STATE.read_text())
        return data.get("last_auto_daily_report")==day
    except Exception:
        return False


def due_daily(now=None):
    now=now or datetime.now(TEHRAN)
    day=now.date().isoformat()
    return now.hour==23 and now.minute>=50 and not daily_report_sent(day)


def mark_daily(day=None):
    day=day or datetime.now(TEHRAN).date().isoformat()
    try:
        data=json.loads(DAILY_STATE.read_text())
        if not isinstance(data,dict):data={}
    except Exception:
        data={}
    data["last_auto_daily_report"]=day
    tmp=DAILY_STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2)+"\n")
    tmp.replace(DAILY_STATE)


def persist_runtime_state(force=False):
    """Persist scanner state, controls and daily-report receipt to the repository."""
    if os.getenv("GITHUB_ACTIONS","").lower()!="true":
        return
    try:
        control_dirty=subprocess.run(["git","diff","--quiet","--","scan_control.json"],
            cwd=ROOT,check=False).returncode!=0
        daily_dirty=subprocess.run(["git","diff","--quiet","--","daily_report_state.json"],
            cwd=ROOT,check=False).returncode!=0
        archive_status=subprocess.run(["git","status","--porcelain","--","reports"],
            cwd=ROOT,check=True,capture_output=True,text=True)
        archive_dirty=bool(archive_status.stdout.strip())
        if not force and not control_dirty and not daily_dirty and not archive_dirty:
            try:
                state=json.loads(STATE.read_text()).get(KEY,{})
                if int(state.get("last_signals_count",0) or 0)<=0:
                    return
            except Exception:
                return
        subprocess.run(["git","config","user.name","github-actions[bot]"],cwd=ROOT,check=True)
        subprocess.run(["git","config","user.email","41898282+github-actions[bot]@users.noreply.github.com"],cwd=ROOT,check=True)
        add_paths=["state.json","scan_control.json","daily_report_state.json"]
        if (ROOT/"reports").exists():
            add_paths.append("reports")
        subprocess.run(["git","add",*add_paths],cwd=ROOT,check=True)
        staged=subprocess.run(["git","diff","--cached","--quiet"],cwd=ROOT,check=False)
        if staged.returncode!=0:
            subprocess.run(["git","commit","-m","Persist Scanner 5 runtime state"],cwd=ROOT,check=True,timeout=60)
        subprocess.run(["git","fetch","origin","main"],cwd=ROOT,check=True,timeout=60)
        rebase=subprocess.run(["git","rebase","origin/main"],cwd=ROOT,check=False,timeout=120)
        if rebase.returncode:
            subprocess.run(["git","rebase","--abort"],cwd=ROOT,check=False)
            LOG.error("Could not rebase Scanner 5 runtime state onto main; preserving local commit for retry")
            return
        pushed=subprocess.run(["git","push","origin","HEAD:main"],cwd=ROOT,check=False,timeout=120)
        if pushed.returncode:
            LOG.error("Scanner 5 runtime state push failed; next state change will retry")
    except Exception:
        LOG.exception("Scanner 5 state persistence failed; scanning continues")


def _launch(args):
    return subprocess.Popen([sys.executable,"-u",str(SCANNER)]+args,cwd=ROOT)


def _stop_process(process,label):
    if process is None or process.poll() is not None:
        return
    LOG.info("Stopping %s process",label)
    process.terminate()
    try:process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def run_session():
    control=TelegramControl()
    control.start()
    deadline=time.monotonic()+SESSION_MINUTES*60
    scan_process=None
    manual_process=None
    daily_process=None
    daily_process_day=None
    daily_retry_after=0.0
    scan_retry_after=0.0
    try:
        while time.monotonic()<deadline and not control.stop.is_set():
            if control.state_dirty.is_set():
                control.state_dirty.clear()
                persist_runtime_state(force=True)

            if control.manual.is_set():
                control.manual.clear()
                if manual_process is None or manual_process.poll() is not None:
                    manual_process=_launch(["--manual-report"])
                    LOG.info("Independent manual report started")
                else:
                    LOG.info("Manual report already running; duplicate request coalesced")

            now=datetime.now(TEHRAN)
            today=now.date().isoformat()
            if daily_process is None and time.monotonic()>=daily_retry_after and due_daily(now):
                daily_process_day=today
                if manual_process is not None and manual_process.poll() is None:
                    daily_process=manual_process
                    LOG.info("The active manual report will also satisfy the 23:50 daily report")
                else:
                    daily_process=_launch(["--manual-report"])
                    LOG.info("Independent 23:50 Tehran daily report started for %s",today)

            if manual_process is not None and manual_process.poll() is not None:
                code=manual_process.returncode
                LOG.info("Manual report finished with exit code %s",code)
                persist_runtime_state(force=True)
                manual_process=None

            if daily_process is not None and daily_process.poll() is not None:
                code=daily_process.returncode
                LOG.info("23:50 daily report finished with exit code %s",code)
                if code==0:
                    mark_daily(daily_process_day)
                    persist_runtime_state(force=True)
                    daily_retry_after=0.0
                else:
                    daily_retry_after=time.monotonic()+60
                    LOG.error("Daily report failed; retrying in 60 seconds")
                daily_process=None
                daily_process_day=None

            if control.enabled and scan_process is None and time.monotonic()>=scan_retry_after:
                args=["--status-report"] if control.status.is_set() else []
                if args:control.status.clear()
                scan_process=_launch(args)
                LOG.info("Market scan cycle started%s", " with status report" if args else "")
            elif not control.enabled and scan_process is not None:
                _stop_process(scan_process,"market scan")
                scan_process=None
                persist_runtime_state(force=True)

            if scan_process is not None and scan_process.poll() is not None:
                code=scan_process.returncode
                LOG.info("Market scan cycle finished with exit code %s",code)
                scan_process=None
                if code!=0:
                    control.status.set()
                    scan_retry_after=time.monotonic()+30
                    LOG.error("Scan cycle failed; retrying with a status report in 30 seconds")
                else:
                    scan_retry_after=0.0
                persist_runtime_state(force=False)

            time.sleep(1)

        return 0
    finally:
        _stop_process(scan_process,"market scan")
        _stop_process(manual_process,"manual report")
        _stop_process(daily_process,"daily report")
        control.stop.set()
        if control.thread:
            control.thread.join(timeout=3)


if __name__=="__main__":
    logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO"),
        format="%(asctime)s %(levelname)s %(message)s")
    raise SystemExit(run_session())
