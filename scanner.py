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
ADX_LENGTH=14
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
        if tr is None or tr == 0:
            continue
        pdi = 100.0 * float(smoothed_plus[i]) / tr
        mdi = 100.0 * float(smoothed_minus[i]) / tr
        denominator = pdi + mdi
        if denominator:
            dx[i] = 100.0 * abs(pdi - mdi) / denominator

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
        "   Technical Ratings (5m→1d): "+" | ".join(f"{tf}: {icons.get(ratings[tf], '⚪')}" for tf in timeframes),
        "   Impulse MACD (5m→1d): "+" | ".join(f"{tf}: {icons.get(macd[tf], '⚪')}" for tf in timeframes)
    ]

def build_message(signals,state,tickers,manual=False):
    lines=[f"🔷 Scanner 5 | Kraken Futures | {datetime.now(REPORT_TZ):%Y-%m-%d %H:%M:%S} Tehran","موتور: تقاطع MD و Signal در Impulse MACD یک‌ساعته؛ اعتبار کندل تقاطع و سه کندل بسته بعدی؛ تأیید فقط شیب RSI Signal (EMA 9 روی RSI 14) در 1H/5m/1m.","","━━ BTC STATUS ━━"]
    for sym in ("PF_XBTUSD","PF_XAUTUSD"):
        try:txt=context_text(sym,tickers.get(sym,{}))
        except Exception as e:txt=f"{sym}: داده وضعیت در دسترس نیست ({e})"
        if sym=="PF_XAUTUSD":lines.extend(["","━━ XAUT / GOLD STATUS ━━"])
        lines.append(txt)
        lines.extend(report_indicator_lines(sym))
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
            lines.extend(report_indicator_lines(x["symbol"]))
    else:
        if not signals:lines.append("در این چرخه سیگنال تأییدشده‌ای وجود ندارد.")
        for x in signals:
            lines.append(f"🔵 {x['symbol']} {'🟢 BUY' if x['direction']=='BUY' else '🔴 SELL'} | قیمت {fmt_price(x['price'])} | سن تقاطع {x['age']} کندل | RSI Signal slopes: 1H {x['slopes']['1h']:+d} / 5m {x['slopes']['5m']:+d} / 1m {x['slopes']['1m']:+d}")
            lines.extend(report_indicator_lines(x["symbol"]))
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
