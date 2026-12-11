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
STATE_PATH=Path(os.getenv("STATE_PATH","state.json")); STATE_KEY="scanner5_v1"; REPORT_TZ=ZoneInfo("Asia/Tehran"); ENGINE_VERSION="scanner5-dual-smc-v4"
INTERVALS={"1m":60000,"5m":300000,"15m":900000,"30m":1800000,"1h":3600000,"4h":14400000,"1d":86400000}; CANDLE_LIMIT=500; IMPULSE_LENGTH=34; IMPULSE_SIGNAL_LENGTH=9; RSI_LENGTH=14; RSI_SIGNAL_LENGTH=9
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
    ag=sum(g[:length])/length;al=sum(l[:length])/length;out[length]=50.0 if ag==0 and al==0 else 100.0 if al==0 else 100-100/(1+ag/al)
    for i in range(length+1,len(closes)):
        ag=(ag*(length-1)+g[i-1])/length;al=(al*(length-1)+l[i-1])/length;out[i]=50.0 if ag==0 and al==0 else 100.0 if al==0 else 100-100/(1+ag/al)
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
def emitted_cross_key(symbol,direction,cross_time):
    return f"{symbol}|{direction}|{int(cross_time)}|{ENGINE_VERSION}"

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
    if not token or not chat:
        LOG.warning("Telegram credentials are missing");return False
    # Telegram text messages are limited to 4096 characters. Split at line
    # boundaries so a broad Futures scan cannot lose its report to one 400.
    chunks=[];current=""
    for line in str(message).splitlines() or [""]:
        pieces=[line[i:i+3500] for i in range(0,len(line),3500)] or [""]
        for piece in pieces:
            candidate=piece if not current else current+"\n"+piece
            if len(candidate)>3800 and current:
                chunks.append(current);current=piece
            else:current=candidate
    if current:chunks.append(current)
    for index,chunk in enumerate(chunks,1):
        try:
            response=SESSION.post(f"https://api.telegram.org/bot{token}/sendMessage",
                data={"chat_id":chat,"text":chunk,"disable_web_page_preview":True},timeout=60)
            response.raise_for_status()
            if not response.json().get("ok"):raise RuntimeError("Telegram sendMessage returned ok=false")
        except Exception as exc:
            LOG.warning("Telegram report chunk %d/%d failed: %s",index,len(chunks),exc)
            return False
    return True

def fmt_price(v):
    try:
        value=float(v)
        return f"{value:.10g}" if math.isfinite(value) and value>0 else "N/A"
    except Exception:return "N/A"

def ticker_price(ticker):
    for key in ("markPrice","last","lastPrice"):
        try:
            value=float(ticker.get(key))
            if math.isfinite(value) and value>0:return value
        except (TypeError,ValueError):
            continue
    return None
def latest_confirmed_smc_box(candles_15m):
    """Return the newest closed/confirmed 15m SMC order block (internal or swing)."""
    if len(candles_15m)<202:
        return None
    from scanner5_display import (
        _smc_build_order_blocks, SMC_INTERNAL_LENGTH, SMC_SWING_LENGTH
    )
    boxes=[]
    boxes.extend(_smc_build_order_blocks(
        candles_15m, SMC_INTERNAL_LENGTH, "internal", return_latest=True))
    boxes.extend(_smc_build_order_blocks(
        candles_15m, SMC_SWING_LENGTH, "swing", return_latest=True))
    confirmed=[(kind,ob) for kind,ob in boxes
               if 0<=ob.created_index<len(candles_15m)]
    if not confirmed:
        return None
    kind,ob=max(confirmed,key=lambda pair:pair[1].created_index)
    return {"bias":int(ob.bias),"kind":kind,
            "created_time":int(candles_15m[ob.created_index].time)}

def analyze_symbol(symbol,btc_smc,btc_context=None):
    trace={}
    def record(name,passed):
        trace[name]={"entered":True,"passed":bool(passed)}
    try:
        h1=fetch_candles(symbol,"1h");m5=fetch_candles(symbol,"5m");m1=fetch_candles(symbol,"1m")
        if min(len(h1),len(m5),len(m1))<60:
            return symbol,{"error":"داده ناکافی","filter_trace":trace}
        cross=last_closed_cross(h1)
        cross_source="symbol"
        age=None
        # BTC golden-time exception: aligned altcoins may enter the remaining
        # mandatory filters without an independent 1h cross of their own.
        if (symbol not in ("PF_XBTUSD","PF_XAUTUSD")
                and isinstance(btc_context,dict) and btc_context.get("golden")
                and isinstance(btc_context.get("cross"),dict)
                and btc_context.get("direction") in ("BUY","SELL")):
            md,sg=impulse(h1)
            live_direction=("BUY" if md and sg and md[-1] is not None and sg[-1] is not None and md[-1]>sg[-1]
                            else "SELL" if md and sg and md[-1] is not None and sg[-1] is not None and md[-1]<sg[-1]
                            else None)
            if live_direction==btc_context["direction"]:
                cross={"direction":live_direction,"time":btc_context["cross"]["time"],
                       "index":max(0,(len(h1)-1)-int(btc_context.get("age",0)))}
                age=int(btc_context.get("age",0))
                cross_source="btc_golden_impulse_alignment"
        if cross_source=="symbol":
            if not cross:
                return symbol,{"cross":None,"filter_trace":trace}
            age=(len(h1)-1)-cross["index"]
            if age<0 or age>5:
                return symbol,{"cross":cross,"age":age,"filter_trace":trace}
        direction=cross["direction"];expected=1 if direction=="BUY" else -1
        # The three timeframe slopes are one combined RSI-signal filter.
        record("rsi_slope",False)
        slopes={"1h":signal_slope(h1),"5m":signal_slope(m5),"1m":signal_slope(m1)}
        slope_confirmed=all(value==expected for value in slopes.values())
        base={"cross":cross,"age":age,"direction":direction,"slopes":slopes,
              "cross_source":cross_source,
              "golden_btc_bypass":cross_source=="btc_golden_impulse_alignment",
              "slope_confirmed":slope_confirmed,"price":m1[-1].close,
              "filter_trace":trace}
        record("rsi_slope",slope_confirmed)
        if not slope_confirmed:
            return symbol,{**base,"confirmed":False}
        # Stage 2: newest active 15m SMC block of this symbol.
        record("symbol_smc",False)
        from scanner5_display import _smc_recent_opposite_touch
        if symbol=="PF_XBTUSD":
            # For BTC itself, the symbol-level BTC SMC check reuses the already
            # fetched BTC context; no duplicate 15m request is needed.
            m15=None
            symbol_smc=btc_smc
        else:
            m15=fetch_candles(symbol,"15m")
            symbol_smc=latest_confirmed_smc_box(m15)
        symbol_smc_confirmed=(symbol_smc is not None and symbol_smc.get("bias")==expected)
        record("symbol_smc",symbol_smc_confirmed)
        base.update({"smc":symbol_smc,"symbol_smc_confirmed":symbol_smc_confirmed})
        if not symbol_smc_confirmed:
            return symbol,{**base,"confirmed":False}
        # Stage 3: last five closed candles of this symbol must not touch
        # any active opposing 15m SMC block.
        record("symbol_no_opposite_touch",False)
        if symbol=="PF_XBTUSD":
            symbol_counter_touch=(btc_smc or {}).get("opposite_touch_by_direction",{}).get(direction)
        else:
            symbol_counter_touch=_smc_recent_opposite_touch(m15,expected,5)
        symbol_clear=(symbol_counter_touch is False)
        record("symbol_no_opposite_touch",symbol_clear)
        base.update({"symbol_counter_smc_touch":symbol_counter_touch,
                     "symbol_smc_clear":symbol_clear})
        if not symbol_clear:
            return symbol,{**base,"confirmed":False}
        # Stage 4: BTC's newest active 15m SMC block is checked independently.
        record("btc_smc_direction",False)
        btc_smc_direction_confirmed=(btc_smc is not None and btc_smc.get("bias")==expected)
        record("btc_smc_direction",btc_smc_direction_confirmed)
        base.update({"btc_smc":btc_smc,
                     "btc_smc_direction_confirmed":btc_smc_direction_confirmed})
        if not btc_smc_direction_confirmed:
            return symbol,{**base,"confirmed":False}
        # Stage 5: BTC's last five closed candles must not touch opposing blocks.
        record("btc_no_opposite_touch",False)
        touch_by_direction=(btc_smc or {}).get("opposite_touch_by_direction",{})
        btc_counter_touch=touch_by_direction.get(direction)
        btc_clear=(btc_counter_touch is False)
        record("btc_no_opposite_touch",btc_clear)
        base.update({"btc_counter_smc_touch":btc_counter_touch,
                     "btc_smc_confirmed":btc_clear,
                     "smc_confirmed":btc_clear})
        return symbol,{**base,"confirmed":btc_clear}
    except Exception as e:
        LOG.warning("%s scan error: %s",symbol,e)
        return symbol,{"error":str(e),"filter_trace":trace}

