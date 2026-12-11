#!/usr/bin/env python3
"""Scanner 5: independent Kraken Futures scanner. No orders are ever placed."""
from __future__ import annotations
import argparse, concurrent.futures, json, logging, math, os, time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
BASE="https://futures.kraken.com"; INSTRUMENTS=f"{BASE}/derivatives/api/v3/instruments"; TICKERS=f"{BASE}/derivatives/api/v3/tickers"; CHARTS=f"{BASE}/api/charts/v1"
STATE_PATH=Path(os.getenv("STATE_PATH","state.json")); STATE_KEY="scanner5_v1"; REPORT_TZ=ZoneInfo("Asia/Tehran")
INTERVALS={"1m":60000,"5m":300000,"15m":900000,"1h":3600000}; CANDLE_LIMIT=500; IMPULSE_LENGTH=34; IMPULSE_SIGNAL_LENGTH=9; RSI_LENGTH=14; RSI_SIGNAL_LENGTH=9
WORKERS=max(4,min(20,int(os.getenv("SCAN_WORKERS","12")))); LOG=logging.getLogger("scanner5"); SESSION=requests.Session()
SESSION.headers.update({"User-Agent":"Scanner5-Kraken-Futures/1.0","Accept":"application/json"})
@dataclass(frozen=True)
class Candle:
    time:int; open:float; high:float; low:float; close:float; volume:float=0.0
def api(url,params=None):
    last=None
    for attempt in range(4):
        try:
            r=SESSION.get(url,params=params,timeout=25);r.raise_for_status();d=r.json()
            if isinstance(d,dict) and d.get("error"):raise RuntimeError(str(d["error"]))
            return d
        except Exception as e:last=e;time.sleep(.7*(attempt+1))
    raise RuntimeError(f"Kraken request failed: {url}: {last}")
def get_instruments():
    rows=api(INSTRUMENTS).get("instruments",[]);accepted={"futures_inverse","futures_vanilla","flexible_futures"}
    out=[str(x.get("symbol","")).upper() for x in rows if str(x.get("symbol","")) and str(x.get("type","")).lower() in accepted and x.get("tradeable") is not False and x.get("suspended") is not True]
    if not out:raise RuntimeError("Kraken returned no tradable Futures instruments")
    return sorted(set(out))
def get_tickers():return {str(x.get("symbol","")).upper():x for x in api(TICKERS).get("tickers",[]) if x.get("symbol")}
def fetch_candles(symbol,tf):
    interval=INTERVALS[tf];now=int(time.time()*1000);payload=api(f"{CHARTS}/trade/{symbol}/{tf}",{"count":CANDLE_LIMIT});unique={}
    for row in payload.get("candles",[]):
        try:
            stamp=int(float(row["time"]));stamp=stamp*1000 if stamp<10**12 else stamp
            c=Candle(stamp,float(row["open"]),float(row["high"]),float(row["low"]),float(row["close"]),float(row.get("volume",0) or 0))
            if not all(math.isfinite(v) for v in (c.open,c.high,c.low,c.close,c.volume)):continue
            if c.high<max(c.open,c.close,c.low) or c.low>min(c.open,c.close,c.high):continue
            if c.time+interval<=now:unique[c.time]=c
        except (KeyError,TypeError,ValueError,OverflowError):continue
    return [unique[k] for k in sorted(unique)]
def ema(values,period):
    out=[None]*len(values)
    if not values or period<1:return out
    a=2/(period+1);prev=float(values[0]);out[0]=prev
    for i in range(1,len(values)):prev=float(values[i])*a+prev*(1-a);out[i]=prev
    return out
def sma(values,period):
    out=[None]*len(values)
    for i in range(period-1,len(values)):
        w=values[i-period+1:i+1]
        if all(v is not None for v in w):out[i]=sum(float(v) for v in w)/period
    return out
