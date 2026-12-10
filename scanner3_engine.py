#!/usr/bin/env python3
"""Scanner 3: one shared signal core, two routes for selecting symbols."""
from __future__ import annotations
import logging, math, time
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
import scanner as s

LOG=logging.getLogger("scanner3.engine")
TOP_GAINERS=21
TOP_LOSERS=21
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

def _intraday_24h_impulse_quality(daily,h1,change_24h,h4=None):
    """Score rolling 24h flow with 4h volume/structure confirmation and daily context."""
    base=_daily_impulse_quality(daily)
    try:
        change=float(change_24h)
        if len(h1)<30 or abs(change)<1.0:
            return base
        direction="BUY" if change>0 else "SELL"
        recent=h1[-24:]
        if len(recent)<24 or h1[-25].close<=0:return base
        volume_24h=sum(max(0.0,float(x.volume)) for x in recent)
        prior_daily_volumes=[max(0.0,float(x.volume)) for x in daily[-21:-1]]
        avg_daily_volume=sum(prior_daily_volumes)/len(prior_daily_volumes) if prior_daily_volumes else 0.0
        volume_ratio=volume_24h/avg_daily_volume if avg_daily_volume>0 else None
        high_24h=max(float(x.high) for x in recent); low_24h=min(float(x.low) for x in recent)
        close=float(recent[-1].close)
        close_position=(close-low_24h)/(high_24h-low_24h) if high_24h>low_24h else 0.5
        directional_close=close_position if direction=="BUY" else 1.0-close_position
        prior_high=max(float(x.high) for x in daily[-21:-1]); prior_low=min(float(x.low) for x in daily[-21:-1])
        structure_break=close>prior_high if direction=="BUY" else close<prior_low
        move_points=20 if abs(change)>=12 else 16 if abs(change)>=8 else 12 if abs(change)>=5 else 7
        volume_points=25 if volume_ratio is not None and volume_ratio>=3 else 20 if volume_ratio is not None and volume_ratio>=2 else 14 if volume_ratio is not None and volume_ratio>=1.5 else 7 if volume_ratio is not None and volume_ratio>=1.2 else 0
        close_points=15 if directional_close>=0.85 else 11 if directional_close>=0.70 else 6 if directional_close>=0.60 else 0
        structure_points=15 if structure_break else 0
        adx_points=10 if base.get("adx_rising") else 5 if (base.get("adx_1d") or 0)>=22 else 0
        er_points=5 if base.get("er_rising") else 0
        ema_points=5 if base.get("ema20_aligned") and base.get("direction")==direction else 0
        base_score=float(move_points+volume_points+close_points+structure_points+adx_points+er_points+ema_points)
        h4_details={"volume_ratio_4h":None,"adx_4h":None,"er_4h":None,
                    "adx_4h_rising":False,"er_4h_rising":False,"structure_break_4h":False}
        h4_points=0
        if h4 and len(h4)>=30:
            recent4=h4[-4:]; prior4=h4[-24:-4]
            prior4_volume=sum(max(0.0,float(x.volume)) for x in prior4)
            avg4_volume=(prior4_volume/5.0) if prior4_volume>0 else 0.0
            current4_volume=sum(max(0.0,float(x.volume)) for x in recent4)
            ratio4=current4_volume/avg4_volume if avg4_volume>0 else None
            adx4=s.adx_values(h4,14); adx_now=float(adx4[-1]) if adx4 and adx4[-1] is not None else None
            adx_prev=float(adx4[-4]) if adx4 and len(adx4)>=4 and adx4[-4] is not None else None
            er_now=s._timeframe_efficiency_ratio(h4,14)
            er_prev=s._timeframe_efficiency_ratio(h4[:-3],14)
            adx_rising=adx_now is not None and adx_prev is not None and adx_now>adx_prev
            er_rising=er_now is not None and er_prev is not None and er_now>er_prev
            high4=max(float(x.high) for x in recent4); low4=min(float(x.low) for x in recent4)
            close4=float(recent4[-1].close)
            pos4=(close4-low4)/(high4-low4) if high4>low4 else 0.5
            directional_pos=pos4 if direction=="BUY" else 1.0-pos4
            prior_high4=max(float(x.high) for x in h4[-24:-4])
            prior_low4=min(float(x.low) for x in h4[-24:-4])
            structure4=close4>prior_high4 if direction=="BUY" else close4<prior_low4
            range_now=sum(float(x.high)-float(x.low) for x in recent4)
            range_base=sum(float(x.high)-float(x.low) for x in prior4)/5.0
            range_expand=range_base>0 and range_now>=1.15*range_base
            h4_points=(6 if ratio4 is not None and ratio4>=2.0 else 4 if ratio4 is not None and ratio4>=1.3 else 0)
            h4_points+=(4 if adx_rising else 0)+(3 if er_rising else 0)
            h4_points+=(3 if directional_pos>=0.75 else 1 if directional_pos>=0.60 else 0)
            h4_points+=(2 if range_expand else 0)+(2 if structure4 else 0)
            h4_details={"volume_ratio_4h":round(ratio4,2) if ratio4 is not None else None,
                "adx_4h":round(adx_now,2) if adx_now is not None else None,
                "er_4h":round(float(er_now),3) if er_now is not None else None,
                "adx_4h_rising":adx_rising,"er_4h_rising":er_rising,
                "structure_break_4h":structure4}
        score=min(100.0,base_score*0.8+h4_points)
        return {**base,"score":round(score,1),"direction":direction,"change_1d":round(change,2),
            "volume_ratio":round(volume_ratio,2) if volume_ratio is not None else None,
            "close_strength":round(directional_close,3),"structure_break":structure_break,
            "score_parts":{"move":move_points,"volume_24h":volume_points,"close":close_points,
                "structure_1d":structure_points,"adx_1d":adx_points,"er_1d":er_points,
                "ema_1d":ema_points,"higher_timeframe_4h":h4_points},
            **h4_details,"source":"rolling_24h_plus_4h_daily_context"}
    except (TypeError,ValueError,ZeroDivisionError,IndexError):
        return base


