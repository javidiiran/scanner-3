#!/usr/bin/env python3
"""Scanner 3 independent basket and dual-signal engines."""
from __future__ import annotations
import logging, math, time
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
import scanner as s

LOG=logging.getLogger("scanner3.engine")
TOP_GAINERS=10
TOP_LOSERS=10
TOP_STRENGTH=20
BASKET_REFRESH_MS=60*60*1000
DAILY_MS=24*60*60*1000
ONE_MIN_MS=60*1000

def _preferred_instruments(instruments, tickers, btc):
    chosen={}
    prefix_rank={"PF":0,"PI":1,"FF":2,"FI":3}
    for inst in instruments:
        sym=str(inst.get("symbol","")).upper()
        ticker=tickers.get(sym)
        if not sym or not ticker or sym in {btc,s.XAUT_SYMBOL}: continue
        pair=str(ticker.get("pair") or inst.get("pair") or "").upper()
        base=pair.split(":",1)[0].split("/",1)[0]
        if not pair or base in {"XBT","BTC","XAUT"}: continue
        tag_rank=0 if str(ticker.get("tag","")).lower()=="perpetual" else 1
        pref=sym.split("_",1)[0]
        try: maturity=int(inst.get("maturityTime") or ticker.get("maturityTime") or 0)
        except (TypeError,ValueError,OverflowError): maturity=0
        rank=(tag_rank,prefix_rank.get(pref,9),maturity if maturity>0 else 0,sym)
        if pair not in chosen or rank<chosen[pair][0]: chosen[pair]=(rank,sym)
    return sorted(v[1] for v in chosen.values())

def _intraday_24h_impulse_quality(daily,h1,change_24h):
    """Live rolling-24h participation score, compared with the prior 20 completed daily bars."""
    base=_daily_impulse_quality(daily)
    try:
        change=float(change_24h)
        if len(h1)<30 or abs(change)<2.0:
            return base
        direction="BUY" if change>0 else "SELL"
        recent=h1[-24:]
        if len(recent)<24 or h1[-25].close<=0:
            return base
        volume_24h=sum(max(0.0,float(x.volume)) for x in recent)
        prior_daily_volumes=[max(0.0,float(x.volume)) for x in daily[-21:-1]]
        avg_daily_volume=sum(prior_daily_volumes)/len(prior_daily_volumes) if prior_daily_volumes else 0.0
        volume_ratio=volume_24h/avg_daily_volume if avg_daily_volume>0 else None
        high_24h=max(float(x.high) for x in recent)
        low_24h=min(float(x.low) for x in recent)
        close=float(recent[-1].close)
        close_position=(close-low_24h)/(high_24h-low_24h) if high_24h>low_24h else 0.5
        directional_close=close_position if direction=="BUY" else 1.0-close_position
        prior_high=max(float(x.high) for x in daily[-21:-1])
        prior_low=min(float(x.low) for x in daily[-21:-1])
        structure_break=close>prior_high if direction=="BUY" else close<prior_low
        move_points=20 if abs(change)>=12 else 16 if abs(change)>=8 else 12 if abs(change)>=5 else 7
        volume_points=25 if volume_ratio is not None and volume_ratio>=3 else 20 if volume_ratio is not None and volume_ratio>=2 else 14 if volume_ratio is not None and volume_ratio>=1.5 else 7 if volume_ratio is not None and volume_ratio>=1.2 else 0
        close_points=15 if directional_close>=0.85 else 11 if directional_close>=0.70 else 6 if directional_close>=0.60 else 0
        structure_points=15 if structure_break else 0
        adx_points=10 if base.get("adx_rising") else 5 if (base.get("adx_1d") or 0)>=22 else 0
        er_points=5 if base.get("er_rising") else 0
        ema_points=5 if base.get("ema20_aligned") and base.get("direction")==direction else 0
        score=min(100.0,float(move_points+volume_points+close_points+structure_points+adx_points+er_points+ema_points))
        return {**base,"score":score,"direction":direction,"change_1d":round(change,2),
            "volume_ratio":round(volume_ratio,2) if volume_ratio is not None else None,
            "close_strength":round(directional_close,3),"structure_break":structure_break,
            "score_parts":{"move":move_points,"volume":volume_points,"close":close_points,
              "structure":structure_points,"adx":adx_points,"efficiency":er_points,"ema":ema_points},
            "source":"rolling_24h_vs_20d_baseline"}
    except (TypeError,ValueError,ZeroDivisionError):
        return base


def build_baskets(instruments,tickers,btc):
    candidates=_preferred_instruments(instruments,tickers,btc)
    daily_change={}
    strength={}
    daily_setups={}
    def one(sym):
        candles=s.fetch_candles(sym,"1d",DAILY_MS)
        if len(candles)<35 or s.candle_is_stale(candles[-1],DAILY_MS):
            return sym,None,None,None
        ch=s.ticker_change_24h(tickers.get(sym))
        adxs=s.adx_values(candles,s.DAILY_STRENGTH_LENGTH)
        adx=adxs[-1] if adxs else None
        er=s._daily_efficiency_ratio(candles,s.DAILY_STRENGTH_LENGTH)
        if ch is None or adx is None or er is None: return sym,ch,None,None
        metrics={"adx_1d":float(adx),"er_1d":float(er),
             "daily_score":s._daily_strength_score(float(adx),float(er))}
        setup=_daily_impulse_quality(candles)
        # Catch a large flow event before the daily candle closes: use rolling 24h
        # ticker change and the last 24 closed 1h volumes versus the prior 20 daily bars.
        if abs(float(ch))>=2.0 or setup.get("score",0)>=50:
            try:
                h1=s.fetch_candles(sym,"1h",60*60*1000)
                setup=_intraday_24h_impulse_quality(candles,h1,ch)
            except Exception as exc:
                LOG.debug("Rolling 24h impulse unavailable for %s: %s",sym,exc)
        metrics.update({"daily_impulse_score":setup["score"],
                        "daily_impulse_direction":setup["direction"],
                        "daily_impulse":setup})
        return sym,float(ch),metrics,setup
    with ThreadPoolExecutor(max_workers=s.WORKERS) as pool:
        futures=[pool.submit(one,x) for x in candidates]
        for f in as_completed(futures):
            try:
                sym,ch,met,setup=f.result()
                if ch is not None: daily_change[sym]=ch
                if met: strength[sym]=met
                if setup and setup.get("score",0)>=65 and setup.get("direction") in ("BUY","SELL"):
                    daily_setups[sym]=setup
            except Exception as exc: LOG.warning("Daily basket candidate failed: %s",exc)
    gainers=sorted(((k,v) for k,v in daily_change.items() if v>0),key=lambda x:(-x[1],x[0]))[:TOP_GAINERS]
    losers=sorted(((k,v) for k,v in daily_change.items() if v<0),key=lambda x:(x[1],x[0]))[:TOP_LOSERS]
    strength_rank=sorted(((k,v["daily_score"]) for k,v in strength.items()),key=lambda x:(-x[1],x[0]))[:TOP_STRENGTH]
    mover=[x[0] for x in gainers+losers]
    trend=[x[0] for x in strength_rank]
    # Daily impulse discovery is a market-wide futures scan, not a capped basket.
    # Every qualified futures asset is eligible even when absent from the other baskets.
    impulse=sorted(daily_setups, key=lambda sym:(-daily_setups[sym]["score"],sym))
    LOG.info("Scanner3 universe: futures=%d, daily movers=%d/20, ADX+ER=%d/20, qualified daily impulses=%d",
             len(candidates),len(mover),len(trend),len(impulse))
    return mover,trend,daily_change,strength,impulse

