#!/usr/bin/env python3
"""Scanner 5 Telegram controls and continuous scheduler; no SMC sidecar."""
from __future__ import annotations
import json,logging,os,subprocess,sys,threading,time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
ROOT=Path(__file__).resolve().parent;CONTROL=ROOT/"scan_control.json";STATE=ROOT/"state.json";KEY="scanner5_v1";SCANNER=ROOT/"scanner.py"
LOG=logging.getLogger("scanner5-continuous");SESSION_MINUTES=350
def read_control():
    try:d=json.loads(CONTROL.read_text())
    except Exception:d={"scan_enabled":True}
    return d if isinstance(d,dict) else {"scan_enabled":True}
def write_control(d):
    tmp=CONTROL.with_suffix(".tmp");tmp.write_text(json.dumps(d,indent=2)+"\n");tmp.replace(CONTROL)
class TelegramControl:
    def __init__(self):
        self.token=os.getenv("TELEGRAM_BOT_TOKEN","").strip();self.chat=str(os.getenv("TELEGRAM_CHAT_ID","")).strip();self.base=f"https://api.telegram.org/bot{self.token}"
        self.enabled=bool(read_control().get("scan_enabled",True));self.offset=0;self.stop=threading.Event();self.manual=threading.Event();self.status=threading.Event();self.status.set();self.thread=None
    def api(self,m,p=None):
        r=requests.post(f"{self.base}/{m}",data=p or {},timeout=35);r.raise_for_status();return r.json()
    def panel(self):
        kb={"inline_keyboard":[[{"text":"▶ START SCAN","callback_data":"s5_start"},{"text":"■ STOP SCAN","callback_data":"s5_stop"}],[{"text":"📋 MANUAL DAILY REPORT","callback_data":"s5_manual"}],[{"text":"🗑 CLEAR TODAY SIGNALS","callback_data":"s5_clear"}]]}
        self.api("sendMessage",{"chat_id":self.chat,"text":f"Scanner 5 control panel — scan status: {'ENABLED' if self.enabled else 'DISABLED'}","reply_markup":json.dumps(kb)})
    def clear_history(self):
        try:d=json.loads(STATE.read_text())
        except Exception:d={}
        s=d.get(KEY,{})
        if not isinstance(s,dict):s={}
        n=len(s.get("daily_signal_history",[]));s["daily_signal_history"]=[];s["daily_signal_history_date_tehran"]=datetime.now(ZoneInfo("Asia/Tehran")).date().isoformat();d[KEY]=s
        tmp=STATE.with_suffix(".tmp");tmp.write_text(json.dumps(d,ensure_ascii=False,indent=2)+"\n");tmp.replace(STATE)
        self.manual.set()
        self.api("sendMessage",{"chat_id":self.chat,"text":f"Daily signal history cleared: {n}"})
    def handle(self,u):
        cb=u.get("callback_query") or {};msg=cb.get("message") or {}
        if str((msg.get("chat") or {}).get("id"))!=self.chat:return
        a=cb.get("data","")
        if a=="s5_start":
            was=self.enabled;self.enabled=True;write_control({"scan_enabled":True})
            if not was:self.status.set()
            self.api("sendMessage",{"chat_id":self.chat,"text":"Scanner 5 ENABLED; next cycle will send a complete status report"})
        elif a=="s5_stop":self.enabled=False;write_control({"scan_enabled":False});self.api("sendMessage",{"chat_id":self.chat,"text":"Scanner 5 DISABLED"})
        elif a=="s5_manual":self.manual.set();self.api("sendMessage",{"chat_id":self.chat,"text":"Manual report queued"})
        elif a=="s5_clear":self.clear_history()
        if cb.get("id"):
            try:self.api("answerCallbackQuery",{"callback_query_id":cb["id"]})
            except Exception:pass
    def poll(self):
        if not self.token or not self.chat:return
        try:
            r=requests.get(f"{self.base}/getUpdates",params={"offset":self.offset,"timeout":20,"allowed_updates":json.dumps(["callback_query"])},timeout=30);r.raise_for_status()
            for u in r.json().get("result",[]):self.offset=max(self.offset,int(u.get("update_id",0))+1);self.handle(u)
        except Exception as e:LOG.warning("Telegram polling: %s",e)
    def loop(self):
        while not self.stop.is_set():self.poll()
    def start(self):
        if self.token and self.chat:
            self.thread=threading.Thread(target=self.loop,daemon=True);self.thread.start()
            panel_sent=False
            for attempt in range(5):
                try:
                    self.panel();panel_sent=True;break
                except Exception as e:
                    LOG.warning("Control panel delivery attempt %d/5 failed: %s",attempt+1,e)
                    if attempt<4:time.sleep(5)
            if not panel_sent:LOG.error("Scanner 5 control panel could not be delivered after five attempts")