def build_baskets(instruments,tickers,btc,spot_instruments=None,spot_tickers=None,excluded_symbols=None):
    """Build the two original Futures baskets and a cross-market Spot+Futures large-move basket."""
    excluded={str(x).upper() for x in (excluded_symbols or [])}
    futures_candidates=[x for x in _preferred_instruments(instruments,tickers,btc) if x not in excluded]
    spot_instruments=spot_instruments or []
    spot_tickers=spot_tickers or {}
    all_tickers={**tickers,**spot_tickers}
    # Bound Spot OHLC traffic to the 250 most liquid USD-quoted pairs by 24h notional.
    spot_ranked=sorted(
        (row for row in spot_instruments if row.get("symbol") in spot_tickers
         and str(row.get("symbol","")).upper() not in excluded),
        key=lambda row: float(spot_tickers[row["symbol"]].get("last") or 0.0)
                      * float(spot_tickers[row["symbol"]].get("volume24h") or 0.0),
        reverse=True,
    )[:250]
    discovery_candidates=sorted(set(futures_candidates)|{
        str(row.get("symbol")) for row in spot_ranked if row.get("symbol")
    })
    daily_change={}; strength={}; daily_setups={}; discovery_metrics={}

    def one(sym):
        daily=s.fetch_candles(sym,"1d",DAILY_MS)
        if len(daily)<35 or s.candle_is_stale(daily[-1],DAILY_MS):
            return sym,None,None,None
        change=s.ticker_change_24h(all_tickers.get(sym))
        h1=None
        if sym.startswith("SPOT:"):
            # Spot ticker "o" is a UTC-day open; use closed 1h candles for rolling 24h.
            h1=s.fetch_candles(sym,"1h",60*60*1000)
            if len(h1)>=25 and h1[-25].close>0:
                change=(float(h1[-1].close)/float(h1[-25].close)-1.0)*100.0
        if change is None and daily[-2].close>0:
            change=(float(daily[-1].close)/float(daily[-2].close)-1.0)*100.0
        adxs=s.adx_values(daily,s.DAILY_STRENGTH_LENGTH)
        adx=adxs[-1] if adxs else None
        er=s._daily_efficiency_ratio(daily,s.DAILY_STRENGTH_LENGTH)
        metrics={}
        if adx is not None and er is not None:
            metrics={"adx_1d":float(adx),"er_1d":float(er),
                     "daily_score":s._daily_strength_score(float(adx),float(er))}
        setup=_daily_impulse_quality(daily)
        # Re-evaluate the rolling 24h participation before the daily candle closes.
        if change is not None and (abs(float(change))>=1.0 or setup.get("score",0)>=35):
            try:
                if h1 is None: h1=s.fetch_candles(sym,"1h",60*60*1000)
                h4=s.fetch_candles(sym,"4h",4*60*60*1000)
                if h4 and s.candle_is_stale(h4[-1],4*60*60*1000): h4=None
                setup=_intraday_24h_impulse_quality(daily,h1,change,h4)
            except Exception as exc:
                LOG.debug("Rolling 24h impulse unavailable for %s: %s",sym,exc)
        if setup and setup.get("direction") in ("BUY","SELL"):
            metrics.update({"daily_impulse_score":setup.get("score"),
                "daily_impulse_direction":setup.get("direction"),"daily_impulse":setup,
                "volume_ratio_4h":setup.get("volume_ratio_4h"),
                "adx_4h":setup.get("adx_4h"),"er_4h":setup.get("er_4h"),
                "adx_4h_rising":setup.get("adx_4h_rising"),
                "er_4h_rising":setup.get("er_4h_rising"),
                "market":"spot" if sym.startswith("SPOT:") else "futures"})
        return sym,float(change) if change is not None else None,metrics,setup

    with ThreadPoolExecutor(max_workers=s.WORKERS) as pool:
        futures=[pool.submit(one,sym) for sym in discovery_candidates]
        for future in as_completed(futures):
            try:
                sym,change,metrics,setup=future.result()
                if change is not None: daily_change[sym]=change
                if "daily_score" in metrics and not sym.startswith("SPOT:"): strength[sym]=metrics
                if metrics: discovery_metrics[sym]=metrics
                # Early participation is enough to enter discovery; the common signal core
                # applies the strict 1h/15m/5m/1m entry logic afterwards.
                if setup and setup.get("score",0)>=55 and setup.get("direction") in ("BUY","SELL"):
                    daily_setups[sym]=setup
            except Exception as exc:
                LOG.warning("Daily discovery candidate failed: %s",exc)

    gainers=sorted(((sym,value) for sym,value in daily_change.items()
                    if not sym.startswith("SPOT:") and value>0),
                   key=lambda item:(-item[1],item[0]))[:TOP_GAINERS]
    losers=sorted(((sym,value) for sym,value in daily_change.items()
                   if not sym.startswith("SPOT:") and value<0),
                  key=lambda item:(item[1],item[0]))[:TOP_LOSERS]
    strength_rank=sorted(((sym,data["daily_score"]) for sym,data in strength.items()),
                         key=lambda item:(-item[1],item[0]))[:TOP_STRENGTH]
    mover=[item[0] for item in gainers+losers]
    trend=[item[0] for item in strength_rank]
    # Keep both spot and futures symbols distinct; do not silently substitute one market for another.
    impulse=sorted(daily_setups,key=lambda sym:(-float(daily_setups[sym].get("score",0)),sym))[:30]
    LOG.info("Scanner3 baskets UTC-hour: futures=%d, general=%d/42, ADX+ER=%d/20, Spot+Futures discovery=%d/30",
             len(futures_candidates),len(mover),len(trend),len(impulse))
    return mover,trend,daily_change,strength,impulse,discovery_metrics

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
    # Use the same LazyBear Impulse MACD implementation as the 1h start gate.
    macd, macd_signal = s.impulse_macd_series(candles)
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