def _daily_impulse_quality(candles):
    """Compare the latest closed daily bar with prior days to detect ALLO-like inflow/outflow."""
    unavailable={"score":0.0,"direction":None,"volume_ratio":None,"change_1d":None,
                 "change_5d":None,"adx_rising":False,"er_rising":False,
                 "structure_break":False,"close_strength":None}
    if len(candles)<35:
        return unavailable
    closes=[float(x.close) for x in candles]
    highs=[float(x.high) for x in candles]
    lows=[float(x.low) for x in candles]
    volumes=[max(0.0,float(x.volume)) for x in candles]
    last=candles[-1]
    prev=candles[-2]
    if prev.close<=0 or closes[-6]<=0:
        return unavailable
    change_1d=(last.close/prev.close-1.0)*100.0
    change_5d=(last.close/closes[-6]-1.0)*100.0
    avg_volume=sum(volumes[-21:-1])/20.0
    volume_ratio=volumes[-1]/avg_volume if avg_volume>0 else None
    day_range=max(0.0,last.high-last.low)
    close_strength=(last.close-last.low)/day_range if day_range>0 else 0.5
    direction="BUY" if change_1d>0 else "SELL" if change_1d<0 else None
    if direction is None:
        return unavailable
    directional_close=close_strength if direction=="BUY" else 1.0-close_strength
    prior_high=max(highs[-21:-1])
    prior_low=min(lows[-21:-1])
    structure_break=last.close>prior_high if direction=="BUY" else last.close<prior_low
    adx=s.adx_values(candles,14)
    adx_now=float(adx[-1]) if adx and adx[-1] is not None else None
    adx_prior=float(adx[-4]) if adx and len(adx)>=4 and adx[-4] is not None else None
    er_now=s._daily_efficiency_ratio(candles,14)
    er_prior=s._daily_efficiency_ratio(candles[:-3],14) if len(candles)>=18 else None
    ema20=s.ema(closes,20)
    ema_aligned=bool(ema20[-1] is not None and
        ((last.close>ema20[-1] and ema20[-1]>ema20[-4]) if direction=="BUY"
         else (last.close<ema20[-1] and ema20[-1]<ema20[-4])))
    # Scores reward unusual participation, directional close, expansion and improving trend quality.
    move_points=20 if abs(change_1d)>=12 else 16 if abs(change_1d)>=8 else 12 if abs(change_1d)>=5 else 7 if abs(change_1d)>=3 else 0
    volume_points=25 if volume_ratio is not None and volume_ratio>=3.0 else 20 if volume_ratio is not None and volume_ratio>=2.0 else 14 if volume_ratio is not None and volume_ratio>=1.5 else 7 if volume_ratio is not None and volume_ratio>=1.2 else 0
    close_points=15 if directional_close>=0.85 else 11 if directional_close>=0.70 else 6 if directional_close>=0.60 else 0
    range_points=10 if day_range>0 and day_range>=1.5*(sum((x.high-x.low) for x in candles[-21:-1])/20.0) else 5 if day_range>0 and day_range>=1.2*(sum((x.high-x.low) for x in candles[-21:-1])/20.0) else 0
    structure_points=15 if structure_break else 0
    adx_rising=adx_now is not None and adx_prior is not None and adx_now>=18 and adx_now>adx_prior
    adx_points=10 if adx_rising else 5 if adx_now is not None and adx_now>=22 else 0
    er_rising=er_now is not None and er_prior is not None and er_now>er_prior
    er_points=5 if er_rising else 0
    ema_points=5 if ema_aligned else 0
    score=float(move_points+volume_points+close_points+range_points+structure_points+adx_points+er_points+ema_points)
    return {"score":min(100.0,score),"direction":direction,
        "change_1d":round(change_1d,2),"change_5d":round(change_5d,2),
        "volume_ratio":round(volume_ratio,2) if volume_ratio is not None else None,
        "close_strength":round(directional_close,3),"structure_break":structure_break,
        "adx_1d":round(adx_now,2) if adx_now is not None else None,
        "adx_rising":adx_rising,"er_1d":round(er_now,3) if er_now is not None else None,
        "er_rising":er_rising,"ema20_aligned":ema_aligned,
        "score_parts":{"move":move_points,"volume":volume_points,"close":close_points,
          "range":range_points,"structure":structure_points,"adx":adx_points,
          "efficiency":er_points,"ema":ema_points}}

def _direction(candles):
    if not candles or len(candles)<45: return None
    return s.impulse_macd_direction(candles)