def rsi(closes,length=RSI_LENGTH):
    out=[None]*len(closes)
    if len(closes)<=length:return out
    ch=[closes[i]-closes[i-1] for i in range(1,len(closes))];g=[max(x,0) for x in ch];l=[max(-x,0) for x in ch]
    ag=sum(g[:length])/length;al=sum(l[:length])/length;out[length]=100.0 if al==0 else 100-100/(1+ag/al)
    for i in range(length+1,len(closes)):
        ag=(ag*(length-1)+g[i-1])/length;al=(al*(length-1)+l[i-1])/length;out[i]=100.0 if al==0 else 100-100/(1+ag/al)
    return out
def rsi_signal_line(closes):
    raw=rsi(closes);valid=[float(x) for x in raw if x is not None];sig=ema(valid,RSI_SIGNAL_LENGTH)
    return [None]*(len(raw)-len(valid))+sig,raw
def smma(values,length):
    out=[None]*len(values)
    if len(values)<length:return out
    prev=sum(values[:length])/length;out[length-1]=prev
    for i in range(length,len(values)):prev=(prev*(length-1)+values[i])/length;out[i]=prev
    return out
def zlema(values,length):
    e1=ema(values,length);e2=ema([float(x) for x in e1],length)
    return [float(a)+(float(a)-float(b)) for a,b in zip(e1,e2)]
def impulse(candles):
    if not candles:return [],[]
    src=[(c.high+c.low+c.close)/3 for c in candles];hi=smma([c.high for c in candles],34);lo=smma([c.low for c in candles],34);mi=zlema(src,34);md=[]
    for i,v in enumerate(mi):
        if v is None or hi[i] is None or lo[i] is None:md.append(None)
        elif v>hi[i]:md.append(v-hi[i])
        elif v<lo[i]:md.append(v-lo[i])
        else:md.append(0.0)
    return md,sma(md,9)
def last_closed_cross(candles):
    md,sg=impulse(candles)
    for i in range(len(candles)-1,0,-1):
        if None in (md[i],sg[i],md[i-1],sg[i-1]):continue
        p=float(md[i-1])-float(sg[i-1]);c=float(md[i])-float(sg[i])
        if p<=0<c:return {"direction":"BUY","time":candles[i].time,"index":i}
        if p>=0>c:return {"direction":"SELL","time":candles[i].time,"index":i}
    return None
def signal_slope(candles):
    line,_=rsi_signal_line([c.close for c in candles]);v=[float(x) for x in line if x is not None]
    return 0 if len(v)<2 else 1 if v[-1]>v[-2] else -1 if v[-1]<v[-2] else 0
def market_context(candles):
    closes=[c.close for c in candles]
    if len(closes)<55:return {"direction":"نامشخص","stage":"داده ناکافی","rsi":None,"impulse":"نامشخص"}
    e20=ema(closes,20);e50=ema(closes,50)
    direction="صعودی" if closes[-1]>e20[-1] and e20[-1]>e50[-1] else "نزولی" if closes[-1]<e20[-1] and e20[-1]<e50[-1] else "رنج"
    rv=rsi(closes)[-1];md,sg=impulse(candles);imp="صعودی" if md[-1] is not None and sg[-1] is not None and md[-1]>sg[-1] else "نزولی" if md[-1] is not None and sg[-1] is not None and md[-1]<sg[-1] else "خنثی"
    stage="ابتدای روند" if direction!="رنج" and e20[-1] is not None and e20[-4] is not None and ((direction=="صعودی" and e20[-1]>e20[-4]) or (direction=="نزولی" and e20[-1]<e20[-4])) else "بازار خنثی" if direction=="رنج" else "میانه روند"
    return {"direction":direction,"stage":stage,"rsi":rv,"impulse":imp}
def load_state():
    try:
        d=json.loads(STATE_PATH.read_text());v=d.get(STATE_KEY,{})
        return v if isinstance(v,dict) else {}
    except Exception:return {}
def save_state(s):
    try:d=json.loads(STATE_PATH.read_text())
    except Exception:d={}
    if not isinstance(d,dict):d={}
    d[STATE_KEY]=s;STATE_PATH.parent.mkdir(parents=True,exist_ok=True);tmp=STATE_PATH.with_suffix(".tmp");tmp.write_text(json.dumps(d,ensure_ascii=False,indent=2)+"\n");tmp.replace(STATE_PATH)