def _hourly_start_quality(candles,direction,order_block_15m=False):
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
    # SMC is sourced only from the exact Scanner 7.97 LuxAlgo Internal/Swing
    # Order Block builder used by the mandatory 15m start gate. Do not invent
    # parallel BOS/CHOCH/sweep/FVG approximations here.
    smc={"order_block_15m":bool(order_block_15m),
         "algorithm":"scanner.py::_smc_build_all_boxes (Scanner 7.97)",
         "score":2 if order_block_15m else 0}
    points+=smc["score"]
    out.update({"score":round(min(100,points),1),"adx":round(an,2) if an is not None else None,
        "er":round(float(er),3) if er is not None else None,"phase":s.analyze_hourly_market_phase(candles),
        "smc":smc,"volume_ratio":round(vr,2),"structure_break":bos,
        "adx_rising":rising_adx,"er_rising":rising_er})
    return out


def _hourly_regime_matches_direction(phase, direction):
    """A BUY/SELL is valid only inside the same directional 1h market regime."""
    expected = "روند صعودی" if direction == "BUY" else "روند نزولی" if direction == "SELL" else None
    return isinstance(phase, dict) and expected is not None and phase.get("regime") == expected


def _hourly_pullback_rest_confirmed(c1h, direction):
    """Require a completed 1h pause/pullback followed by a fresh candle in trend direction."""
    if len(c1h) < 8 or direction not in ("BUY", "SELL"):
        return False
    recent = c1h[-6:]
    closes = [float(x.close) for x in recent]
    if direction == "BUY":
        counter_move = any(closes[i] < closes[i-1] for i in range(1, len(closes)-1))
        resumed = float(recent[-1].close) > float(recent[-2].close) and float(recent[-1].close) > float(recent[-1].open)
    else:
        counter_move = any(closes[i] > closes[i-1] for i in range(1, len(closes)-1))
        resumed = float(recent[-1].close) < float(recent[-2].close) and float(recent[-1].close) < float(recent[-1].open)
    prior_ranges = [max(0.0, float(x.high)-float(x.low)) for x in c1h[-7:-4]]
    rest_ranges = [max(0.0, float(x.high)-float(x.low)) for x in c1h[-4:-1]]
    prior_avg = sum(prior_ranges)/len(prior_ranges) if prior_ranges else 0.0
    rest_avg = sum(rest_ranges)/len(rest_ranges) if rest_ranges else 0.0
    compressed_rest = prior_avg > 0 and rest_avg <= prior_avg * 0.85
    return bool(resumed and (counter_move or compressed_rest))


def _entry_gate(bundle,direction):
    checks={}; total=0.0
    for tf,key in (("15m","c15"),("5m","c5")):
        result,reason=_entry_confirmation(bundle.get(key,[]),direction,tf)
        checks[tf]=result or {"reason":reason}
        if reason:return False,checks,f"{tf}_{reason}",total
        total+=float(result["score"])
    if total<55:return False,checks,"score_below_55",total
    return True,checks,None,round(total,1)


def _hourly_macd_smc_start(c1h,c15):
    """Require a fresh closed 1h Impulse MACD crossover and the first aligned 15m SMC OB breakout."""
    if len(c1h)<45:
        return None,"hourly_macd_history"
    md,signal_line=s.impulse_macd_series(c1h)
    transitions=s.impulse_macd_transition_markers(md,signal_line)
    if not transitions:
        return None,"hourly_macd_no_cross"
    cross_index,direction=transitions[-1]
    age=len(c1h)-1-cross_index
    if age<0 or age>4:
        return None,"hourly_macd_cross_expired"
    cross_close_ms=int(c1h[cross_index].time)+60*60*1000
    if len(c15)<max(202,s.SMC_OB_ATR_LENGTH+2):
        return None,"smc_15m_history"
    try:
        boxes=s._smc_build_all_boxes(c15)
    except Exception as exc:
        LOG.warning("15m SMC Order Block calculation failed: %s",exc)
        return None,"smc_15m_calculation"
    expected_bias=1 if direction=="BUY" else -1
    candidates=[]
    for kind,ob in boxes:
        if ob.bias!=expected_bias:
            continue
        created_index=int(ob.created_index)
        if created_index<0 or created_index>=len(c15):
            continue
        # The OB must first be confirmed by SMC after the hourly MACD cross.
        if int(c15[created_index].time)<cross_close_ms:
            continue
        lo,hi=s._smc_price_bounds(ob)
        if not (math.isfinite(lo) and math.isfinite(hi) and hi>lo):
            continue
        candidates.append((created_index,0 if kind=="internal" else 1,kind,ob,lo,hi))
    if not candidates:
        return None,"smc_15m_aligned_order_block"
    # Use the first SMC box confirmed in the direction of the hourly crossover.
    created_index,_,kind,ob,lo,hi=min(candidates,key=lambda x:(x[0],x[1]))
    breakout_index=None
    for i in range(created_index,len(c15)):
        close=float(c15[i].close)
        if (direction=="BUY" and close>hi) or (direction=="SELL" and close<lo):
            breakout_index=i
            break
    if breakout_index is None:
        return None,"smc_15m_box_not_broken"
    # Any later candle that trades back into the broken OB invalidates this setup,
    # even if price subsequently closes outside the box again.
    for later in c15[breakout_index+1:]:
        if (direction=="BUY" and float(later.low)<=hi) or (direction=="SELL" and float(later.high)>=lo):
            return None,"smc_15m_breakout_reentered"
    last_close=float(c15[-1].close)
    still_beyond=(last_close>hi) if direction=="BUY" else (last_close<lo)
    if not still_beyond:
        return None,"smc_15m_breakout_reentered"
    return {
        "direction":direction,
        "cross_index":cross_index,
        "cross_time_ms":cross_close_ms,
        "cross_age_1h_bars":age,
        "ob_kind":kind,
        "ob_bias":ob.bias,
        "ob_low":round(lo,12),
        "ob_high":round(hi,12),
        "ob_source_time_ms":int(c15[ob.source_index].time) if 0<=ob.source_index<len(c15) else None,
        "ob_created_time_ms":int(c15[created_index].time),
        "ob_breakout_time_ms":int(c15[breakout_index].time)+15*60*1000,
        "ob_breakout_close":float(c15[breakout_index].close),
    },None