def _market_structure(candles,direction):
    if len(candles)<25: return False
    recent=candles[-21:-1]
    last=candles[-1]
    if direction=="BUY": return last.close>max(x.high for x in recent)
    return last.close<min(x.low for x in recent)

def _volume_expansion(candles):
    if len(candles)<22: return False
    avg=sum(max(0.0,x.volume) for x in candles[-21:-1])/20.0
    return avg>0 and candles[-1].volume>=1.15*avg


def _directional_bias(candles, length=14):
    """Return +1/-1/0 from the latest closed-bar directional movement."""
    if len(candles) < length + 2:
        return 0
    plus = minus = tr_sum = 0.0
    for i in range(len(candles) - length, len(candles)):
        cur, prev = candles[i], candles[i - 1]
        up = cur.high - prev.high
        down = prev.low - cur.low
        plus += up if up > down and up > 0 else 0.0
        minus += down if down > up and down > 0 else 0.0
        tr_sum += max(cur.high-cur.low, abs(cur.high-prev.close), abs(cur.low-prev.close))
    if tr_sum <= 0 or abs(plus-minus) < 1e-12:
        return 0
    return 1 if plus > minus else -1


def _entry_confirmation(candles, direction, timeframe):
    """Score a closed-candle entry setup; rating is supporting evidence, never a veto."""
    if len(candles) < 60:
        return None, "entry_history"
    closes = [float(c.close) for c in candles]
    highs = [float(c.high) for c in candles]
    lows = [float(c.low) for c in candles]
    volumes = [max(0.0, float(c.volume)) for c in candles]
    ema20 = s.ema(closes, 20)
    ema12 = s.ema(closes, 12)
    ema26 = s.ema(closes, 26)
    macd = [float(a)-float(b) if a is not None and b is not None else None
            for a,b in zip(ema12,ema26)]
    macd_signal = s.ema([float(x) if x is not None else 0.0 for x in macd], 9)
    rsi = s.rsi_values(closes, 14)
    adx_values = s.adx_values(candles, 14)
    atr_values = s.atr_values(candles, 14)
    i = len(candles)-1
    if any(series[i] is None for series in (ema20, macd, macd_signal, rsi, atr_values)):
        return None, "indicator_warmup"
    if i < 2 or any(x is None for x in (macd[i-1], macd_signal[i-1], rsi[i-1], ema20[i-3])):
        return None, "indicator_warmup"

    close = closes[i]
    ema_now, ema_prior = float(ema20[i]), float(ema20[i-3])
    ema_aligned = close > ema_now and ema_now > ema_prior if direction == "BUY" else close < ema_now and ema_now < ema_prior
    ema_partial = close > ema_now or ema_now > ema_prior if direction == "BUY" else close < ema_now or ema_now < ema_prior
    hist_now = float(macd[i])-float(macd_signal[i])
    hist_prev = float(macd[i-1])-float(macd_signal[i-1])
    hist_improving = hist_now > hist_prev if direction == "BUY" else hist_now < hist_prev
    hist_aligned = hist_now > 0 if direction == "BUY" else hist_now < 0

    # 15m is the directional/context layer: 20 EMA structure, MACD momentum,
    # ADX + directional movement, and a small non-mandatory rating bonus.
    # 5m is the trigger layer: MACD acceleration, RSI regime, participation,
    # candle close quality, and distance from value (EMA20/ATR).
    rating = s.calculate_technical_rating(candles) if len(candles) >= 260 else "N/A"
    aligned_ratings = ("BUY", "STRONG_BUY") if direction == "BUY" else ("SELL", "STRONG_SELL")
    rating_points = 5 if rating in aligned_ratings else 0
    rsi_now, rsi_prev = float(rsi[i]), float(rsi[i-1])
    adx_now = float(adx_values[i]) if adx_values and adx_values[i] is not None else 0.0
    dmi_bias = _directional_bias(candles, 14)
    expected_bias = 1 if direction == "BUY" else -1
    if timeframe == "15m":
        ema_points = 20 if ema_aligned else 12 if ema_partial else 0
        macd_points = 10 if hist_aligned and hist_improving else 7 if hist_improving else 4 if hist_aligned else 0
        adx_points = 10 if adx_now >= 20 and dmi_bias == expected_bias else 7 if adx_now >= 16 and dmi_bias == expected_bias else 0
        score = ema_points + macd_points + adx_points + rating_points
        details = {"ema20_points":ema_points, "macd_points":macd_points,
                   "adx_dmi_points":adx_points, "rating_points":rating_points}
    else:
        macd_points = 20 if hist_aligned and hist_improving else 12 if hist_improving else 5 if hist_aligned else 0
        if direction == "BUY":
            rsi_points = 10 if 50 <= rsi_now <= 78 and rsi_now >= rsi_prev else 7 if 45 <= rsi_now < 50 and rsi_now > rsi_prev else 3 if rsi_now > 78 and rsi_now >= rsi_prev else 0
        else:
            rsi_points = 10 if 22 <= rsi_now <= 50 and rsi_now <= rsi_prev else 7 if 50 < rsi_now <= 55 and rsi_now < rsi_prev else 3 if rsi_now < 22 and rsi_now <= rsi_prev else 0
        avg_volume = sum(volumes[-21:-1])/20.0 if len(volumes) >= 21 else 0.0
        volume_ok = avg_volume > 0 and volumes[-1] >= 1.15*avg_volume
        structure_ok = _market_structure(candles, direction)
        participation_points = 10 if volume_ok and structure_ok else 7 if volume_ok or structure_ok else 0
        candle_range = max(0.0, highs[-1]-lows[-1])
        close_location = (close-lows[-1])/candle_range if candle_range > 0 else 0.5
        candle_points = (5 if close_location >= 0.75 else 3 if close_location >= 0.60 else 0) if direction == "BUY" else (5 if close_location <= 0.25 else 3 if close_location <= 0.40 else 0)
        atr_now = float(atr_values[i])
        extension = abs(close-ema_now)/atr_now if atr_now > 0 else 99.0
        extension_points = 10 if extension <= 0.75 else 8 if extension <= 1.0 else 5 if extension <= 1.25 else 2 if extension <= 1.5 else 0
        score = macd_points + rsi_points + participation_points + candle_points + extension_points
        details = {"macd_points":macd_points, "rsi_points":rsi_points,
                   "participation_points":participation_points, "candle_points":candle_points,
                   "extension_points":extension_points, "extension_atr":round(extension,2),
                   "volume_expansion":volume_ok, "structure_break":structure_ok}
        if extension > 2.0:
            return {"score":score, "rating":rating, "rsi":round(rsi_now,2),
                    "macd_histogram":round(hist_now,8), **details}, "overextended"

    details.update({"score":round(score,1), "rating":rating,
                    "macd_histogram":round(hist_now,8), "rsi":round(rsi_now,2),
                    "adx":round(adx_now,2)})
    return details, None