def market_metrics(symbol,ticker):
    """Closed-candle 1h metrics: rolling 24h change, last completed hour, and RSI(14)."""
    try:
        candles=fetch_candles(symbol,"1h")
        closes=[c.close for c in candles]
        rsi_values_now=rsi(closes)
        current=ticker_price(ticker) or (closes[-1] if closes else None)
        daily=((closes[-1]/closes[-25])-1.0)*100.0 if len(closes)>=25 and closes[-25] else None
        hourly=((closes[-1]/closes[-2])-1.0)*100.0 if len(closes)>=2 and closes[-2] else None
        rsi_now=float(rsi_values_now[-1]) if rsi_values_now and rsi_values_now[-1] is not None else None
        return {"candles":candles,"daily_change":daily,"hourly_change":hourly,
                "rsi_1h":rsi_now,"price":current}
    except Exception as exc:
        LOG.warning("Market metrics unavailable for %s: %s",symbol,exc)
        return {"candles":[],"daily_change":None,"hourly_change":None,"rsi_1h":None,"price":ticker_price(ticker)}

def fmt_change(value):
    return f"{float(value):+.2f}%" if value is not None and math.isfinite(float(value)) else "N/A"

def market_metrics_text(symbol,ticker):
    metrics=market_metrics(symbol,ticker)
    rsi_text=f"{metrics['rsi_1h']:.1f}" if metrics["rsi_1h"] is not None else "N/A"
    return (f"روزانه {fmt_change(metrics['daily_change'])} | "
            f"ساعتی {fmt_change(metrics['hourly_change'])} | RSI 1H {rsi_text}")

def bitcoin_impulse_context(candles=None):
    """Snapshot BTC's latest closed 1h Impulse MACD cross and its age."""
    cs=candles if candles is not None else fetch_candles("PF_XBTUSD","1h")
    cross=last_closed_cross(cs)
    if not cross:
        return {"cross":None,"direction":None,"age":None,"golden":False}
    age=max(0,(len(cs)-1)-cross["index"])
    return {"cross":cross,"direction":cross["direction"],"age":age,
            "golden":0<=age<=5}

def is_golden_signal(direction,btc_context):
    return bool(isinstance(btc_context,dict) and btc_context.get("golden")
                and direction==btc_context.get("direction"))

def context_text(symbol,ticker):
    metrics=market_metrics(symbol,ticker)
    cs=metrics["candles"]
    phase=analyze_hourly_market_phase(cs)
    cross_status=""
    if symbol=="PF_XBTUSD":
        cross=last_closed_cross(cs)
        if cross:
            age=max(0,(len(cs)-1)-cross["index"])
            validity="در پنجره پنج‌ساعته" if age<=5 else "خارج از پنجره"
            cross_status=(f" | تقاطع آخر Impulse MACD 1H: جهت {cross['direction']} | "
                          f"کندل‌های عبوری از تقاطع: {age} ({validity})")
        else:
            cross_status=" | تقاطع آخر Impulse MACD 1H: یافت نشد"
    return f"{symbol}: {compact_hourly_market_label(phase)} | {market_metrics_text(symbol,ticker)}{cross_status}"
ADX_LENGTH=14
EXHAUSTION_RSI_LENGTH=14
rsi_values = rsi

def rolling_extreme(values: list[float], length: int, highest: bool) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    fn = max if highest else min
    for i in range(length - 1, len(values)):
        out[i] = fn(values[i - length + 1:i + 1])
    return out

def adx_values(candles: list[Candle], length: int = ADX_LENGTH) -> list[float | None]:
    """Calculate standard Wilder ADX from the supplied candle timeframe."""
    n = len(candles)
    result: list[float | None] = [None] * n
    if n < (2 * length):
        return result

    plus_dm: list[float] = [0.0] * n
    minus_dm: list[float] = [0.0] * n
    true_range: list[float] = [0.0] * n
    for i in range(1, n):
        up_move = candles[i].high - candles[i - 1].high
        down_move = candles[i - 1].low - candles[i].low
        plus_dm[i] = up_move if up_move > down_move and up_move > 0 else 0.0
        minus_dm[i] = down_move if down_move > up_move and down_move > 0 else 0.0
        true_range[i] = max(
            candles[i].high - candles[i].low,
            abs(candles[i].high - candles[i - 1].close),
            abs(candles[i].low - candles[i - 1].close),
        )

    smoothed_tr: list[float | None] = [None] * n
    smoothed_plus: list[float | None] = [None] * n
    smoothed_minus: list[float | None] = [None] * n
    first = length
    smoothed_tr[first] = sum(true_range[1:first + 1])
    smoothed_plus[first] = sum(plus_dm[1:first + 1])
    smoothed_minus[first] = sum(minus_dm[1:first + 1])
    for i in range(first + 1, n):
        smoothed_tr[i] = float(smoothed_tr[i - 1]) - float(smoothed_tr[i - 1]) / length + true_range[i]
        smoothed_plus[i] = float(smoothed_plus[i - 1]) - float(smoothed_plus[i - 1]) / length + plus_dm[i]
        smoothed_minus[i] = float(smoothed_minus[i - 1]) - float(smoothed_minus[i - 1]) / length + minus_dm[i]

    dx: list[float | None] = [None] * n
    for i in range(first, n):
        tr = smoothed_tr[i]
        if tr is None:
            continue
        if tr == 0:
            dx[i] = 0.0
            continue
        pdi = 100.0 * float(smoothed_plus[i]) / tr
        mdi = 100.0 * float(smoothed_minus[i]) / tr
        denominator = pdi + mdi
        dx[i] = 100.0 * abs(pdi - mdi) / denominator if denominator else 0.0

    seed_index = 2 * length - 1
    if seed_index >= n or any(v is None for v in dx[first:seed_index + 1]):
        return result
    result[seed_index] = sum(float(v) for v in dx[first:seed_index + 1]) / length
    for i in range(seed_index + 1, n):
        if dx[i] is not None and result[i - 1] is not None:
            result[i] = ((float(result[i - 1]) * (length - 1)) + float(dx[i])) / length
    return result