def _continuation_pullback_setup(c1h,c15,c5):
    """Mid-trend continuation: preserve the 1h impulse regime, then buy a defended pullback."""
    if min(len(c1h),len(c15),len(c5)) < 80:
        return None,"continuation_history"
    direction=s.impulse_macd_direction(c1h)
    if direction not in ("BUY","SELL"):
        return None,"continuation_hourly_direction"
    phase=s.analyze_hourly_market_phase(c1h)
    if not _hourly_regime_matches_direction(phase,direction):
        return None,"continuation_hourly_regime_mismatch"
    if phase.get("phase") in ("بازار خنثی","انتهای روند / احتمال فرسودگی","گذار / نامشخص","نامشخص"):
        return None,"continuation_hourly_phase"

    close1=[float(x.close) for x in c1h]
    ema20=s.ema(close1,20); ema50=s.ema(close1,50)
    adx1=s.adx_values(c1h,14)
    adx_now=float(adx1[-1]) if adx1 and adx1[-1] is not None else 0.0
    er1=s._timeframe_efficiency_ratio(c1h,14)
    if ema20[-1] is None or ema50[-1] is None:
        return None,"continuation_hourly_warmup"
    if direction=="BUY":
        trend_ok=close1[-1]>ema50[-1] and ema20[-1]>ema50[-1] and close1[-1]>=ema20[-1]*0.985
    else:
        trend_ok=close1[-1]<ema50[-1] and ema20[-1]<ema50[-1] and close1[-1]<=ema20[-1]*1.015
    if not trend_ok or adx_now<16 or er1 is None or er1<0.16:
        return None,"continuation_hourly_trend_weak"
    if not _hourly_pullback_rest_confirmed(c1h,direction):
        return None,"continuation_no_hourly_rest_restart"

    # Use the exact LuxAlgo SMC Order Block builder already used by the start engine.
    if len(c15)<max(202,s.SMC_OB_ATR_LENGTH+2):
        return None,"continuation_smc_history"
    try:
        boxes=s._smc_build_all_boxes(c15)
    except Exception as exc:
        LOG.warning("Continuation SMC calculation failed: %s",exc)
        return None,"continuation_smc_calculation"
    bias=1 if direction=="BUY" else -1
    aligned=[]
    for kind,ob in boxes:
        if ob.bias!=bias: continue
        lo,hi=s._smc_price_bounds(ob)
        if math.isfinite(lo) and math.isfinite(hi) and hi>lo:
            aligned.append((int(ob.created_index),kind,lo,hi))
    if not aligned:
        return None,"continuation_smc_order_block"
    _,ob_kind,ob_low,ob_high=max(aligned,key=lambda x:x[0])
    atr15=s.atr_values(c15,14)
    atr_now=float(atr15[-1]) if atr15 and atr15[-1] is not None else 0.0
    if atr_now<=0: return None,"continuation_atr_unavailable"
    recent15=c15[-4:]
    touched=any(float(x.low)<=ob_high+0.20*atr_now and float(x.high)>=ob_low-0.20*atr_now for x in recent15)
    if not touched: return None,"continuation_pullback_not_at_smc_zone"

    # 15m momentum must turn back with the hourly trend, not merely remain positive/negative.
    md15,sg15=s.impulse_macd_series(c15)
    if any(v is None for v in (md15[-1],md15[-2],sg15[-1],sg15[-2])):
        return None,"continuation_15m_warmup"
    hnow=float(md15[-1])-float(sg15[-1]); hprev=float(md15[-2])-float(sg15[-2])
    momentum15=(hnow>hprev) if direction=="BUY" else (hnow<hprev)
    rsi15=s.rsi_values([float(x.close) for x in c15],14)
    rsi_recovery=(rsi15[-1] is not None and rsi15[-2] is not None and
        (float(rsi15[-1])>float(rsi15[-2]) if direction=="BUY" else float(rsi15[-1])<float(rsi15[-2])))
    if not momentum15 and not rsi_recovery:
        return None,"continuation_15m_not_recovering"

    # 5m trigger: liquidity sweep of the recent local extreme followed by a reclaim,
    # with a same-direction Impulse MACD turn and non-declining participation.
    prior=c5[-13:-1]
    if len(prior)<8: return None,"continuation_5m_history"
    last=c5[-1]
    swept=(float(last.low)<min(float(x.low) for x in prior) and float(last.close)>min(float(x.low) for x in prior)) if direction=="BUY" else (float(last.high)>max(float(x.high) for x in prior) and float(last.close)<max(float(x.high) for x in prior))
    md5,sg5=s.impulse_macd_series(c5)
    if any(v is None for v in (md5[-1],md5[-2],sg5[-1],sg5[-2])):
        return None,"continuation_5m_warmup"
    h5=float(md5[-1])-float(sg5[-1]); hp5=float(md5[-2])-float(sg5[-2])
    turn5=(h5>hp5) if direction=="BUY" else (h5<hp5)
    avgvol=sum(max(0.0,float(x.volume)) for x in c5[-21:-1])/20.0
    volume_ratio=float(last.volume)/avgvol if avgvol>0 else 0.0
    candle_range=max(0.0,float(last.high)-float(last.low))
    close_pos=(float(last.close)-float(last.low))/candle_range if candle_range>0 else 0.5
    candle_ok=close_pos>=0.60 if direction=="BUY" else close_pos<=0.40
    ema20_5=s.ema([float(x.close) for x in c5],20)
    atr5=s.atr_values(c5,14)
    atr5_now=float(atr5[-1]) if atr5 and atr5[-1] is not None else 0.0
    extension=abs(float(last.close)-float(ema20_5[-1]))/max(atr5_now,1e-12) if ema20_5[-1] is not None else 99.0
    sqz=s.sqzmom_histogram(c5)
    sqz_recovering=False
    if len(sqz)>=2 and sqz[-1] is not None and sqz[-2] is not None:
        sqz_recovering=(float(sqz[-1])>float(sqz[-2])) if direction=="BUY" else (float(sqz[-1])<float(sqz[-2]))
    # Weighted evidence; SQZMOM is a bonus/confirmation, not a hard standalone veto.
    score=(25 if trend_ok else 0)+(10 if adx_now>=20 else 6)+(10 if er1>=0.25 else 5)
    score+=(15 if touched else 0)+(10 if momentum15 else 0)+(5 if rsi_recovery else 0)
    score+=(15 if swept else 0)+(10 if turn5 else 0)+(5 if sqz_recovering else 0)
    score+=(5 if volume_ratio>=1.0 else 2 if volume_ratio>=0.75 else 0)+(5 if candle_ok else 0)
    if not (swept and turn5 and candle_ok):
        return None,"continuation_5m_reversal_not_confirmed"
    if extension>1.8:
        return None,"continuation_entry_overextended"
    return {"direction":direction,"setup_type":"mid_trend_continuation",
        "score":round(min(100.0,score),1),"ob_kind":ob_kind,
        "ob_low":round(ob_low,12),"ob_high":round(ob_high,12),
        "adx_1h":round(adx_now,2),"er_1h":round(float(er1),3),
        "volume_ratio_5m":round(volume_ratio,2),"liquidity_sweep":True,
        "impulse_15m_recovering":momentum15,"rsi_15m_recovering":rsi_recovery,
        "impulse_5m_turn":turn5,"sqzmom_5m_recovering":sqz_recovering,"extension_atr":round(extension,2),
        "hourly_phase":phase},None