def _hourly_start_quality(candles,direction):
    out={"score":0.0,"adx":None,"er":None,"phase":{},"smc":{}}
    if len(candles)<80:return out
    closes=[float(x.close) for x in candles]; volumes=[max(0.0,float(x.volume)) for x in candles]
    last=candles[-1]; e20=s.ema(closes,20); e50=s.ema(closes,50); adx=s.adx_values(candles,14)
    an=float(adx[-1]) if adx and adx[-1] is not None else None
    ap=float(adx[-4]) if adx and len(adx)>=4 and adx[-4] is not None else None
    er=s._timeframe_efficiency_ratio(candles,14); ep=s._timeframe_efficiency_ratio(candles[:-3],14)
    rising_adx=an is not None and ap is not None and an>ap
    rising_er=er is not None and ep is not None and er>ep
    ema_ok=(last.close>e20[-1] and e20[-1]>=e20[-4]) if direction=="BUY" else (last.close<e20[-1] and e20[-1]<=e20[-4])
    avg=sum(volumes[-21:-1])/20.0; vr=volumes[-1]/avg if avg>0 else 0
    rng=max(0,last.high-last.low); pos=(last.close-last.low)/rng if rng>0 else .5
    close_ok=pos>=.60 if direction=="BUY" else pos<=.40
    prior=candles[-21:-1]; bos=last.close>max(x.high for x in prior) if direction=="BUY" else last.close<min(x.low for x in prior)
    avg_range=sum(x.high-x.low for x in prior)/20; expansion=avg_range>0 and rng>=1.15*avg_range
    points=20 if _direction(candles)==direction else 0
    points+=15 if ema_ok else 7 if ((last.close>e20[-1]) if direction=="BUY" else (last.close<e20[-1])) else 0
    points+=15 if rising_adx else 7 if an is not None and an>=14 else 0
    points+=10 if rising_er else 5 if er is not None and er>=.20 else 0
    points+=15 if vr>=1.5 else 10 if vr>=1.15 else 0
    points+=10 if close_ok else 0; points+=10 if expansion else 0; points+=10 if bos else 0
    smc={"bos":bos,"choch":False,"liquidity_sweep":False,"fvg":False,"order_block":False,"score":0}
    if direction=="BUY":
        smc["liquidity_sweep"]=last.low<min(x.low for x in prior) and last.close>min(x.low for x in prior)
        smc["fvg"]=last.low>candles[-3].high
        smc["choch"]=last.close>max(x.high for x in candles[-8:-1])
    else:
        smc["liquidity_sweep"]=last.high>max(x.high for x in prior) and last.close<max(x.high for x in prior)
        smc["fvg"]=last.high<candles[-3].low
        smc["choch"]=last.close<min(x.low for x in candles[-8:-1])
    try:
        if len(candles)>=202:
            atr=s.atr_values(candles,14); a=float(atr[-1] or 0) if atr else 0
            for _,ob in s._smc_build_all_boxes(candles):
                lo,hi=s._smc_price_bounds(ob)
                if ob.bias==(1 if direction=="BUY" else -1) and a>0 and lo-a<=last.close<=hi+a:
                    smc["order_block"]=True; break
    except Exception as exc: LOG.debug("Optional SMC unavailable: %s",exc)
    smc["score"]=min(10,2*sum(bool(smc[k]) for k in ("bos","choch","liquidity_sweep","fvg","order_block")))
    points+=smc["score"]
    out.update({"score":round(min(100,points),1),"adx":round(an,2) if an is not None else None,
        "er":round(float(er),3) if er is not None else None,"phase":s.analyze_hourly_market_phase(candles),
        "smc":smc,"volume_ratio":round(vr,2),"structure_break":bos,
        "adx_rising":rising_adx,"er_rising":rising_er})
    return out


def _entry_gate(bundle,direction):
    checks={}; total=0.0
    for tf,key in (("15m","c15"),("5m","c5")):
        result,reason=_entry_confirmation(bundle.get(key,[]),direction,tf)
        checks[tf]=result or {"reason":reason}
        if reason:return False,checks,f"{tf}_{reason}",total
        total+=float(result["score"])
    if total<55:return False,checks,"score_below_55",total
    return True,checks,None,round(total,1)