def _wma(values: list[float], length: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    denom = length * (length + 1) / 2
    for i in range(length - 1, len(values)):
        window = values[i-length+1:i+1]
        out[i] = sum(v * (j + 1) for j, v in enumerate(window)) / denom
    return out

def _rolling_mean_deviation(values: list[float], length: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    for i in range(length - 1, len(values)):
        window = values[i-length+1:i+1]
        mean = sum(window) / length
        out[i] = sum(abs(v - mean) for v in window) / length
    return out

def _rolling_midpoint(candles: list[Candle], length: int) -> list[float | None]:
    highs = rolling_extreme([c.high for c in candles], length, True)
    lows = rolling_extreme([c.low for c in candles], length, False)
    return [((float(h) + float(l)) / 2.0) if h is not None and l is not None else None
            for h, l in zip(highs, lows)]

def _stoch_series(candles: list[Candle], length: int = 14) -> list[float | None]:
    out: list[float | None] = [None] * len(candles)
    for i in range(length - 1, len(candles)):
        highest = max(c.high for c in candles[i-length+1:i+1])
        lowest = min(c.low for c in candles[i-length+1:i+1])
        span = highest - lowest
        out[i] = None if span == 0 else 100.0 * (candles[i].close - lowest) / span
    return out

def _stoch_rsi_series(closes: list[float], rsi_length: int = 14,
                      stoch_length: int = 14) -> list[float | None]:
    rsis = rsi(closes, rsi_length)
    out: list[float | None] = [None] * len(closes)
    for i in range(len(closes)):
        if i < stoch_length - 1:
            continue
        window = rsis[i-stoch_length+1:i+1]
        if any(v is None for v in window):
            continue
        low, high = min(float(v) for v in window), max(float(v) for v in window)
        out[i] = None if high == low else 100.0 * (float(rsis[i]) - low) / (high - low)
    return out

def _dmi_series(candles: list[Candle], length: int = 14) -> tuple[list[float | None], list[float | None]]:
    n = len(candles)
    plus = [0.0] * n
    minus = [0.0] * n
    tr = [0.0] * n
    for i in range(1, n):
        up = candles[i].high - candles[i-1].high
        down = candles[i-1].low - candles[i].low
        plus[i] = up if up > down and up > 0 else 0.0
        minus[i] = down if down > up and down > 0 else 0.0
        tr[i] = max(candles[i].high-candles[i].low,
                    abs(candles[i].high-candles[i-1].close),
                    abs(candles[i].low-candles[i-1].close))
    psm: list[float | None] = [None] * n
    msm: list[float | None] = [None] * n
    tsm: list[float | None] = [None] * n
    if n > length:
        psm[length] = sum(plus[1:length+1])
        msm[length] = sum(minus[1:length+1])
        tsm[length] = sum(tr[1:length+1])
        for i in range(length+1, n):
            psm[i] = float(psm[i-1]) - float(psm[i-1])/length + plus[i]
            msm[i] = float(msm[i-1]) - float(msm[i-1])/length + minus[i]
            tsm[i] = float(tsm[i-1]) - float(tsm[i-1])/length + tr[i]
    pdi: list[float | None] = [None] * n
    mdi: list[float | None] = [None] * n
    for i in range(n):
        if tsm[i] is not None and float(tsm[i]) > 0:
            pdi[i] = 100.0 * float(psm[i]) / float(tsm[i])
            mdi[i] = 100.0 * float(msm[i]) / float(tsm[i])
    return pdi, mdi

def _rating_status(score: float | None) -> str:
    if score is None or not math.isfinite(score):
        return "N/A"
    return "BUY" if score > 0.1 else "SELL" if score < -0.1 else "NEUTRAL"

def _technical_rating_adx_value(adx_now: float, adx_previous: float,
                                 plus_di: float, minus_di: float) -> float:
    """TradingView Technical Ratings ADX(14,14): buy on rising ADX, sell on falling ADX."""
    if adx_now > 20.0 and adx_now > adx_previous and plus_di > minus_di:
        return 1.0
    if adx_now > 20.0 and adx_now < adx_previous and plus_di < minus_di:
        return -1.0
    return 0.0

def calculate_technical_rating(candles: list[Candle]) -> str:
    """Return TradingView-style Overall Technical Rating from closed OHLCV bars."""
    if len(candles) < 260:
        return "N/A"
    close = [c.close for c in candles]
    high = [c.high for c in candles]
    low = [c.low for c in candles]
    volume = [max(0.0, c.volume) for c in candles]
    price = close[-1]
    ma_ratings: list[float] = []
    other_ratings: list[float] = []

    def add_rating(target: list[float], value: float | None) -> None:
        if value is not None and math.isfinite(float(value)):
            target.append(float(value))

    # 15 Moving Average ratings: SMA/EMA 10,20,30,50,100,200 + HMA9 + VWMA20 + Ichimoku.
    for length in (10, 20, 30, 50, 100, 200):
        series = sma(close, length)
        add_rating(ma_ratings, math.copysign(1.0, price-float(series[-1])) if series[-1] is not None and price != float(series[-1]) else 0.0 if series[-1] is not None else None)
    for length in (10, 20, 30, 50, 100, 200):
        series = ema(close, length)
        add_rating(ma_ratings, math.copysign(1.0, price-float(series[-1])) if series[-1] is not None and price != float(series[-1]) else 0.0 if series[-1] is not None else None)
    wma_half = _wma(close, 4)
    wma_full = _wma(close, 9)
    hma_source = [2.0*float(a)-float(b) if a is not None and b is not None else 0.0
                  for a,b in zip(wma_half,wma_full)]
    hma = _wma(hma_source, 3)
    add_rating(ma_ratings, math.copysign(1.0, price-float(hma[-1])) if hma[-1] is not None and price != float(hma[-1]) else 0.0 if hma[-1] is not None else None)
    vwma: list[float | None] = [None] * len(close)
    for i in range(19, len(close)):
        vol_sum = sum(volume[i-19:i+1])
        if vol_sum > 0:
            vwma[i] = sum(close[j]*volume[j] for j in range(i-19,i+1))/vol_sum
    add_rating(ma_ratings, math.copysign(1.0, price-float(vwma[-1])) if vwma[-1] is not None and price != float(vwma[-1]) else 0.0 if vwma[-1] is not None else None)

    conversion = _rolling_midpoint(candles, 9)
    base = _rolling_midpoint(candles, 26)
    span_b = _rolling_midpoint(candles, 52)
    span_a: list[float | None] = [None] * len(close)
    for i in range(len(close)):
        if conversion[i] is not None and base[i] is not None:
            span_a[i] = (float(conversion[i])+float(base[i]))/2.0
    cloud_index = len(close)-1-26
    if cloud_index >= 0 and all(x[cloud_index] is not None for x in (span_a,span_b)) and all(x[-1] is not None for x in (conversion,base)):
        lead1, lead2 = float(span_a[cloud_index]), float(span_b[cloud_index])
        con, bas = float(conversion[-1]), float(base[-1])
        bull = lead1 > lead2 and bas > lead1 and con > bas and price > con
        bear = lead1 < lead2 and bas < lead1 and con < bas and price < con
        add_rating(ma_ratings, 1.0 if bull else -1.0 if bear else 0.0)

    # 11 oscillator ratings, using TradingView TechnicalRating v3 conditions.
    rsi = rsi_values(close, 14)
    if len(rsi) > 1 and rsi[-1] is not None and rsi[-2] is not None:
        add_rating(other_ratings, 1.0 if rsi[-1] < 30 and rsi[-2] < rsi[-1] else -1.0 if rsi[-1] > 70 and rsi[-2] > rsi[-1] else 0.0)

    raw_stoch = _stoch_series(candles,14)
    k_stoch = sma(raw_stoch,3)
    d_stoch = sma([float(v) if v is not None else None for v in k_stoch],3)
    if k_stoch[-1] is not None and d_stoch[-1] is not None:
        add_rating(other_ratings, 1.0 if k_stoch[-1] < 20 and d_stoch[-1] < 20 and k_stoch[-1] > d_stoch[-1] else -1.0 if k_stoch[-1] > 80 and d_stoch[-1] > 80 and k_stoch[-1] < d_stoch[-1] else 0.0)

    typical = [(h+l+c)/3.0 for h,l,c in zip(high,low,close)]
    cci_sma = sma(typical,20)
    cci_dev = _rolling_mean_deviation(typical,20)
    cci = [((typical[i]-float(cci_sma[i]))/(0.015*float(cci_dev[i])))
           if cci_sma[i] is not None and cci_dev[i] is not None and cci_dev[i] > 0 else None
           for i in range(len(close))]
    if cci[-1] is not None and cci[-2] is not None:
        add_rating(other_ratings, 1.0 if cci[-1] < -100 and cci[-1] > cci[-2] else -1.0 if cci[-1] > 100 and cci[-1] < cci[-2] else 0.0)

    adx = adx_values(candles,14)
    pdi, mdi = _dmi_series(candles,14)
    if adx[-1] is not None and adx[-2] is not None and pdi[-1] is not None and mdi[-1] is not None:
        add_rating(other_ratings, _technical_rating_adx_value(
            float(adx[-1]), float(adx[-2]), float(pdi[-1]), float(mdi[-1])
        ))

    hl2 = [(h+l)/2.0 for h,l in zip(high,low)]
    ao_fast, ao_slow = sma(hl2,5), sma(hl2,34)
    ao = [float(a)-float(b) if a is not None and b is not None else None for a,b in zip(ao_fast,ao_slow)]
    if len(ao)>=3 and all(v is not None for v in ao[-3:]):
        a0,a1,a2 = float(ao[-1]),float(ao[-2]),float(ao[-3])
        bull = (a1 <= 0 < a0) or (a0 > 0 and a1 > 0 and a0 > a1 and a2 > a1)
        bear = (a1 >= 0 > a0) or (a0 < 0 and a1 < 0 and a0 < a1 and a2 < a1)
        add_rating(other_ratings, 1.0 if bull else -1.0 if bear else 0.0)

    if len(close)>10:
        momentum_now, momentum_prev = close[-1]-close[-11], close[-2]-close[-12]
        add_rating(other_ratings, 1.0 if momentum_now > momentum_prev else -1.0 if momentum_now < momentum_prev else 0.0)

    macd_line = [float(a)-float(b) for a,b in zip(ema(close,12),ema(close,26))]
    macd_signal = ema(macd_line,9)
    if macd_signal[-1] is not None:
        add_rating(other_ratings, 1.0 if macd_line[-1] > macd_signal[-1] else -1.0 if macd_line[-1] < macd_signal[-1] else 0.0)

    stoch_rsi_raw = _stoch_rsi_series(close,14,14)
    k_srsi = sma(stoch_rsi_raw,3)
    d_srsi = sma([float(v) if v is not None else None for v in k_srsi],3)
    ema50 = ema(close,50)
    if k_srsi[-1] is not None and d_srsi[-1] is not None and ema50[-1] is not None:
        down_trend, up_trend = price < float(ema50[-1]), price > float(ema50[-1])
        add_rating(other_ratings, 1.0 if down_trend and k_srsi[-1] < 20 and d_srsi[-1] < 20 and k_srsi[-1] > d_srsi[-1] else -1.0 if up_trend and k_srsi[-1] > 80 and d_srsi[-1] > 80 and k_srsi[-1] < d_srsi[-1] else 0.0)

    wr: list[float | None] = [None] * len(close)
    for i in range(13,len(close)):
        hh=max(high[i-13:i+1]); ll=min(low[i-13:i+1])
        wr[i] = None if hh == ll else -100.0*(hh-close[i])/(hh-ll)
    if wr[-1] is not None and wr[-2] is not None:
        add_rating(other_ratings, 1.0 if wr[-1] < -80 and wr[-1] > wr[-2] else -1.0 if wr[-1] > -20 and wr[-1] < wr[-2] else 0.0)

    ema13 = ema(close,13)
    if ema13[-1] is not None and ema13[-2] is not None and ema50[-1] is not None:
        bull_power, bear_power = high[-1]-float(ema13[-1]), low[-1]-float(ema13[-1])
        bull_prev, bear_prev = high[-2]-float(ema13[-2]), low[-2]-float(ema13[-2])
        up_trend, down_trend = price > float(ema50[-1]), price < float(ema50[-1])
        add_rating(other_ratings, 1.0 if up_trend and bear_power < 0 and bear_power > bear_prev else -1.0 if down_trend and bull_power > 0 and bull_power < bull_prev else 0.0)

    bp: list[float] = []
    tr: list[float] = []
    for i,candle in enumerate(candles):
        prev_close = candles[i-1].close if i else candle.close
        bp.append(candle.close-min(candle.low,prev_close))
        tr.append(max(candle.high,candles[i-1].close if i else candle.close)-min(candle.low,candles[i-1].close if i else candle.close))
    uo = None
    if len(close)>=28:
        def ratio(length: int) -> float | None:
            den=sum(tr[-length:])
            return None if den == 0 else sum(bp[-length:])/den
        r7, r14, r28 = ratio(7), ratio(14), ratio(28)
        if r7 is not None and r14 is not None and r28 is not None:
            uo = 100.0*(4.0*r7+2.0*r14+r28)/7.0
    if uo is not None:
        add_rating(other_ratings, 1.0 if uo > 70 else -1.0 if uo < 30 else 0.0)

    ma_score = sum(ma_ratings)/len(ma_ratings) if ma_ratings else None
    other_score = sum(other_ratings)/len(other_ratings) if other_ratings else None
    if ma_score is None and other_score is None:
        return "N/A"
    total_score = ((ma_score or 0.0)+(other_score or 0.0))/2.0 if ma_score is not None and other_score is not None else (ma_score if ma_score is not None else other_score)
    return _rating_status(total_score)

def analyze_hourly_market_phase(candles: list[Candle]) -> dict[str, Any]:
    """Analyze 1H regime/phase and MACD-location for reporting and end-phase gating."""
    unavailable = {
        "regime": "نامشخص", "phase": "نامشخص",
        "trend_score": None, "range_score": None,
        "macd_event": "بدون داده کافی", "detail": "داده کافی نیست",
    }
    # fetch_candles() already removes the still-forming candle.
    if len(candles) < 80:
        return unavailable

    closes = [c.close for c in candles]
    highs = [c.high for c in candles]
    lows = [c.low for c in candles]
    adx = adx_values(candles, 14)
    rsi = rsi_values(closes, 14)
    md, sig = impulse(candles)
    if any(v is None for v in (adx[-1], adx[-4], rsi[-1], md[-1], sig[-1])):
        return unavailable

    lookback = 20
    travel = abs(closes[-1] - closes[-1-lookback])
    path = sum(abs(closes[i] - closes[i-1])
               for i in range(len(closes)-lookback, len(closes)))
    efficiency = travel / path if path > 0 else 0.0

    widths = []
    for end_idx in range(len(closes)-50, len(closes)+1):
        window = closes[end_idx-20:end_idx]
        if len(window) == 20:
            mean = sum(window) / 20.0
            variance = sum((x-mean)**2 for x in window) / 20.0
            widths.append(4.0 * math.sqrt(variance) / mean if mean else 0.0)
    baseline = sorted(widths[:-1])[len(widths[:-1])//2] if len(widths) > 2 else None
    compressed = bool(widths and baseline is not None and widths[-1] <= baseline * 1.10)

    adx_now, adx_prior = float(adx[-1]), float(adx[-4])
    range_score = ((35 if adx_now < 20 else 0)
                   + (35 if efficiency < 0.25 else 0)
                   + (30 if compressed else 0))
    hi, lo = max(highs[-48:]), min(lows[-48:])
    location = (closes[-1]-lo)/(hi-lo) if hi > lo else 0.5
    near_high, near_low = location >= 0.80, location <= 0.20

    histogram = [
        float(a)-float(b) if a is not None and b is not None else None
        for a, b in zip(md, sig)
    ]
    cross_age = None
    cross_direction = None
    for age in range(9):
        idx = len(histogram)-1-age
        if idx <= 0 or histogram[idx] is None or histogram[idx-1] is None:
            continue
        previous, current = float(histogram[idx-1]), float(histogram[idx])
        if previous <= 0 < current:
            cross_age, cross_direction = age, "bullish"
            break
        if previous >= 0 > current:
            cross_age, cross_direction = age, "bearish"
            break

    macd_event = "بدون تقاطع تازه"
    warning = ""
    if cross_age is not None and cross_age <= 3:
        if cross_direction == "bearish" and near_high:
            macd_event = "تقاطع نزولی نزدیک سقف"
            warning = "هشدار برگشت/تضعیف صعود؛ نیازمند تأیید قیمت"
        elif cross_direction == "bullish" and near_low:
            macd_event = "تقاطع صعودی نزدیک کف"
            warning = "هشدار برگشت/تضعیف نزول؛ نیازمند تأیید قیمت"
        elif cross_direction == "bullish" and near_high:
            macd_event = "تقاطع صعودی نزدیک سقف"
            warning = "شتاب صعودی/احتمال شکست؛ نه الزاماً برگشت"
        elif cross_direction == "bearish" and near_low:
            macd_event = "تقاطع نزولی نزدیک کف"
            warning = "شتاب نزولی/احتمال شکست کف؛ نه الزاماً برگشت"

    if range_score >= 65:
        return {
            "regime": "رنج", "phase": "بازار خنثی",
            "trend_score": 100-range_score, "range_score": range_score,
            "macd_event": macd_event,
            "detail": "ADX %.1f | ER %.2f | فشردگی نوسان %s | جایگاه %.0f%%" %
                      (adx_now, efficiency, "بله" if compressed else "خیر", location*100)
                      + ((" | " + warning) if warning else ""),
        }

    e20, e50 = ema(closes, 20), ema(closes, 50)
    bull = (e20[-1] is not None and e50[-1] is not None
            and e20[-1] > e50[-1] and e20[-1] > e20[-4])
    bear = (e20[-1] is not None and e50[-1] is not None
            and e20[-1] < e50[-1] and e20[-1] < e20[-4])
    hist_tail = [float(x) for x in histogram[-4:] if x is not None]
    if len(hist_tail) < 4:
        return unavailable
    hist_rising = hist_tail[-1] > hist_tail[-2] > hist_tail[-3]
    hist_falling = hist_tail[-1] < hist_tail[-2] < hist_tail[-3]
    macd_bull = float(md[-1]) > float(sig[-1])
    macd_bear = float(md[-1]) < float(sig[-1])

    # Early trend recognition: do not wait for EMA20/EMA50 alignment or a
    # high 1h ADX reading. Require price/EMA20 structure, EMA20 slope,
    # aligned Impulse MACD, a strengthening histogram, and minimum ER.
    ema20_rising = float(e20[-1]) > float(e20[-4])
    ema20_falling = float(e20[-1]) < float(e20[-4])
    early_bull = (
        not bull and closes[-1] > float(e20[-1]) and ema20_rising
        and macd_bull and hist_rising and efficiency >= 0.25
    )
    early_bear = (
        not bear and closes[-1] < float(e20[-1]) and ema20_falling
        and macd_bear and hist_falling and efficiency >= 0.25
    )
    early_direction = "صعودی" if early_bull else "نزولی" if early_bear else None
    direction = ("صعودی" if bull and macd_bull else
                 "نزولی" if bear and macd_bear else early_direction)
    weakening = (hist_falling if direction == "صعودی" else
                 hist_rising if direction == "نزولی" else False)
    rsi_now = float(rsi[-1])

    trend_score = min(100, (30 if adx_now >= 25 else 15 if adx_now >= 20 else 0)
                      + (25 if efficiency >= 0.45 else 12 if efficiency >= 0.30 else 0)
                      + (25 if direction else 0)
                      + (20 if ((hist_rising if direction == "صعودی" else hist_falling)
                                and direction) else 0))
    if direction is None:
        phase = "گذار / نامشخص"
    elif early_direction is not None:
        phase = "ابتدای روند"
    elif cross_age is not None and cross_age <= 4 and adx_now < 25:
        phase = "ابتدای روند"
    elif adx_now >= 22 and not weakening and efficiency >= 0.30:
        phase = "میانه روند"
    elif weakening and (adx_now < adx_prior
                        or (direction == "صعودی" and (rsi_now >= 68 or near_high))
                        or (direction == "نزولی" and (rsi_now <= 32 or near_low))):
        phase = "انتهای روند / احتمال فرسودگی"
    else:
        phase = "روند در حال شکل‌گیری"

    return {
        "regime": "روند " + direction if direction else "گذار / بدون جهت معتبر",
        "phase": phase, "trend_score": trend_score, "range_score": range_score,
        "macd_event": macd_event,
        "detail": "ADX %.1f | ER %.2f | RSI %.1f | جایگاه محدوده %.0f%%" %
                  (adx_now, efficiency, rsi_now, location*100)
                  + ((" | " + warning) if warning else ""),
    }

def compact_hourly_market_label(phase: dict[str, Any] | None) -> str:
    """Return concise Persian 1h direction and phase; never expose numeric scores."""
    if not isinstance(phase, dict):
        return "نامشخص - نامشخص"
    regime = str(phase.get("regime", "نامشخص"))
    if regime == "رنج":
        return "رنج -"
    if "صعودی" in regime:
        direction = "صعودی"
    elif "نزولی" in regime:
        direction = "نزولی"
    else:
        direction = "گذار"
    phase_name = str(phase.get("phase", "نامشخص"))
    if "ابتدای روند" in phase_name:
        stage = "ابتدای روند"
    elif "میانه روند" in phase_name:
        stage = "میانه روند"
    elif "انتهای روند" in phase_name:
        stage = "انتهای روند"
    elif "شکل‌گیری" in phase_name:
        stage = "در حال شکل‌گیری"
    elif "خنثی" in phase_name:
        stage = "خنثی"
    else:
        stage = "نامشخص"
    return f"{direction} - {stage}"

def report_indicator_lines(symbol):
    timeframes=("5m","15m","30m","1h","4h","1d")
    ratings={};macd={}
    for tf in timeframes:
        try:
            cs=fetch_candles(symbol,tf)
            ratings[tf]=calculate_technical_rating(cs) if len(cs)>=260 else "N/A"
            md,sg=impulse(cs)
            macd[tf]="BUY" if md and sg and md[-1] is not None and sg[-1] is not None and md[-1]>sg[-1] else "SELL" if md and sg and md[-1] is not None and sg[-1] is not None and md[-1]<sg[-1] else "N/A"
        except Exception as exc:
            ratings[tf]="N/A";macd[tf]="N/A";LOG.warning("Report indicators unavailable for %s %s: %s",symbol,tf,exc)
    icons={"BUY":"🟢","SELL":"🔴","NEUTRAL":"⚪","N/A":"⚪"}
    return [
        "   Technical Rating: "+" | ".join(f"{tf}: {icons.get(ratings[tf], '⚪')}" for tf in timeframes),
        "   Impulse MACD: "+" | ".join(f"{tf}: {macd[tf]}" for tf in timeframes)
    ]

def summarize_filter_results(results):
    """Build an auditable funnel, distinguishing native crosses from BTC golden bypasses."""
    rows=list(results.values())
    errors=sum(1 for d in rows if d.get("error"))
    crossed=[d for d in rows if isinstance(d.get("cross"),dict)]
    golden=[d for d in rows if d.get("golden_btc_bypass") is True]
    native=[d for d in crossed if d.get("golden_btc_bypass") is not True]
    expired=[d for d in native if d.get("age") is None or d.get("age")<0 or d.get("age")>5]
    native_eligible=[d for d in native if d.get("age") is not None and 0<=d.get("age")<=5]
    golden_eligible=[d for d in golden if d.get("age") is not None and 0<=d.get("age")<=5]
    eligible=native_eligible+golden_eligible
    no_native_cross=sum(
        1 for d in rows
        if not d.get("error") and d.get("golden_btc_bypass") is not True
        and not isinstance(d.get("cross"),dict)
    )
    stage_names=("rsi_slope","symbol_smc","symbol_no_opposite_touch",
                 "btc_smc_direction","btc_no_opposite_touch")
    funnel={}
    for name in stage_names:
        entered=passed=0
        for d in rows:
            trace=d.get("filter_trace")
            item=trace.get(name) if isinstance(trace,dict) else None
            if isinstance(item,dict) and item.get("entered") is True:
                entered+=1
                if item.get("passed") is True:
                    passed+=1
        funnel[name]={"entered":entered,"passed":passed,"rejected":entered-passed}
    chain_checks={}
    for i,name in enumerate(stage_names[:-1]):
        nxt=stage_names[i+1]
        chain_checks[name+"->"+nxt]=(funnel[name]["passed"]==funnel[nxt]["entered"])
    final_count=funnel[stage_names[-1]]["passed"]
    confirmed=sum(1 for d in rows if d.get("confirmed") is True)
    chain_checks["last_stage->confirmed"]=(final_count==confirmed)
    return {
        "report_version":"sequential-funnel-v4",
        "scanned":len(rows),"data_errors":errors,
        "no_cross":no_native_cross,"cross_found":len(crossed),
        "cross_expired":len(expired),"valid_cross":len(eligible),
        "symbol_cross_found":len(native),"symbol_cross_expired":len(expired),
        "symbol_valid_cross":len(native_eligible),"no_symbol_cross":no_native_cross,
        "golden_btc_bypass":len(golden),"golden_btc_valid":len(golden_eligible),
        "funnel":funnel,"final_pass":final_count,
        "confirmed_signals":confirmed,
        "chain_valid":all(chain_checks.values()),"chain_checks":chain_checks,
    }

def build_message(signals,state,tickers,manual=False,btc_context=None):
    btc_context=btc_context if isinstance(btc_context,dict) else {"golden":False}
    title_prefix="🟡 زمان طلایی | " if btc_context.get("golden") else ""
    lines=[f"{title_prefix}🔷 Scanner 5 | Kraken Futures | {datetime.now(REPORT_TZ):%Y-%m-%d %H:%M:%S} Tehran",
           "","━━ BTC STATUS ━━"]
    for sym in ("PF_XBTUSD","PF_XAUTUSD"):
        try:txt=context_text(sym,tickers.get(sym,{}))
        except Exception as exc:txt=f"{sym}: وضعیت بازار در دسترس نیست ({exc})"
        if sym=="PF_XAUTUSD":lines.extend(["","━━ XAUT / GOLD STATUS ━━"])
        lines.append(txt)
        lines.extend(report_indicator_lines(sym))
    if manual:
        lines.extend(["","━━ DAILY SIGNAL HISTORY ━━"])
        today=datetime.now(REPORT_TZ).date()
        items=[]
        for item in state.get("daily_signal_history",[]):
            try:
                dt=datetime.fromtimestamp(int(item["signal_time_ms"])/1000,tz=timezone.utc).astimezone(REPORT_TZ)
                if dt.date()==today:items.append((dt,item))
            except Exception:
                continue
        items.sort(key=lambda pair:pair[0])
        if not items:
            lines.append("امروز هنوز سیگنالی ثبت نشده است.")
        for dt,item in items:
            symbol=item.get("symbol","N/A")
            direction=item.get("direction","")
            try:
                current=ticker_price(tickers.get(symbol,{}))
                entry=float(item["signal_price"])
                if current is None or entry<=0:
                    movement=None;mark="⚪"
                else:
                    movement=(current-entry)/entry*100*(1 if direction=="BUY" else -1)
                    mark="🟢" if movement>0 else "🔴" if movement<0 else "⚪"
            except Exception:
                current=None;movement=None;mark="⚪"
            metrics=market_metrics_text(symbol,tickers.get(symbol,{}))
            movement_text=fmt_change(movement) if movement is not None else "N/A"
            direction_icon=("🟡" if item.get("golden_time") else
                             "🟢" if direction=="BUY" else "🔴" if direction=="SELL" else "⚪")
            lines.append(
                f"{dt:%H:%M:%S} | {symbol} {direction_icon} {direction} | {metrics} | "
                f"قیمت سیگنال {fmt_price(item.get('signal_price'))} | "
                f"قیمت الان {fmt_price(current)} | نتیجه حرکت {mark} {movement_text}"
            )
        # The final section of the manual report is always the last completed
        # scan's sequential filter funnel and per-stage rejections.
        lines.extend(["","━━ LAST CYCLE FILTER RESULTS ━━"])
        lines.append(
            f"نمادهای اسکن‌شده: {state.get('last_symbols_scanned',0)} | "
            f"خطاهای داده: {state.get('last_data_errors',0)} | "
            f"سیگنال‌های همان چرخه: {state.get('last_signals_count',0)}"
        )
        fr=state.get("last_filter_report")
        if isinstance(fr,dict) and fr.get("report_version") in ("sequential-funnel-v3","sequential-funnel-v4"):
            lines.append(
                f"تقاطع مستقل ارزها: {fr.get('symbol_cross_found',fr.get('cross_found',0))} | "
                f"بدون تقاطع مستقل: {fr.get('no_symbol_cross',fr.get('no_cross',0))} | "
                f"تقاطع مستقل منقضی: {fr.get('symbol_cross_expired',fr.get('cross_expired',0))} | "
                f"ورودی از تقاطع مستقل: {fr.get('symbol_valid_cross',fr.get('valid_cross',0)-fr.get('golden_btc_valid',0))} | "
                f"ورود با استثنای طلایی BTC: {fr.get('golden_btc_bypass',0)} "
                f"(معتبر: {fr.get('golden_btc_valid',0)}) | "
                f"کل ورودی معتبر زنجیره: {fr.get('valid_cross',0)}"
            )
            funnel=fr.get("funnel")
            labels=(
                ("rsi_slope","۱) شیب EMA9 خط RSI14 در 1h + 5m + 1m"),
                ("symbol_smc","۲) هم‌جهتی آخرین باکس فعال SMC پانزده‌دقیقه‌ای خود ارز"),
                ("symbol_no_opposite_touch","۳) عدم تماس پنج کندل بسته ارز با باکس فعال مخالف"),
                ("btc_smc_direction","۴) هم‌جهتی آخرین باکس فعال SMC پانزده‌دقیقه‌ای بیت‌کوین"),
                ("btc_no_opposite_touch","۵) عدم تماس پنج کندل بسته BTC با باکس فعال مخالف"),
            )
            if isinstance(funnel,dict):
                for key,label in labels:
                    row=funnel.get(key,{})
                    lines.append(
                        f"{label} | ورودی: {row.get('entered',0)} | عبور: {row.get('passed',0)} | "
                        f"حذف‌شده در این فیلتر: {row.get('rejected',0)}"
                    )
                lines.append(f"عبور از آخرین فیلتر: {fr.get('final_pass',0)}")
                lines.append("کنترل پیوستگی زنجیره: "+("سالم" if fr.get("chain_valid") else "ناسازگار"))
            else:
                lines.append("جزئیات زنجیره فیلترها در state این چرخه موجود نیست.")
        else:
            lines.append("گزارش زنجیره‌ای معتبر برای آخرین چرخه موجود نیست.")
    else:
        lines.extend(["","━━ NEW SIGNALS ━━"])
        if not signals:
            lines.append("در این چرخه سیگنال تأییدشده‌ای وجود ندارد.")
        for item in signals:
            symbol=item.get("symbol","N/A")
            direction=item.get("direction","")
            golden_signal=item.get("golden_time",is_golden_signal(direction,btc_context))
            direction_icon="🟡" if golden_signal else "🟢" if direction=="BUY" else "🔴" if direction=="SELL" else "⚪"
            lines.append(f"🔵 {symbol} {direction_icon} | {market_metrics_text(symbol,tickers.get(symbol,{}))}")
            lines.extend(report_indicator_lines(symbol))
    return "\n".join(lines)

def update_daily_package(archive_dir,cycle_id,report_type,metadata,state):
    """Maintain one date-scoped analysis package alongside raw reports and charts."""
    day_dir=archive_dir.parent
    package_path=day_dir/"daily-package.json"
    try:
        package=json.loads(package_path.read_text(encoding="utf-8"))
        if not isinstance(package,dict):package={}
    except Exception:
        package={}
    day=day_dir.parent.parent.name+day_dir.parent.name+day_dir.name
    day_signals=[]
    for item in state.get("daily_signal_history",[]):
        try:
            dt=datetime.fromtimestamp(int(item["signal_time_ms"])/1000,tz=timezone.utc).astimezone(REPORT_TZ)
            if dt.strftime("%Y%m%d")==day:day_signals.append(item)
        except Exception:
            continue
    day_signals.sort(key=lambda x:int(x.get("signal_time_ms",0)))
    reports=package.get("reports",[])
    if not isinstance(reports,list):reports=[]
    relative_dir=archive_dir.relative_to(day_dir).as_posix()
    report_name="manual-report.txt" if report_type=="manual" else "automatic-report.txt"
    entry={"cycle_id":cycle_id,"report_type":report_type,
           "created_at_tehran":metadata.get("created_at_tehran"),
           "report_file":relative_dir+"/"+report_name,
           "metadata_file":relative_dir+"/metadata.json",
           "charts":[relative_dir+"/"+p.name for p in sorted(archive_dir.glob("*.png"))]}
    reports=[x for x in reports if x.get("cycle_id")!=cycle_id]
    reports.append(entry)
    reports.sort(key=lambda x:str(x.get("created_at_tehran","")))
    package={"date_tehran":day[:4]+"-"+day[4:6]+"-"+day[6:8],
             "updated_at_tehran":datetime.now(REPORT_TZ).isoformat(),
             "signal_count":len(day_signals),"signals":day_signals,"reports":reports}
    tmp=package_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(package,ensure_ascii=False,indent=2)+"\\n",encoding="utf-8")
    tmp.replace(package_path)
def run(manual_report=False,status_report=False):
    state=load_state()
    try:tickers=get_tickers()
    except Exception as exc:
        LOG.warning("Ticker snapshot unavailable; scanning/report continues with N/A live prices: %s",exc)
        tickers={}
    try:btc_context=bitcoin_impulse_context()
    except Exception as exc:
        LOG.warning("BTC 1h Impulse context unavailable: %s",exc)
        btc_context={"cross":None,"direction":None,"age":None,"golden":False}
    if manual_report:
        cycle_id=datetime.now(REPORT_TZ).strftime("%Y%m%dT%H%M%S_%f")+f"-{os.getpid()}"
        archive_dir=Path(__file__).resolve().parent/"reports"/datetime.now(REPORT_TZ).strftime("%Y/%m/%d")/cycle_id
        archive_dir.mkdir(parents=True,exist_ok=True)
        try:
            from scanner5_display import send_signal_charts
            # Manual report charts are context-only: BTC and XAUT, never signal-history symbols.
            send_signal_charts(["PF_XBTUSD","PF_XAUTUSD"],[],archive_dir=str(archive_dir))
        except Exception as e:LOG.warning("Charts unavailable for manual report; text continues: %s",e)
        report_text=build_message([],state,tickers,True,btc_context)
        (archive_dir/"manual-report.txt").write_text(report_text+"",encoding="utf-8")
        metadata={"cycle_id":cycle_id,"report_type":"manual","created_at_tehran":datetime.now(REPORT_TZ).isoformat(),"symbols":["PF_XBTUSD","PF_XAUTUSD"],"signal_count":0}
        (archive_dir/"metadata.json").write_text(json.dumps(metadata,ensure_ascii=False,indent=2)+"",encoding="utf-8")
        update_daily_package(archive_dir,cycle_id,"manual",metadata,state)
        return 0 if send_text(report_text) else 1
    pending=state.get("pending_signal_report")
    if isinstance(pending,list) and pending:
        if not send_text(build_message(pending,state,tickers,btc_context=btc_context)):
            LOG.error("Previously generated signal report is still pending Telegram delivery")
            return -1
        state.pop("pending_signal_report",None)
        save_state(state)
    symbols=get_instruments();LOG.info("Scanning %d active Futures contracts",len(symbols));results={}
    try:
        from scanner5_display import _smc_recent_opposite_touch
        btc_15m=fetch_candles("PF_XBTUSD","15m")
        btc_smc=latest_confirmed_smc_box(btc_15m)
        if btc_smc is not None:
            btc_smc["opposite_touch_by_direction"]={
                "BUY":_smc_recent_opposite_touch(btc_15m,1,5),
                "SELL":_smc_recent_opposite_touch(btc_15m,-1,5)}
        if btc_smc is None:LOG.warning("BTC 15m has no confirmed SMC order block; all directional signals will be blocked")
    except Exception as exc:
        btc_smc=None;LOG.warning("BTC 15m SMC unavailable; all directional signals will be blocked: %s",exc)
    with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        fs=[pool.submit(analyze_symbol,s,btc_smc,btc_context) for s in symbols]
        for f in concurrent.futures.as_completed(fs):
            sym,d=f.result();results[sym]=d
    # Retain signal history across Tehran dates; only the Telegram clear button empties it.
    history=state.get("daily_signal_history",[]);history=history if isinstance(history,list) else []
    today=datetime.now(REPORT_TZ).date().isoformat()
    state["daily_signal_history_date_tehran"]=today
    signals=[];keys=set(state.get("emitted_cross_keys",[]))
    # Migrate prior engine-version dedupe keys so the stricter SMC rule does not
    # resend crosses that were already reported by Scanner 5 v2.
    for old_key in list(keys):
        prefix,separator,version=old_key.rpartition("|")
        if separator and version in ("scanner5-dual-smc-v2","scanner5-dual-smc-v3"):
            keys.add(prefix+"|"+ENGINE_VERSION)
    for sym,d in results.items():
        if not d.get("confirmed"):continue
        c=d["cross"];key=emitted_cross_key(sym,d["direction"],c["time"])
        if key in keys:continue
        item={"symbol":sym,"direction":d["direction"],"signal_time_ms":int(time.time()*1000),"signal_price":d["price"],"cross_time_ms":c["time"],"age":d["age"],"cross_source":d.get("cross_source","symbol"),"golden_btc_bypass":bool(d.get("golden_btc_bypass")),"slopes":d["slopes"],"smc":d.get("smc"),"btc_smc":d.get("btc_smc"),"symbol_counter_smc_touch":d.get("symbol_counter_smc_touch"),"btc_counter_smc_touch":d.get("btc_counter_smc_touch"),"golden_time":is_golden_signal(d["direction"],btc_context),"btc_cross_direction":btc_context.get("direction"),"btc_cross_age":btc_context.get("age"),"engine_version":ENGINE_VERSION}
        signals.append(item);history.append(item);keys.add(key)
    data_errors=sum(1 for x in results.values() if x.get("error"))
    filter_report=summarize_filter_results(results)
    state.update({"daily_signal_history":history,"daily_signal_history_date_tehran":today,"emitted_cross_keys":list(keys)[-5000:],"last_cycle_at_ms":int(time.time()*1000),"last_symbols_scanned":len(symbols),"last_data_errors":data_errors,"last_signals_count":len(signals),"last_filter_report":filter_report})
    save_state(state)
    if signals or status_report:
        cycle_id=datetime.now(REPORT_TZ).strftime("%Y%m%dT%H%M%S_%f")+f"-{os.getpid()}"
        archive_dir=Path(__file__).resolve().parent/"reports"/datetime.now(REPORT_TZ).strftime("%Y/%m/%d")/cycle_id
        archive_dir.mkdir(parents=True,exist_ok=True)
        report_symbols=["PF_XBTUSD","PF_XAUTUSD"]+[x["symbol"] for x in signals]
        try:
            from scanner5_display import send_signal_charts
            send_signal_charts(report_symbols,signals,archive_dir=str(archive_dir))
        except Exception as e:LOG.warning("Charts unavailable; text report continues: %s",e)
        report_text=build_message(signals,state,tickers,btc_context=btc_context)
        (archive_dir/"automatic-report.txt").write_text(report_text+"",encoding="utf-8")
        metadata={"cycle_id":cycle_id,"report_type":"automatic","created_at_tehran":datetime.now(REPORT_TZ).isoformat(),"symbols":report_symbols,"signal_count":len(signals),"signals":signals}
        (archive_dir/"metadata.json").write_text(json.dumps(metadata,ensure_ascii=False,indent=2)+"",encoding="utf-8")
        update_daily_package(archive_dir,cycle_id,"automatic",metadata,state)
        if not send_text(report_text):
            if signals:
                state["pending_signal_report"]=signals
                save_state(state)
            LOG.error("Telegram report delivery failed; cycle will retry")
            return -1
    return len(signals)
if __name__=="__main__":
    logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO"),format="%(asctime)s %(levelname)s %(message)s")
    p=argparse.ArgumentParser();p.add_argument("--manual-report",action="store_true");p.add_argument("--status-report",action="store_true");a=p.parse_args()
    try:raise SystemExit(0 if run(a.manual_report,a.status_report)>=0 else 1)
    except Exception:LOG.exception("Scanner 5 cycle failed");raise SystemExit(1)