def _shared_signal_core(symbol,bundle,engine,direction_override=None,higher_context=None,require_match=False,asof_ms=None):
    if bundle.get("reason")!="ok":return None,"bad_data",None
    c5,c15,c1h=bundle["c5"],bundle["c15"],bundle["c1h"]
    start_gate,start_reason=_hourly_macd_smc_start(c1h,c15)
    setup_type="trend_start"
    continuation=None
    if not start_gate:
        continuation,continuation_reason=_continuation_pullback_setup(c1h,c15,c5)
        if not continuation:return None,continuation_reason or start_reason,None
        direction=continuation["direction"]
        setup_type="mid_trend_continuation"
        start_gate={"direction":direction,"setup_type":setup_type,
            "cross_time_ms":int(c1h[-1].time)+60*60*1000,
            "cross_age_1h_bars":None,"ob_kind":continuation.get("ob_kind"),
            "ob_low":continuation.get("ob_low"),"ob_high":continuation.get("ob_high")}
    else:
        direction=start_gate["direction"]
    if require_match and direction_override in ("BUY","SELL") and direction!=direction_override:
        return None,"hourly_daily_conflict",None
    q=_hourly_start_quality(c1h,direction,bool(start_gate.get("ob_kind"))); phase=q.get("phase") or {}
    if q["score"]<30:return None,"hourly_start_quality",None
    if _hourly_phase_blocks_signal(phase,direction,setup_type,start_gate.get("cross_age_1h_bars")):
        return None,"hourly_directional_phase",None
    ctx=higher_context or {}; dirs=[ctx.get("4h_direction"),ctx.get("1d_direction")]
    if sum(1 for x in dirs if x in ("BUY","SELL") and x!=direction)==2:return None,"higher_timeframes_opposed",None
    if continuation:
        checks={"continuation":continuation}
        score=float(continuation["score"])
        if score<55:return None,"continuation_score_below_55",None
    else:
        ok,checks,why,score=_entry_gate(bundle,direction)
        if not ok:return None,"entry_"+why,None
    a5=s.adx_values(c5); a15=s.adx_values(c15); er5=s._timeframe_efficiency_ratio(c5,14)
    template={"symbol":symbol,"direction":direction,"engine":engine,"signal_type":"mid_trend_continuation_entry" if setup_type=="mid_trend_continuation" else "shared_hourly_trend_start_entry",
        "setup_type":setup_type,
        "score":round(score,1),"entry_score":score,"hourly_start_quality":q["score"],"hourly_quality":q,
        "adx_1h":q.get("adx"),"er_1h":q.get("er"),
        "adx_5m":round(float(a5[-1]),2) if a5 and a5[-1] is not None else None,
        "adx_15m":round(float(a15[-1]),2) if a15 and a15[-1] is not None else None,
        "er_5m":round(float(er5),3) if er5 is not None else None,"entry_checks":checks,
        "hourly_phase":phase,"higher_context":ctx,"smc":q.get("smc"),
        "start_gate":start_gate,"hourly_macd_cross_time_ms":start_gate["cross_time_ms"],
        "continuation_details":continuation,
        "smc_order_block_15m":start_gate,
        "change1h":s.change_1h(c15),"change24h":None,"change7d":None}
    c1=s.fetch_candles(symbol,"1m",ONE_MIN_MS)
    if len(c1)<45 or s.candle_is_stale(c1[-1],ONE_MIN_MS,now_ms=asof_ms) or _direction(c1)!=direction:
        return None,"one_minute_pending",template
    template["entry_checks"]["1m"]={"confirmed":True,"impulse_macd_direction":direction}
    template["signal_price"]=float(c1[-1].close); template["confirmed_at"]=int(c1[-1].time)+ONE_MIN_MS
    return template,None,None