def _shared_signal_core(symbol,bundle,engine,direction_override=None,higher_context=None,require_match=False,asof_ms=None):
    if bundle.get("reason")!="ok":return None,"bad_data",None
    c5,c15,c1h=bundle["c5"],bundle["c15"],bundle["c1h"]
    direction=_direction(c1h)
    if direction not in ("BUY","SELL"):return None,"hourly_direction",None
    if require_match and direction_override in ("BUY","SELL") and direction!=direction_override:
        return None,"hourly_daily_conflict",None
    q=_hourly_start_quality(c1h,direction); phase=q.get("phase") or {}
    if q["score"]<30:return None,"hourly_start_quality",None
    if phase.get("regime")=="رنج" and float(phase.get("range_score") or 0)>=85:return None,"hourly_range",None
    if phase.get("phase")=="انتهای روند / احتمال فرسودگی" and q["score"]<55:return None,"hourly_exhaustion",None
    ctx=higher_context or {}; dirs=[ctx.get("4h_direction"),ctx.get("1d_direction")]
    if sum(1 for x in dirs if x in ("BUY","SELL") and x!=direction)==2:return None,"higher_timeframes_opposed",None
    ok,checks,why,score=_entry_gate(bundle,direction)
    if not ok:return None,"entry_"+why,None
    a5=s.adx_values(c5); a15=s.adx_values(c15); er5=s._timeframe_efficiency_ratio(c5,14)
    template={"symbol":symbol,"direction":direction,"engine":engine,"signal_type":"shared_hourly_trend_start_entry",
        "score":round(score,1),"entry_score":score,"hourly_start_quality":q["score"],"hourly_quality":q,
        "adx_1h":q.get("adx"),"er_1h":q.get("er"),
        "adx_5m":round(float(a5[-1]),2) if a5 and a5[-1] is not None else None,
        "adx_15m":round(float(a15[-1]),2) if a15 and a15[-1] is not None else None,
        "er_5m":round(float(er5),3) if er5 is not None else None,"entry_checks":checks,
        "hourly_phase":phase,"higher_context":ctx,"smc":q.get("smc"),
        "change1h":s.change_1h(c15),"change24h":None,"change7d":None}
    c1=s.fetch_candles(symbol,"1m",ONE_MIN_MS)
    if len(c1)<45 or s.candle_is_stale(c1[-1],ONE_MIN_MS,now_ms=asof_ms) or _direction(c1)!=direction:
        return None,"one_minute_pending",template
    template["entry_checks"]["1m"]={"confirmed":True,"impulse_macd_direction":direction}
    template["signal_price"]=float(c1[-1].close); template["confirmed_at"]=int(c1[-1].time)+ONE_MIN_MS
    return template,None,None


def _engine_one(symbol,bundle):
    return _shared_signal_core(symbol,bundle,"ENGINE_1_GENERAL")


def _hourly_phase_blocks_signal(phase):
    return (not isinstance(phase,dict) or
        (phase.get("regime")=="رنج" and float(phase.get("range_score") or 0)>=85) or
        (phase.get("phase")=="انتهای روند / احتمال فرسودگی" and float(phase.get("trend_score") or 0)<35))


def _check_pending_one_minute(template):
    try:
        hourly=s.fetch_candles(template["symbol"],"1h",60*60*1000)
        q=_hourly_start_quality(hourly,template["direction"])
        if q.get("score",0)<25 or _hourly_phase_blocks_signal(q.get("phase")):
            return {"_discard_pending":True,"_discard_reason":"hourly_trend_invalid"}
        candles=s.fetch_candles(template["symbol"],"1m",ONE_MIN_MS)
        if len(candles)<45 or s.candle_is_stale(candles[-1],ONE_MIN_MS) or _direction(candles)!=template["direction"]:return None
        item=dict(template); item["entry_checks"]=dict(template.get("entry_checks") or {})
        item["entry_checks"]["1m"]={"confirmed":True,"impulse_macd_direction":template["direction"],"confirmed_from_pending":True}
        item["signal_price"]=float(candles[-1].close); item["confirmed_at"]=int(candles[-1].time)+ONE_MIN_MS
        return item
    except Exception as exc:
        LOG.warning("Pending 1m confirmation failed for %s: %s",template.get("symbol"),exc); return None


def _engine_two(symbol,bundle,daily_metrics,asof_ms=None):
    """Daily impulse/continuation hunter; 1h is context, never the sole trend horizon."""
    if bundle.get("reason")!="ok": return None,"bad_data",None
    daily=s.fetch_candles(symbol,"1d",DAILY_MS)
    if len(daily)<45 or s.candle_is_stale(daily[-1],DAILY_MS,now_ms=asof_ms):
        return None,"daily_data",None
    setup=(daily_metrics or {}).get("daily_impulse") or _daily_impulse_quality(daily)
    daily_dir=setup.get("direction")
    adx_series=s.adx_values(daily,14)
    adx1d=adx_series[-1] if adx_series and adx_series[-1] is not None else None
    er1d=s._daily_efficiency_ratio(daily,14)
    daily_score=float((daily_metrics or {}).get("daily_score") or
                     (s._daily_strength_score(adx1d,er1d) if adx1d is not None and er1d is not None else 0.0))
    impulse_score=float(setup.get("score") or 0.0)
    # Either an unusually strong one-day participation event (ALLO-like),
    # or an established multi-day ADX+ER trend can activate this engine.
    impulse_active=daily_dir in ("BUY","SELL") and impulse_score>=65
    trend_dir=_direction(daily)
    continuation_active=(trend_dir in ("BUY","SELL") and adx1d is not None and adx1d>=20
                         and er1d is not None and er1d>=0.35 and daily_score>=45)
    if impulse_active:
        direction=daily_dir
        setup_type="daily_inflow_outflow_impulse"
    elif continuation_active:
        direction=trend_dir
        setup_type="multi_day_trend_continuation"
    else:
        return None,"daily_trend_quality",None
    if continuation_active and direction!=daily_dir and impulse_active:
        return None,"daily_direction_conflict",None

    # 4h confirms the larger structure; 1h may be in a pullback and is not a mandatory direction gate.
    h4=s.fetch_candles(symbol,"4h",4*60*60*1000)
    if len(h4)<60 or s.candle_is_stale(h4[-1],4*60*60*1000,now_ms=asof_ms):
        return None,"four_hour_data",None
    h4_dir=_direction(h4)
    h4_closes=[float(x.close) for x in h4]
    h4_ema=s.ema(h4_closes,20)
    h4_aligned=bool(h4_ema[-1] is not None and
        ((h4_closes[-1]>h4_ema[-1] and h4_ema[-1]>h4_ema[-4]) if direction=="BUY"
         else (h4_closes[-1]<h4_ema[-1] and h4_ema[-1]<h4_ema[-4])))
    if h4_dir not in (None,direction) and not h4_aligned:
        return None,"four_hour_opposed",None

    entry_ok,entry_checks,entry_reason,entry_score=_entry_gate(bundle,direction)
    if not entry_ok: return None,"entry_"+entry_reason,None
    h1=bundle["c1h"]
    hourly_phase=s.analyze_hourly_market_phase(h1)
    if _hourly_phase_blocks_signal(hourly_phase):
        return None,"hourly_range_or_exhaustion",None
    a1=s.adx_values(h1); adx1h=a1[-1] if a1 and a1[-1] is not None else None
    er1h=s._timeframe_efficiency_ratio(h1,14)
    h1_dir=_direction(h1)
    template={"symbol":symbol,"direction":direction,"engine":"ENGINE_2_TREND_HUNTER",
        "signal_type":setup_type,"score":round(entry_score,1),
        "daily_direction":direction,"daily_trend_score":round(daily_score,1),
        "daily_impulse_score":round(impulse_score,1),"daily_impulse":setup,
        "adx_1d":round(float(adx1d),2) if adx1d is not None else None,
        "er_1d":round(float(er1d),3) if er1d is not None else None,
        "adx_1h":round(float(adx1h),2) if adx1h is not None else None,
        "er_1h":round(float(er1h),3) if er1h is not None else None,
        "4h_direction":h4_dir or "N/A","4h_aligned":h4_aligned,
        "1h_direction":h1_dir or "N/A","entry_checks":entry_checks,
        "entry_score":entry_score,"change1h":s.change_1h(bundle["c15"]),
        "change24h":setup.get("change_1d"),"change7d":None}
    c1=s.fetch_candles(symbol,"1m",ONE_MIN_MS)
    if len(c1)<45 or s.candle_is_stale(c1[-1],ONE_MIN_MS,now_ms=asof_ms) or _direction(c1)!=direction:
        return None,"one_minute_pending",template
    template["entry_checks"]["1m"]={"confirmed":True,"impulse_macd_direction":direction}
    template["entry_checks"]["daily"]={"confirmed":True,"setup_type":setup_type,
        "daily_impulse_score":round(impulse_score,1),"daily_trend_score":round(daily_score,1)}
    template["signal_price"]=float(c1[-1].close)
    template["confirmed_at"]=int(c1[-1].time)+ONE_MIN_MS
    return template,None,None