def send_text(message):
    token=os.getenv("TELEGRAM_BOT_TOKEN","").strip();chat=os.getenv("TELEGRAM_CHAT_ID","").strip()
    if not token or not chat:LOG.warning("Telegram credentials are missing");return False
    try:
        r=SESSION.post(f"https://api.telegram.org/bot{token}/sendMessage",data={"chat_id":chat,"text":message,"disable_web_page_preview":True},timeout=60);r.raise_for_status();return bool(r.json().get("ok"))
    except Exception as e:LOG.warning("Telegram send failed: %s",e);return False
def fmt_price(v):
    try:return f"{float(v):.10g}"
    except Exception:return "N/A"
def analyze_symbol(symbol):
    try:
        h1=fetch_candles(symbol,"1h");m5=fetch_candles(symbol,"5m");m1=fetch_candles(symbol,"1m")
        if min(len(h1),len(m5),len(m1))<60:return symbol,{"error":"داده ناکافی"}
        cross=last_closed_cross(h1)
        if not cross:return symbol,{"cross":None}
        age=(len(h1)-1)-cross["index"]
        if age<0 or age>3:return symbol,{"cross":cross,"age":age}
        direction=cross["direction"];expected=1 if direction=="BUY" else -1
        slopes={"1h":signal_slope(h1),"5m":signal_slope(m5),"1m":signal_slope(m1)}
        return symbol,{"cross":cross,"age":age,"direction":direction,"slopes":slopes,"confirmed":all(x==expected for x in slopes.values()),"price":m1[-1].close}
    except Exception as e:LOG.warning("%s scan error: %s",symbol,e);return symbol,{"error":str(e)}
def context_text(symbol,ticker):
    cs=fetch_candles(symbol,"1h");ctx=market_context(cs)
    try:price=float(ticker.get("markPrice") or ticker.get("last") or ticker.get("lastPrice") or cs[-1].close)
    except Exception:price=cs[-1].close if cs else None
    return f"{symbol}: {ctx['direction']} / {ctx['stage']} | Impulse 1H: {ctx['impulse']} | RSI 1H: {ctx['rsi'] if ctx['rsi'] is not None else 'N/A'} | قیمت: {fmt_price(price)}"
def build_message(signals,state,tickers,manual=False):
    lines=[f"🔷 Scanner 5 | Kraken Futures | {datetime.now(REPORT_TZ):%Y-%m-%d %H:%M:%S} Tehran","موتور: تقاطع MD و Signal در Impulse MACD یک‌ساعته؛ اعتبار کندل تقاطع و سه کندل بسته بعدی؛ تأیید فقط شیب RSI Signal (EMA 9 روی RSI 14) در 1H/5m/1m.","","━━ BTC STATUS ━━"]
    for sym in ("PF_XBTUSD","PF_XAUTUSD"):
        try:txt=context_text(sym,tickers.get(sym,{}))
        except Exception as e:txt=f"{sym}: داده وضعیت در دسترس نیست ({e})"
        if sym=="PF_XAUTUSD":lines.extend(["","━━ XAUT / GOLD STATUS ━━"])
        lines.append(txt)
    lines.extend(["","━━ "+("DAILY SIGNAL HISTORY" if manual else "NEW SIGNALS")+" ━━"])
    if manual:
        lines.extend(["", "━━ LAST COMPLETED CYCLE ━━", f"نمادهای اسکن‌شده: {state.get('last_symbols_scanned',0)} | خطاهای داده: {state.get('last_data_errors',0)} | سیگنال‌های چرخه: {state.get('last_signals_count',0)}"])
        today=datetime.now(REPORT_TZ).date();items=[]
        for x in state.get("daily_signal_history",[]):
            try:
                dt=datetime.fromtimestamp(int(x["signal_time_ms"])/1000,tz=timezone.utc).astimezone(REPORT_TZ)
                if dt.date()==today:items.append((dt,x))
            except Exception:pass
        items.sort(key=lambda z:z[0])
        if not items:lines.append("امروز هنوز سیگنالی ثبت نشده است.")
        for dt,x in items:
            try:
                tk=tickers.get(x["symbol"],{});cur=float(tk.get("markPrice") or tk.get("last") or x["signal_price"]);entry=float(x["signal_price"])
                pct=(cur-entry)/entry*100*(1 if x["direction"]=="BUY" else -1);mark="🟢" if pct>=0 else "❌"
            except Exception:cur=None;pct=0;mark="⚪"
            lines.append(f"{dt:%H:%M:%S} | {x['symbol']} | {x['direction']} | ورود {fmt_price(x['signal_price'])} | فعلی {fmt_price(cur)} | {mark} {pct:+.2f}%")
    else:
        if not signals:lines.append("در این چرخه سیگنال تأییدشده‌ای وجود ندارد.")
        for x in signals:lines.append(f"🔵 {x['symbol']} {'🟢 BUY' if x['direction']=='BUY' else '🔴 SELL'} | قیمت {fmt_price(x['price'])} | سن تقاطع {x['age']} کندل | RSI Signal slopes: 1H {x['slopes']['1h']:+d} / 5m {x['slopes']['5m']:+d} / 1m {x['slopes']['1m']:+d}")
    return "\n".join(lines)