def _engine_one(symbol,bundle):
    return _shared_signal_core(symbol,bundle,"ENGINE_1_GENERAL")


def _hourly_phase_blocks_signal(phase,direction=None,setup_type="trend_start",cross_age=None):
    """Hard gate: directional market must match; accept a fresh start or proven restart after rest."""
    if not _hourly_regime_matches_direction(phase,direction):
        return True
    phase_name=str(phase.get("phase",""))
    if phase_name in ("بازار خنثی","انتهای روند / احتمال فرسودگی","گذار / نامشخص","نامشخص"):
        return True
    if setup_type=="trend_start":
        try:
            age=int(cross_age)
        except (TypeError,ValueError,OverflowError):
            return True
        # The fresh 1h MACD cross plus the first aligned 15m SMC OB breakout
        # is the definition of a new initial impulse (maximum four closed 1h bars).
        return age<0 or age>4
    if setup_type=="mid_trend_continuation":
        # The continuation route separately requires a real hourly rest/retrace,
        # SMC retest, 15m recovery and 5m sweep/reversal confirmation.
        return phase_name not in ("ابتدای روند","میانه روند","روند در حال شکل‌گیری")
    return True


def _check_pending_one_minute(template):
    try:
        hourly=s.fetch_candles(template["symbol"],"1h",60*60*1000)
        fifteen=s.fetch_candles(template["symbol"],"15m",15*60*1000)
        if template.get("setup_type")=="mid_trend_continuation":
            five=s.fetch_candles(template["symbol"],"5m",5*60*1000)
            continuation,continuation_reason=_continuation_pullback_setup(hourly,fifteen,five)
            if not continuation or continuation.get("direction")!=template.get("direction"):
                return {"_discard_pending":True,"_discard_reason":continuation_reason or "continuation_trend_invalid"}
            q=_hourly_start_quality(hourly,template["direction"],True)
        else:
            start_gate,start_reason=_hourly_macd_smc_start(hourly,fifteen)
            if not start_gate or start_gate.get("direction")!=template.get("direction"):
                return {"_discard_pending":True,"_discard_reason":start_reason or "hourly_macd_smc_invalid"}
            if start_gate.get("cross_time_ms")!=template.get("hourly_macd_cross_time_ms"):
                return {"_discard_pending":True,"_discard_reason":"hourly_macd_cross_changed"}
            q=_hourly_start_quality(hourly,template["direction"],bool(start_gate.get("ob_kind")))
        if q.get("score",0)<25 or _hourly_phase_blocks_signal(
                q.get("phase"),template.get("direction"),template.get("setup_type"),
                (template.get("start_gate") or {}).get("cross_age_1h_bars")):
            return {"_discard_pending":True,"_discard_reason":"hourly_trend_invalid"}
        candles=s.fetch_candles(template["symbol"],"1m",ONE_MIN_MS)
        if len(candles)<45 or s.candle_is_stale(candles[-1],ONE_MIN_MS) or _direction(candles)!=template["direction"]:return None
        item=dict(template); item["entry_checks"]=dict(template.get("entry_checks") or {})
        item["entry_checks"]["1m"]={"confirmed":True,"impulse_macd_direction":template["direction"],"confirmed_from_pending":True}
        item["signal_price"]=float(candles[-1].close); item["confirmed_at"]=int(candles[-1].time)+ONE_MIN_MS
        return item
    except Exception as exc:
        LOG.warning("Pending 1m confirmation failed for %s: %s",template.get("symbol"),exc); return None



def _engine_two(symbol,bundle,daily_metrics=None,asof_ms=None):
    """Large-move discovery basket: same two-way signal core as the general baskets."""
    if bundle.get("reason")!="ok":return None,"bad_data",None
    higher_context=dict(daily_metrics or {})
    return _shared_signal_core(symbol,bundle,"ENGINE_2_LARGE_MOVE_DISCOVERY",
        higher_context=higher_context,asof_ms=asof_ms)