def run_scanner3(manual_report=False):
    state=s.load_state()
    st=state[s.STATE_KEY]
    now=int(time.time()*1000)
    today=datetime.now(s.REPORT_TIMEZONE).date().isoformat()
    if st.get("daily_signal_history_date_tehran")!=today:
        st["daily_signal_history_date_tehran"]=today; st["daily_signal_history"]=[]
    instruments=s.get_instruments(); tickers=s.get_tickers()
    try: btc=s.pick_btc_symbol(instruments)
    except Exception: btc="PF_XBTUSD"
    hour=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00Z")
    if (st.get("scanner3_basket_hour_utc")!=hour or not st.get("scanner3_baskets_ready")
            or st.get("scanner3_daily_impulse_version") != 2):
        movers,trend,changes,metrics,daily_impulse=build_baskets(instruments,tickers,btc)
        st.update({"scanner3_basket_hour_utc":hour,"scanner3_daily_mover_basket":movers,
            "scanner3_strength_basket":trend,"scanner3_daily_changes":changes,
            "scanner3_strength_metrics":metrics,"scanner3_daily_impulse_basket":daily_impulse,
            "scanner3_daily_impulse_version":2,
            "scanner3_baskets_ready":len(movers)==20 and len(trend)==20})
    movers=list(st.get("scanner3_daily_mover_basket",[]))
    trend=list(st.get("scanner3_strength_basket",[]))
    daily_impulse=list(st.get("scanner3_daily_impulse_basket",[]))
    symbols=sorted(set(movers)|set(trend)|set(daily_impulse)|{btc,s.XAUT_SYMBOL})
    bundles={}
    with ThreadPoolExecutor(max_workers=s.WORKERS) as pool:
        futures={pool.submit(s.fetch_symbol_bundle,x):x for x in symbols}
        for f in as_completed(futures):
            sym=futures[f]
            try: _,data=f.result()
            except Exception as exc: data={"reason":"fetch_or_analysis_error","error":str(exc)}
            bundles[sym]=data
    basket_hourly_phases={}
    for sym in symbols:
        bundle=bundles.get(sym,{})
        candles=bundle.get("c1h",[]) if bundle.get("reason")=="ok" else []
        try:
            phase=s.analyze_hourly_market_phase(candles) if candles else {"regime":"داده ناکافی","phase":"نامشخص","trend_score":None,"range_score":None,"macd_event":"N/A"}
        except Exception as exc:
            LOG.warning("Hourly phase unavailable for %s: %s",sym,exc)
            phase={"regime":"داده ناکافی","phase":"نامشخص","trend_score":None,"range_score":None,"macd_event":"N/A"}
        basket_hourly_phases[sym]=phase
    final=[]; reasons={}
    pending=st.setdefault("scanner3_engine1_pending_1m",{})
    pending2=st.setdefault("scanner3_engine2_pending_1m",{})
    pending_confirmed=[]
    # Both engines' qualified setups bypass earlier filters on later cycles: only 1m MACD is rechecked.
    for engine_index,queue in enumerate((pending,pending2),1):
        for pending_key,template in list(queue.items()):
            candidate=_check_pending_one_minute(template)
            if candidate and candidate.get("_discard_pending"):
                queue.pop(pending_key,None)
                reject_key=f"engine{engine_index}_"+candidate.get("_discard_reason","rejected")
                reasons[reject_key]=reasons.get(reject_key,0)+1
                continue
            if candidate:
                candidate["change24h"]=s.ticker_change_24h(tickers.get(candidate["symbol"]))
                candidate["change7d"]=None
                final.append(candidate)
                pending_confirmed.append((queue,pending_key))
    for queue,pending_key in pending_confirmed:
        queue.pop(pending_key,None)
    pending_symbols={str(item.get("symbol")) for item in pending.values()}
    pending2_symbols={str(item.get("symbol")) for item in pending2.values()}
    for sym in symbols:
        bundle=bundles.get(sym,{})
        if sym not in pending_symbols:
            candidate,reason,pending_template=_engine_one(sym,bundle)
            if reason=="one_minute_pending" and pending_template:
                pending_key=f'{sym}:{pending_template["direction"]}'
                pending[pending_key]=pending_template
            elif reason:
                reasons["engine1_"+reason]=reasons.get("engine1_"+reason,0)+1
            if candidate:
                candidate["change24h"]=s.ticker_change_24h(tickers.get(sym))
                candidate["change7d"]=None
                final.append(candidate)
        if (sym in trend or sym in daily_impulse) and sym not in pending2_symbols:
            candidate2,reason2,pending_template2=_engine_two(sym,bundle,st.get("scanner3_strength_metrics",{}).get(sym,{}))
            if reason2=="one_minute_pending" and pending_template2:
                pending_key=f'{sym}:{pending_template2["direction"]}'
                pending2[pending_key]=pending_template2
            elif reason2:
                reasons["engine2_"+reason2]=reasons.get("engine2_"+reason2,0)+1
            if candidate2:
                candidate2["change24h"]=s.ticker_change_24h(tickers.get(sym))
                candidate2["change7d"]=None
                final.append(candidate2)
    # Deduplicate only within the same engine, symbol, direction and closed-candle timestamp.
    unique={}
    for item in final:
        key=(item["engine"],item["symbol"],item["direction"],item["confirmed_at"])
        unique[key]=item
    final=list(unique.values())
    cooldowns=s._active_signal_cooldowns(st.get("signal_cooldowns_until",{}),now)
    emitted=[]
    for item in final:
        # Engine queues are independent; one engine cannot suppress another engine's same-symbol signal.
        key=f'{item["engine"]}:{item["symbol"]}:{item["direction"]}'
        last=int(st.setdefault("engine_last_signal_ms",{}).get(key,0) or 0)
        if now-last < s.SIGNAL_COOLDOWN_MS: continue
        st["engine_last_signal_ms"][key]=now
        emitted.append(item)
    history=st.setdefault("daily_signal_history",[])
    for item in emitted:
        history.append({"symbol":item["symbol"],"direction":item["direction"],
            "engine":item["engine"],"signal_type":item["signal_type"],
            "signal_time_ms":item["confirmed_at"],"signal_price":item["signal_price"],
            "score":item["score"]})
    history=history[-500:]
    st["daily_signal_history"]=history
    counts={"symbols_scanned":len(symbols),"data_errors":sum(1 for x in bundles.values() if x.get("reason")!="ok"),
        "engine1_pending_1m":len(pending),"engine2_pending_1m":len(pending2),
        "engine1_signals":sum(1 for x in emitted if x["engine"]=="ENGINE_1_GENERAL"),
        "engine2_signals":sum(1 for x in emitted if x["engine"]=="ENGINE_2_TREND_HUNTER"),
        "engine1_candidates":sum(1 for x in final if x["engine"]=="ENGINE_1_GENERAL"),
        "engine2_candidates":sum(1 for x in final if x["engine"]=="ENGINE_2_TREND_HUNTER"),
        **reasons}
    st["last_cycle_filter_rejections"]=counts; st["last_cycle_filter_rejections_at_ms"]=now
    s.save_state(state)
    initial=st.get("initial_status_report_visible_sent") is True
    if not emitted and initial and not manual_report:
        return 0
    # 7.97 report renderer and Telegram delivery are retained; only the baskets and signal engines differ.
    btcdata=bundles.get(btc,{})
    if btcdata.get("reason")!="ok": btcdata={"reason":"unavailable","macd_30m_direction":"N/A","macd_5m_direction":"N/A","rsi_1h":None}
    btcdata["macd_30m_direction"]=s.impulse_macd_direction(btcdata.get("c30",[])) or "N/A" if btcdata.get("reason")=="ok" else "N/A"
    ordered=sorted(emitted,key=lambda x:(x["engine"],x["symbol"],x["direction"]))
    for item in ordered:
        symbol_bundle=bundles.get(item["symbol"],{})
        try:
            item["report_technical_ratings"],item["report_impulse_macd"]=s.fetch_signal_reporting_indicators(item["symbol"],symbol_bundle)
        except Exception as exc:
            LOG.warning("Report indicators unavailable for %s: %s",item["symbol"],exc)
            item["report_technical_ratings"]={tf:"N/A" for tf in ("5m","15m","30m","1h","4h","1d")}
            item["report_impulse_macd"]={tf:"N/A" for tf in ("5m","15m","30m","1h","4h","1d")}
        item["report_hourly_phase"]=s.analyze_hourly_market_phase(symbol_bundle.get("c1h",[]))
    ratings=s.fetch_technical_ratings([btc],bundles=bundles)
    btc_ratings=s.fetch_btc_reporting_technical_ratings(btc,btcdata,ratings.get(btc,{}))
    report_date,report_number=s._next_report_number(st)
    strength_metrics=st.get("scanner3_strength_metrics",{})
    for item in ordered:
        m=strength_metrics.get(item["symbol"],{})
        item["adx_1d"]=m.get("adx_1d"); item["er_1d"]=m.get("er_1d"); item["daily_score"]=m.get("daily_score")
    message=s.build_report(report_number,btc,btcdata,ordered,btcdata.get("rsi_1h"),btc_ratings,
        weekly_basket=movers,strength_basket=trend,weekly_changes=changes,
        daily_strength_metrics=strength_metrics,daily_mover_basket=[],
        daily_mover_changes={},xaut_symbol=s.XAUT_SYMBOL,
        xaut_data=bundles.get(s.XAUT_SYMBOL,{}),include_signal_technical_details=True,
        basket_hourly_phases=basket_hourly_phases)
    message=message.replace("Scanner 7.97","Scanner 3")
    message=message.replace("WEEKLY +10","DAILY +10").replace("WEEKLY -10","DAILY -10")
    message+="\n\n🧭 موتور ۱: شکار عمومی دوطرفه | موتور ۲: شکار جرقه ورود پول روزانه و ادامه روند چندروزه"
    if manual_report:
        message+=f"\nسبد حرکت روزانه: {len(movers)}/20 | سبد ADX+ER روزانه: {len(trend)}/20 | جرقه روزانه: {len(daily_impulse)}"
    daily_hunter_items=[x for x in ordered if x.get("engine")=="ENGINE_2_TREND_HUNTER"]
    if daily_hunter_items:
        message+="\n\n📈 کیفیت روند بزرگ‌تر از یک‌ساعت و نقطه ورود"
        for item in daily_hunter_items:
            q=item.get("daily_impulse") or {}
            message+=(
                f"\n{item['symbol']} {item['direction']} | نوع: {item.get('signal_type')} "
                f"| امتیاز جرقه روزانه: {item.get('daily_impulse_score',0):.0f}/100 "
                f"| ADX/ER روزانه: {item.get('adx_1d')} / {item.get('er_1d')} "
                f"| تغییر ۲۴ساعت: {q.get('change_1d')}% "
                f"| حجم نسبت به میانگین ۲۰روزه: {q.get('volume_ratio')}x "
                f"| شکست ساختار: {'بله' if q.get('structure_break') else 'خیر'} "
                f"| امتیاز ورود ۱۵m/۵m: {item.get('entry_score')} "
                f"| قیمت ورود: {item.get('signal_price')}"
            )
    if manual_report:
        message+="\n\n📊 آمار چرخه و مراحل رد فیلترها\n"
        summary_keys=("symbols_scanned","data_errors","engine1_candidates","engine2_candidates","engine1_signals","engine2_signals")
        message+=f"\nسبد حرکت روزانه: {len(movers)}/20 | سبد ADX+ER روزانه: {len(trend)}/20 | جرقه روزانه: {len(daily_impulse)}"
        message+="\n".join(f"{k}: {counts.get(k,0)}" for k in summary_keys)
        stage_labels={
            "bad_data":"داده نامعتبر/ناقص",
            "15m_direction":"جهت ایمپالس ۱۵ دقیقه",
            "entry_15m_entry_history":"تاریخچه ورود ۱۵ دقیقه",
            "entry_15m_indicator_warmup":"آماده‌نبودن اندیکاتور ۱۵ دقیقه",
            "entry_5m_entry_history":"تاریخچه ورود ۵ دقیقه",
            "entry_5m_indicator_warmup":"آماده‌نبودن اندیکاتور ۵ دقیقه",
            "entry_score_below_70":"امتیاز ورود کمتر از ۷۰",
            "entry_5m_overextended":"ورود بیش‌ازحد کشیده در ۵ دقیقه",
            "daily_data":"داده روزانه ناکافی/قدیمی",
            "daily_trend_quality":"کیفیت روند یا جرقه ورود پول روزانه کافی نیست",
            "daily_direction_conflict":"تعارض جهت جرقه و روند روزانه",
            "four_hour_data":"داده چهارساعته ناکافی/قدیمی",
            "four_hour_opposed":"ساختار چهارساعته مخالف روند روزانه",
            "daily_hourly_direction":"ناهم‌جهتی روزانه و ساعتی",
            "hourly_strength":"قدرت ADX/ER ساعتی ناکافی",
            "hourly_history":"تاریخچه ساعتی ناکافی",
            "no_rest_compression":"نبود فشردگی/استراحت پیش از موج",
            "one_minute_pending":"در انتظار تأیید مکدی یک‌دقیقه (در چرخه‌های بعدی بازبینی می‌شود)",
            "hourly_range_or_exhaustion":"بازار یک‌ساعته رنج یا در مرحله انتهایی روند است",
            "hourly_trend_gate":"روند ساعتی هم‌جهت/قدرتمند نیست یا بازار رنج/انتهایی است",
        }
        rejected=[]
        for key,value in sorted(counts.items()):
            if key.startswith("engine1_") or key.startswith("engine2_"):
                engine,stage=key.split("_",1)
                engine_label="موتور ۱" if engine=="engine1" else "موتور ۲"
                rejected.append(f"{engine_label} | {stage_labels.get(stage,stage.replace('_',' '))}: {value}")
        message+="\n\nمراحل رد فیلترها (تعداد نماد):\n"+("\n".join(rejected) if rejected else "در این چرخه موردی رد نشده است.")
        prices={}
        syms=sorted({x["symbol"] for x in history})
        with ThreadPoolExecutor(max_workers=s.WORKERS) as pool:
            fs={pool.submit(s._fetch_latest_closed_1m_price,x):x for x in syms}
            for f in as_completed(fs):
                try: k,v=f.result(); prices[k]=v
                except Exception: prices[fs[f]]=None
        message+="\n\n"+s._daily_signal_history_text(history,prices)
    images=[]
    try:
        import tempfile
        with tempfile.TemporaryDirectory(prefix="scanner3_charts_") as d:
            try:
                a,b=s.create_btc_chart_images(btc,d); images.extend([(a,"BTC | 30m"),(b,"BTC | 1h")])
            except Exception as exc: LOG.warning("BTC chart failed: %s",exc)
            try: images.append((s.create_symbol_1h_chart(s.XAUT_SYMBOL,d,"xaut_1h.png"),"XAUT | 1h"))
            except Exception as exc: LOG.warning("XAUT chart failed: %s",exc)
            for item in ordered:
                if item["symbol"] in {btc,s.XAUT_SYMBOL}: continue
                try: images.append((s.create_symbol_1h_chart(item["symbol"],d,item["symbol"]+"_1h.png"),item["symbol"]+" | 1h"))
                except Exception as exc: LOG.warning("Chart failed for %s: %s",item["symbol"],exc)
            buttons=list(dict.fromkeys(movers+trend))
            delivered=s.send_telegram_report_with_images(message,images,buttons)
    except Exception as exc:
        LOG.exception("Scanner3 report failed: %s",exc); delivered=False
    if delivered:
        st["report_date_tehran"]=report_date; st["report_counter_tehran"]=report_number
        st["initial_status_report_sent"]=True; st["initial_status_report_visible_sent"]=True
        st["daily_signal_count_tehran_date"]=today; st["daily_signal_count"]=len(history)
    s.save_state(state)
    return 0