def due_daily():
    n=datetime.now(ZoneInfo("Asia/Tehran"))
    if n.hour!=23 or n.minute<50:return False
    try:d=json.loads(STATE.read_text());sent=d.get(KEY,{}).get("last_auto_daily_report")
    except Exception:sent=None
    return sent!=n.date().isoformat()
def mark_daily():
    try:d=json.loads(STATE.read_text())
    except Exception:d={}
    s=d.setdefault(KEY,{});s["last_auto_daily_report"]=datetime.now(ZoneInfo("Asia/Tehran")).date().isoformat()
    tmp=STATE.with_suffix(".tmp");tmp.write_text(json.dumps(d,ensure_ascii=False,indent=2)+"\n");tmp.replace(STATE)

def persist_runtime_state(force=False):
    """Persist meaningful Scanner 5 state changes to GitHub without interrupting scans."""
    if os.getenv("GITHUB_ACTIONS","").lower() != "true":
        return
    try:
        control_dirty = subprocess.run(
            ["git","diff","--quiet","--","scan_control.json"], cwd=ROOT, check=False
        ).returncode != 0
        if not force and not control_dirty:
            try:
                state=json.loads(STATE.read_text()).get(KEY,{})
                if int(state.get("last_signals_count",0) or 0) <= 0:
                    return
            except Exception:
                return
        subprocess.run(["git","config","user.name","github-actions[bot]"],cwd=ROOT,check=True)
        subprocess.run(["git","config","user.email","41898282+github-actions[bot]@users.noreply.github.com"],cwd=ROOT,check=True)
        subprocess.run(["git","add","state.json","scan_control.json"],cwd=ROOT,check=True)
        staged=subprocess.run(["git","diff","--cached","--quiet"],cwd=ROOT,check=False)
        if staged.returncode != 0:
            subprocess.run(["git","commit","-m","Persist Scanner 5 runtime state"],cwd=ROOT,check=True,timeout=60)
        subprocess.run(["git","fetch","origin","main"],cwd=ROOT,check=True,timeout=60)
        rebase=subprocess.run(["git","rebase","origin/main"],cwd=ROOT,check=False,timeout=120)
        if rebase.returncode:
            subprocess.run(["git","rebase","--abort"],cwd=ROOT,check=False)
            LOG.error("Could not rebase Scanner 5 state onto main; preserving local commit for retry")
            return
        pushed=subprocess.run(["git","push","origin","HEAD:main"],cwd=ROOT,check=False,timeout=120)
        if pushed.returncode:
            LOG.error("Scanner 5 state push failed; next signal/manual persistence will retry")
    except Exception:
        LOG.exception("Scanner 5 state persistence failed; scanning continues")

def run_session():
    ctl=TelegramControl();ctl.start();deadline=time.time()+SESSION_MINUTES*60
    while time.time()<deadline and not ctl.stop.is_set():
        manual=ctl.manual.is_set();scheduled=due_daily();status=ctl.status.is_set()
        if manual:ctl.manual.clear()
        if status and ctl.enabled:ctl.status.clear()
        if ctl.enabled or manual or scheduled:
            cmd=[sys.executable,"-u",str(SCANNER)]
            if manual or scheduled:cmd.append("--manual-report")
            elif status:cmd.append("--status-report")
            r=None
            try:
                r=subprocess.run(cmd,cwd=ROOT,timeout=3300)
                LOG.info("Scanner 5 cycle exit code %s",r.returncode)
            except Exception:
                LOG.exception("Scanner 5 child failed")
            if scheduled and r is not None and r.returncode==0:mark_daily()
            persist_runtime_state(force=manual or scheduled)
        else:
            LOG.info("Scanner 5 paused; waiting for START or manual report")
            persist_runtime_state(force=False)
        for _ in range(60):
            if time.time()>=deadline or ctl.stop.is_set():break
            if ctl.manual.wait(1):break
    ctl.stop.set()
    if ctl.thread:ctl.thread.join(timeout=3)
    return 0
if __name__=="__main__":
    logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO"),format="%(asctime)s %(levelname)s %(message)s");raise SystemExit(run_session())