def run_scanner3(manual_report=False):
    state=s.load_state()
    st=state[s.STATE_KEY]
    # Old pending queues used the prior standard-MACD/ADX-direction route; do not emit them.
    if st.get("scanner3_signal_architecture_version") != 2:
        st["scanner3_engine1_pending_1m"]={}
        st["scanner3_engine2_pending_1m"]={}
        st.pop("scanner3_engine3_pending_1m",None)
        st["scanner3_signal_architecture_version"]=2
    now=int(time.time()*1000)
    today=datetime.now(s.REPORT_TIMEZONE).date().isoformat()
    if st.get("daily_signal_history_date_tehran")!=today:
        st["daily_signal_history_date_tehran"]=today; st["daily_signal_history"]=[]
    instruments=s.get_instruments(); tickers=s.get_tickers()
    spot_instruments=s.get_spot_instruments(); spot_tickers=s.get_spot_tickers(spot_instruments)
    all_tickers={**tickers,**spot_tickers}
    try: btc=s.pick_btc_symbol(instruments)
    except Exception: btc="PF_XBTUSD"
    hour=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00Z")
    if (st.get("scanner3_basket_hour_utc")!=hour or not st.get("scanner3_baskets_ready")
            or st.get("scanner3_daily_impulse_version") != 3):
        movers,trend,changes,metrics,daily_impulse,discovery_metrics=build_baskets(
            instruments,tickers,btc,spot_instruments=spot_instruments,spot_tickers=spot_tickers,
            excluded_symbols=st.get("permanently_excluded_symbols",[]))
        st.update({"scanner3_basket_hour_utc":hour,"scanner3_daily_mover_basket":movers,
            "scanner3_strength_basket":trend,"scanner3_daily_changes":changes,
            "scanner3_strength_metrics":metrics,"scanner3_daily_impulse_basket":daily_impulse,
            "scanner3_daily_discovery_metrics":discovery_metrics,
            "scanner3_daily_impulse_version":3,
            "scanner3_baskets_ready":bool(movers) and bool(trend)})
    movers=list(st.get("scanner3_daily_mover_basket",[]))
    trend=list(st.get("scanner3_strength_basket",[]))
    daily_impulse=list(st.get("scanner3_daily_impulse_basket",[]))
    changes=st.get("scanner3_daily_changes",{})
    engine1_symbols=sorted(set(movers)|set(trend)|{btc,s.XAUT_SYMBOL})
    engine2_symbols=sorted(set(daily_impulse))
    symbols=sorted(set(engine1_symbols)|set(engine2_symbols))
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
    # Discard obsolete third-engine queue from earlier builds; both routes now share one signal core.
    st.pop("scanner3_engine3_pending_1m",None)
    pending_confirmed=[]
    for engine_index,queue in enumerate((pending,pending2),1):
        for pending_key,template in list(queue.items()):
            candidate=_check_pending_one_minute(template)
            if candidate and candidate.get("_discard_pending"):
                queue.pop(pending_key,None)
                reject_key=f"engine{engine_index}_"+candidate.get("_discard_reason","rejected")
                reasons[reject_key]=reasons.get(reject_key,0)+1
                continue
            if candidate:
                candidate["change24h"]=changes.get(candidate["symbol"])
                candidate["change7d"]=None
                final.append(candidate)
                pending_confirmed.append((queue,pending_key))
    for queue,pending_key in pending_confirmed:
        queue.pop(pending_key,None)
    pending_symbols={str(item.get("symbol")) for item in pending.values()}
    pending2_symbols={str(item.get("symbol")) for item in pending2.values()}
    for sym in symbols:
        bundle=bundles.get(sym,{})
        if sym in engine1_symbols and sym not in pending_symbols:
            candidate,reason,pending_template=_engine_one(sym,bundle)
            if reason=="one_minute_pending" and pending_template:
                pending_key=f'{sym}:{pending_template["direction"]}'
                pending[pending_key]=pending_template
            elif reason:
                reasons["engine1_"+reason]=reasons.get("engine1_"+reason,0)+1
            if candidate:
                candidate["change24h"]=changes.get(sym)
                candidate["change7d"]=None
                final.append(candidate)
        if sym in engine2_symbols and sym not in engine1_symbols and sym not in pending2_symbols:
            discovery_context=st.get("scanner3_daily_discovery_metrics",{}).get(sym,{})
            candidate2,reason2,pending_template2=_engine_two(sym,bundle,discovery_context,asof_ms=now)
            if reason2=="one_minute_pending" and pending_template2:
                pending2[f'{sym}:{pending_template2["direction"]}']=pending_template2
            elif reason2:
                reasons["engine2_"+reason2]=reasons.get("engine2_"+reason2,0)+1
            if candidate2:
                candidate2["change24h"]=changes.get(sym)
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
        "engine2_signals":sum(1 for x in emitted if x["engine"]=="ENGINE_2_LARGE_MOVE_DISCOVERY"),
        "engine1_candidates":sum(1 for x in final if x["engine"]=="ENGINE_1_GENERAL"),
        "engine2_candidates":sum(1 for x in final if x["engine"]=="ENGINE_2_LARGE_MOVE_DISCOVERY"),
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
    mover_set={str(x).upper() for x in movers}
    strength_set={str(x).upper() for x in trend}
    discovery_set={str(x).upper() for x in engine2_symbols}
    for item in ordered:
        sym=str(item.get("symbol","")).upper()
        if item.get("engine")=="ENGINE_2_LARGE_MOVE_DISCOVERY":
            item["signal_basket_type"]="کشف حرکت بزرگ Spot+Futures"
        else:
            memberships=[]
            if sym in mover_set: memberships.append("عمومی ۴۲")
            if sym in strength_set: memberships.append("ADX+ER ۲۰")
            if sym==str(btc).upper() or sym==str(s.XAUT_SYMBOL).upper():
                memberships.append("پایش دائمی")
            item["signal_basket_type"]=" + ".join(memberships) if memberships else "عمومی ۴۲"
        item["signal_engine_type"]="موج جدید پس از استراحت/پولبک" if item.get("setup_type")=="mid_trend_continuation" else "شروع روند جدید"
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
        basket_hourly_phases=basket_hourly_phases,
        discovery_basket=daily_impulse,
        discovery_metrics=st.get("scanner3_daily_discovery_metrics",{}),
        discovery_changes=changes)
    message=message.replace("Scanner 7.97","Scanner 3")
    message=message.replace("WEEKLY +10","DAILY +21").replace("WEEKLY -10","DAILY -21")
    message+="\n\n🧭 مسیر ۱: سبد عمومی ۴۲ + سبد ADX+ER ۲۰ با منطق مشترک | مسیر ۲: کشف Spot+Futures و همان منطق سیگنال"
    if manual_report:
        message+=f"\nسبد عمومی: {len(movers)}/42 | سبد ADX+ER: {len(trend)}/20 | سبد کشف حرکت بزرگ Spot+Futures: {len(engine2_symbols)}/30"
    multi_items=[x for x in ordered if x.get("engine")=="ENGINE_2_LARGE_MOVE_DISCOVERY"]
    if multi_items:
        message+="\n\n📈 زمینه چندبازه‌ای و نقطه ورود مشترک"
        for item in multi_items:
            q=item.get("higher_context") or {}
            message+=(
                f"\n{item['symbol']} {item['direction']} | موتور: {item.get('engine')} "
                f"| کیفیت شروع 1h: {item.get('hourly_start_quality')}/100 "
                f"| ADX/ER 1h: {item.get('adx_1h')} / {item.get('er_1h')} "
                f"| جهت 4h/1d: {q.get('4h_direction','N/A')} / {q.get('1d_direction','N/A')} "
                f"| ADX/ER 4h: {q.get('adx_4h','N/A')} / {q.get('er_4h','N/A')} "
                f"| امتیاز کشف روزانه: {(item.get('higher_context') or {}).get('daily_impulse_score','N/A')} "
                f"| جهت روزانه: {(item.get('higher_context') or {}).get('daily_impulse_direction','N/A')} "
                f"| امتیاز ورود 15m/5m: {item.get('entry_score')} "
                f"| قیمت ورود: {item.get('signal_price')}"
            )
    if manual_report:
        message+="\n\n📊 آمار چرخه و مراحل رد فیلترها\n"
        summary_keys=("symbols_scanned","data_errors","engine1_candidates","engine2_candidates","engine1_signals","engine2_signals")
        message+=f"\nسبد عمومی: {len(movers)}/42 | سبد ADX+ER: {len(trend)}/20 | سبد کشف حرکت بزرگ Spot+Futures: {len(engine2_symbols)}/30"
        message+="\n".join(f"{k}: {counts.get(k,0)}" for k in summary_keys)
        stage_labels={
            "bad_data":"داده نامعتبر/ناقص",
            "hourly_direction":"جهت روند یک‌ساعته هنوز مشخص نیست",
            "hourly_macd_no_cross":"تقاطع تازه MACD یک‌ساعته وجود ندارد",
            "hourly_macd_cross_expired":"اعتبار چهار کندلی تقاطع MACD یک‌ساعته تمام شده",
            "smc_15m_history":"تاریخچه کافی برای محاسبه Order Block در ۱۵ دقیقه نیست",
            "smc_15m_aligned_order_block":"Order Block هم‌جهت پس از تقاطع یک‌ساعته پیدا نشد",
            "smc_15m_box_not_broken":"قیمت هنوز از باکس Order Block پانزده‌دقیقه عبور نکرده",
            "smc_15m_breakout_reentered":"قیمت پس از شکست دوباره وارد باکس Order Block شده",
            "entry_15m_entry_history":"تاریخچه ورود ۱۵ دقیقه",
            "entry_15m_indicator_warmup":"آماده‌نبودن اندیکاتور ۱۵ دقیقه",
            "entry_5m_entry_history":"تاریخچه ورود ۵ دقیقه",
            "entry_5m_indicator_warmup":"آماده‌نبودن اندیکاتور ۵ دقیقه",
            "entry_score_below_55":"امتیاز ورود کمتر از ۵۵",
            "entry_5m_overextended":"ورود بیش‌ازحد کشیده در ۵ دقیقه",
            "daily_data":"داده روزانه ناکافی/قدیمی",
            "daily_trend_direction":"جهت روند چندروزه مشخص نیست",
            "hourly_daily_conflict":"تعارض جهت روند یک‌ساعته و چندروزه",
            "four_hour_data":"داده چهارساعته ناکافی/قدیمی",
            "four_hour_opposed":"ساختار چهارساعته مخالف روند روزانه",
            "daily_hourly_direction":"ناهم‌جهتی روزانه و ساعتی",
            "hourly_strength":"قدرت ADX/ER ساعتی ناکافی",
            "hourly_history":"تاریخچه ساعتی ناکافی",
            "no_rest_compression":"نبود فشردگی/استراحت پیش از موج",
            "one_minute_pending":"در انتظار تأیید مکدی یک‌دقیقه (در چرخه‌های بعدی بازبینی می‌شود)",
            "hourly_range_or_exhaustion":"بازار یک‌ساعته رنج یا در مرحله انتهایی روند است",
            "hourly_start_quality":"شواهد شروع روند یک‌ساعته کافی نیست",
            "hourly_range":"رنج بسیار قوی یک‌ساعته",
            "hourly_exhaustion":"روند یک‌ساعته فرسوده",
            "higher_timeframes_opposed":"تعارض هم‌زمان زمینه ۴ساعته و روزانه",
            "hourly_trend_invalid":"اعتبار بازار جهت‌دار/شروع موج در صف تأیید یک‌دقیقه از بین رفت",
            "hourly_directional_phase":"بازار یک‌ساعته صعودی/نزولی هم‌جهت نیست یا شروع موج تازه تأیید نشد",
            "continuation_hourly_regime_mismatch":"جهت بازار یک‌ساعته با جهت موج جدید هم‌خوان نیست",
            "continuation_hourly_phase":"بازار یک‌ساعته خنثی، نامشخص یا فرسوده است",
            "continuation_no_hourly_rest_restart":"استراحت/پولبک ساعتی و شروع دوباره حرکت تأیید نشد",
        }
        rejected=[]
        for key,value in sorted(counts.items()):
            if key.startswith("engine1_") or key.startswith("engine2_") or key.startswith("engine3_"):
                engine,stage=key.split("_",1)
                engine_label={"engine1":"مسیر عمومی","engine2":"مسیر کشف حرکت بزرگ"}.get(engine,engine)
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
            buttons=list(dict.fromkeys(movers+trend+engine2_symbols))
            delivered=s.send_telegram_report_with_images(message,images,buttons)
    except Exception as exc:
        LOG.exception("Scanner3 report failed: %s",exc); delivered=False
    if delivered:
        st["report_date_tehran"]=report_date; st["report_counter_tehran"]=report_number
        st["initial_status_report_sent"]=True; st["initial_status_report_visible_sent"]=True
        st["daily_signal_count_tehran_date"]=today; st["daily_signal_count"]=len(history)
    s.save_state(state)
    return 0