def run(manual_report=False,status_report=False):
    state=load_state();tickers=get_tickers()
    if manual_report:
        try:
            from scanner5_display import send_signal_charts
            todays=state.get("daily_signal_history",[])
            syms=["PF_XBTUSD","PF_XAUTUSD"]+[x.get("symbol") for x in todays if isinstance(x,dict) and x.get("symbol")]
            send_signal_charts(syms,todays)
        except Exception as e:LOG.warning("Manual report charts unavailable; text continues: %s",e)
        return 0 if send_text(build_message([],state,tickers,True)) else 1
    symbols=get_instruments();LOG.info("Scanning %d active Futures contracts",len(symbols));results={}
    with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        fs=[pool.submit(analyze_symbol,s) for s in symbols]
        for f in concurrent.futures.as_completed(fs):
            sym,d=f.result();results[sym]=d
    history=state.get("daily_signal_history",[]);history=history if isinstance(history,list) else []
    today=datetime.now(REPORT_TZ).date().isoformat()
    if state.get("daily_signal_history_date_tehran")!=today:history=[];state["daily_signal_history_date_tehran"]=today
    signals=[];keys=set(state.get("emitted_cross_keys",[]))
    for sym,d in results.items():
        if not d.get("confirmed"):continue
        c=d["cross"];key=f"{sym}|{d['direction']}|{c['time']}"
        if key in keys:continue
        item={"symbol":sym,"direction":d["direction"],"signal_time_ms":int(time.time()*1000),"signal_price":d["price"],"cross_time_ms":c["time"],"age":d["age"],"slopes":d["slopes"]}
        signals.append(item);history.append(item);keys.add(key)
    data_errors=sum(1 for x in results.values() if x.get("error"))
    state.update({"daily_signal_history":history[-1000:],"daily_signal_history_date_tehran":today,"emitted_cross_keys":list(keys)[-5000:],"last_cycle_at_ms":int(time.time()*1000),"last_symbols_scanned":len(symbols),"last_data_errors":data_errors,"last_signals_count":len(signals)})
    save_state(state)
    if signals or status_report:
        try:
            from scanner5_display import send_signal_charts
            send_signal_charts(["PF_XBTUSD","PF_XAUTUSD"]+[x["symbol"] for x in signals],signals)
        except Exception as e:LOG.warning("Charts unavailable; text report continues: %s",e)
        send_text(build_message(signals,state,tickers))
    return len(signals)
if __name__=="__main__":
    logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO"),format="%(asctime)s %(levelname)s %(message)s")
    p=argparse.ArgumentParser();p.add_argument("--manual-report",action="store_true");p.add_argument("--status-report",action="store_true");a=p.parse_args()
    try:raise SystemExit(0 if run(a.manual_report,a.status_report)>=0 else 1)
    except Exception:LOG.exception("Scanner 5 cycle failed");raise SystemExit(1)
