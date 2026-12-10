#!/usr/bin/env python3
"""Scanner 3: one shared signal core, two routes for selecting symbols."""
from __future__ import annotations
import logging, math, time
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
import scanner as s

LOG=logging.getLogger("scanner3.engine")
DAILY_MS=24*60*60*1000
ONE_MIN_MS=60*1000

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


def _higher_timeframe_context(c4h, c1d):
    """Causal 4h/daily directional context; 4h momentum may still be early/opposed."""
    def direction(candles, require_slope=False):
        if len(candles) < 25:
            return None
        closes = [float(x.close) for x in candles]
        ema20 = s.ema(closes, 20)
        if ema20[-1] is None:
            return None
        if require_slope and (len(ema20) < 4 or ema20[-4] is None):
            return None
        slope_up = not require_slope or float(ema20[-1]) >= float(ema20[-4])
        slope_down = not require_slope or float(ema20[-1]) <= float(ema20[-4])
        if closes[-1] > float(ema20[-1]) and slope_up:
            return "BUY"
        if closes[-1] < float(ema20[-1]) and slope_down:
            return "SELL"
        return None

    adx4 = s.adx_values(c4h, 14) if len(c4h) >= 28 else []
    adx1d = s.adx_values(c1d, 14) if len(c1d) >= 28 else []
    adx4_now = float(adx4[-1]) if adx4 and adx4[-1] is not None else None
    adx1d_now = float(adx1d[-1]) if adx1d and adx1d[-1] is not None else None
    er4 = s._timeframe_efficiency_ratio(c4h, 14) if len(c4h) >= 15 else None
    er1d = s._daily_efficiency_ratio(c1d, 14) if len(c1d) >= 15 else None
    return {
        "4h_direction": direction(c4h, require_slope=True),
        "1d_direction": direction(c1d, require_slope=False),
        "4h_adx": round(adx4_now, 2) if adx4_now is not None else None,
        "1d_adx": round(adx1d_now, 2) if adx1d_now is not None else None,
        "4h_er": round(float(er4), 3) if er4 is not None else None,
        "1d_er": round(float(er1d), 3) if er1d is not None else None,
        "4h_bars": len(c4h), "1d_bars": len(c1d),
    }


def _higher_context_allows(direction, context):
    """Require one aligned 4h/daily direction; do not require both to agree."""
    if not isinstance(context, dict) or direction not in ("BUY", "SELL"):
        return False
    return direction in (context.get("4h_direction"), context.get("1d_direction"))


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
    if not isinstance(phase,dict) or phase.get("regime")=="رنج":
        return None,"continuation_hourly_range"
    if phase.get("phase")=="انتهای روند / احتمال فرسودگی":
        return None,"continuation_hourly_exhaustion"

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
    if not trend_ok:
        return None,"continuation_hourly_trend_weak"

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
    if q["score"]<20:return None,"hourly_start_quality",None
    if phase.get("regime")=="رنج" and float(phase.get("range_score") or 0)>=85:return None,"hourly_range",None
    if phase.get("phase")=="انتهای روند / احتمال فرسودگی" and q["score"]<55:return None,"hourly_exhaustion",None
    ctx=higher_context or bundle.get("higher_context") or {}
    if not _higher_context_allows(direction, ctx):
        return None,"higher_context_not_aligned",None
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
    # 1m is a diagnostic confidence input, never a blocking or delaying gate.
    c1=s.fetch_candles(symbol,"1m",ONE_MIN_MS)
    one_minute_direction=None
    one_minute_fresh=False
    if len(c1)>=45:
        one_minute_fresh=not s.candle_is_stale(c1[-1],ONE_MIN_MS,now_ms=asof_ms)
        if one_minute_fresh:
            one_minute_direction=_direction(c1)
    one_minute_status=("aligned" if one_minute_direction==direction else
        "opposed" if one_minute_direction in ("BUY","SELL") else "unavailable")
    template["entry_checks"]["1m"]={
        "confirmed":one_minute_status=="aligned","required":False,
        "status":one_minute_status,"impulse_macd_direction":one_minute_direction,
        "fresh":one_minute_fresh,
    }
    template["one_minute_status"]=one_minute_status
    template["signal_price"]=float(c5[-1].close)
    template["confirmed_at"]=int(c5[-1].time)+5*60*1000
    template["entry_timing"]="next_5m_open"
    return template,None,None


def _engine_one(symbol,bundle,asof_ms=None):
    context = bundle.get("higher_context") or _higher_timeframe_context(
        bundle.get("c4h", []), bundle.get("c1d", []))
    return _shared_signal_core(symbol,bundle,"ENGINE_ALL_MARKETS",
        higher_context=context,asof_ms=asof_ms)


def _hourly_phase_blocks_signal(phase):
    # A pending setup is dropped if the market later settles into a range;
    # the initial trend-start gate remains deliberately more permissive.
    return (not isinstance(phase,dict) or phase.get("regime")=="رنج"
        or phase.get("phase")=="انتهای روند / احتمال فرسودگی")


def _check_pending_one_minute(template):
    try:
        hourly=s.fetch_candles(template["symbol"],"1h",60*60*1000)
        fifteen=s.fetch_candles(template["symbol"],"15m",15*60*1000)
        four_hour=s.fetch_candles(template["symbol"],"4h",4*60*60*1000)
        daily=s.fetch_candles(template["symbol"],"1d",DAILY_MS)
        higher_context=_higher_timeframe_context(four_hour,daily)
        if not _higher_context_allows(template.get("direction"),higher_context):
            return {"_discard_pending":True,"_discard_reason":"higher_context_not_aligned"}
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





def _rank_market_daily_metrics(metrics):
    """Rank unique underlying assets separately inside Spot and Futures."""
    for market in ("SPOT","FUTURES"):
        groups={}
        for symbol,data in metrics.items():
            if data.get("market_type")!=market or data.get("daily_score") is None:
                continue
            asset=str(data.get("asset_key") or symbol).upper()
            current=groups.get(asset)
            if current is None or float(data["daily_score"])>float(current["daily_score"]):
                groups[asset]=data
        ranked=sorted(groups.items(),key=lambda item:(-float(item[1]["daily_score"]),item[0]))
        total=len(ranked)
        positions={asset:position for position,(asset,_) in enumerate(ranked,1)}
        for symbol,data in metrics.items():
            if data.get("market_type")==market:
                asset=str(data.get("asset_key") or symbol).upper()
                data["daily_rank"]=positions.get(asset)
                data["daily_rank_total"]=total
    return metrics

def _build_market_daily_ranks(symbols, tickers):
    """Calculate daily ADX+ER for every symbol and rank separately by market."""
    metrics={}
    def one(symbol):
        try:
            candles=s.fetch_candles(symbol,"1d",DAILY_MS)
            if len(candles)<35 or s.candle_is_stale(candles[-1],DAILY_MS):
                return symbol,None
            values=s.adx_values(candles,s.DAILY_STRENGTH_LENGTH)
            adx=values[-1] if values else None
            er=s._daily_efficiency_ratio(candles,s.DAILY_STRENGTH_LENGTH)
            if adx is None or er is None:
                return symbol,None
            daily_ema20=s.ema([float(x.close) for x in candles],20)
            daily_direction=("BUY" if daily_ema20 and daily_ema20[-1] is not None and float(candles[-1].close)>float(daily_ema20[-1])
                else "SELL" if daily_ema20 and daily_ema20[-1] is not None and float(candles[-1].close)<float(daily_ema20[-1]) else None)
            market="SPOT" if str(symbol).upper().startswith("SPOT:") else "FUTURES"
            ticker=tickers.get(symbol) or {}
            pair=str(ticker.get("pair") or (symbol.split(":",1)[1] if market=="SPOT" and ":" in symbol else symbol)).upper()
            asset_key=pair.split(":",1)[0].split("/",1)[0]
            change=s.ticker_change_24h(ticker) if market=="FUTURES" else None
            if market=="SPOT" and candles[-2].close>0:
                change=(float(candles[-1].close)/float(candles[-2].close)-1.0)*100.0
            return symbol,{"market_type":market,"asset_key":asset_key,"adx_1d":round(float(adx),2),
                "er_1d":round(float(er),3),"daily_direction":daily_direction,"daily_bars":len(candles),
                "daily_score":round(float(s._daily_strength_score(float(adx),float(er))),2),
                "change24h":round(float(change),2) if change is not None else None}
        except Exception as exc:
            LOG.debug("Daily ADX+ER rank unavailable for %s: %s",symbol,exc)
            return symbol,None
    with ThreadPoolExecutor(max_workers=s.WORKERS) as pool:
        jobs=[pool.submit(one,symbol) for symbol in symbols]
        for future in as_completed(jobs):
            try:
                symbol,value=future.result()
                if value: metrics[symbol]=value
            except Exception:
                LOG.exception("Daily rank worker failed")
    return _rank_market_daily_metrics(metrics)

def run_scanner3(manual_report=False):
    state=s.load_state()
    st=state[s.STATE_KEY]
    for legacy_key in ("scanner3_daily_mover_basket","scanner3_strength_basket",
        "scanner3_daily_changes","scanner3_strength_metrics","scanner3_daily_impulse_basket",
        "scanner3_daily_discovery_metrics","scanner3_basket_hour_utc","scanner3_baskets_ready",
        "daily_basket","daily_trend_basket","daily_mover_basket","daily_mover_changes",
        "daily_strength_metrics","permanently_excluded_symbols","basket_hour_utc"):
        st.pop(legacy_key,None)
    if st.get("scanner3_signal_architecture_version")!=4:
        st["scanner3_engine1_pending_1m"]={}
        st["scanner3_engine2_pending_1m"]={}
        st.pop("scanner3_engine3_pending_1m",None)
        st["scanner3_all_market_pending_1m"]={}
        st["scanner3_signal_architecture_version"]=4
    now=int(time.time()*1000)
    today=datetime.now(s.REPORT_TIMEZONE).date().isoformat()
    if st.get("daily_signal_history_date_tehran")!=today:
        st["daily_signal_history_date_tehran"]=today
        st["daily_signal_history"]=[]
    futures_instruments=s.get_instruments()
    spot_instruments=s.get_spot_instruments()
    tickers=s.get_tickers()
    spot_tickers=s.get_spot_tickers(spot_instruments)
    all_tickers={**tickers,**spot_tickers}
    try: btc=s.pick_btc_symbol(futures_instruments)
    except Exception: btc="PF_XBTUSD"
    futures_symbols=sorted({str(x.get("symbol","")).upper() for x in futures_instruments if x.get("symbol")})
    spot_symbols=sorted({str(x.get("symbol","")).upper() for x in spot_instruments if x.get("symbol")})
    symbols=sorted(set(futures_symbols)|set(spot_symbols))
    if not symbols: raise RuntimeError("Kraken returned no tradable Spot or Futures symbols")
    hour=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00Z")
    daily_rank_metrics=st.get("scanner3_market_daily_rank_metrics",{})
    if (st.get("scanner3_market_daily_rank_hour_utc")!=hour
        or not isinstance(daily_rank_metrics,dict) or not daily_rank_metrics
        or any(isinstance(v,dict) and "daily_direction" not in v for v in daily_rank_metrics.values())):
        daily_rank_metrics=_build_market_daily_ranks(symbols,all_tickers)
        st["scanner3_market_daily_rank_metrics"]=daily_rank_metrics
        st["scanner3_market_daily_rank_hour_utc"]=hour
    bundles={}
    with ThreadPoolExecutor(max_workers=s.WORKERS) as pool:
        jobs={pool.submit(s.fetch_symbol_bundle,symbol,daily_rank_metrics.get(symbol)):symbol for symbol in symbols}
        for future in as_completed(jobs):
            symbol=jobs[future]
            try: _,data=future.result()
            except Exception as exc: data={"reason":"fetch_or_analysis_error","error":str(exc)}
            bundles[symbol]=data
    phases={}
    for symbol in symbols:
        bundle=bundles.get(symbol,{})
        candles=bundle.get("c1h",[]) if bundle.get("reason")=="ok" else []
        try:
            phases[symbol]=s.analyze_hourly_market_phase(candles) if candles else {
                "regime":"داده ناکافی","phase":"نامشخص","trend_score":None,"range_score":None,"macd_event":"N/A"}
        except Exception as exc:
            LOG.warning("Hourly phase unavailable for %s: %s",symbol,exc)
            phases[symbol]={"regime":"داده ناکافی","phase":"نامشخص","trend_score":None,"range_score":None,"macd_event":"N/A"}
    final=[]
    reasons={}
    pending=st.setdefault("scanner3_all_market_pending_1m",{})
    confirmed=[]
    for key,template in list(pending.items()):
        candidate=_check_pending_one_minute(template)
        if candidate and candidate.get("_discard_pending"):
            pending.pop(key,None)
            reason=candidate.get("_discard_reason","rejected")
            reasons["all_market_"+reason]=reasons.get("all_market_"+reason,0)+1
        elif candidate:
            final.append(candidate); confirmed.append(key)
    for key in confirmed: pending.pop(key,None)
    pending_symbols={str(x.get("symbol")) for x in pending.values()}
    for symbol in symbols:
        if symbol in pending_symbols: continue
        candidate,reason,template=_engine_one(symbol,bundles.get(symbol,{}))
        if reason=="one_minute_pending" and template:
            pending[f'{symbol}:{template["direction"]}']=template
        elif reason:
            key="all_market_"+reason
            reasons[key]=reasons.get(key,0)+1
        if candidate: final.append(candidate)
    unique={}
    for item in final:
        unique[(item["symbol"],item["direction"],item["confirmed_at"])]=item
    final=list(unique.values())
    emitted=[]
    for item in final:
        symbol=str(item.get("symbol","")).upper()
        item["engine"]="ENGINE_ALL_MARKETS"
        key=f'ENGINE_ALL_MARKETS:{symbol}:{item["direction"]}'
        last=int(st.setdefault("engine_last_signal_ms",{}).get(key,0) or 0)
        if now-last<s.SIGNAL_COOLDOWN_MS: continue
        st["engine_last_signal_ms"][key]=now
        daily=daily_rank_metrics.get(symbol,{})
        market="SPOT" if symbol.startswith("SPOT:") else "FUTURES"
        item["market_type"]=market
        item["daily_rank"]=daily.get("daily_rank")
        item["daily_rank_total"]=daily.get("daily_rank_total")
        item["adx_1d"]=daily.get("adx_1d")
        item["er_1d"]=daily.get("er_1d")
        item["daily_score"]=daily.get("daily_score")
        item["change24h"]=daily.get("change24h")
        item["change7d"]=None
        item["signal_engine_type"]="ورود در میانه روند پس از استراحت" if item.get("setup_type")=="mid_trend_continuation" else "شروع روند جدید"
        item["report_hourly_phase"]=phases.get(symbol,{})
        emitted.append(item)
    history=st.setdefault("daily_signal_history",[])
    for item in emitted:
        history.append({"symbol":item["symbol"],"direction":item["direction"],"engine":item["engine"],
            "signal_type":item["signal_type"],"signal_time_ms":item["confirmed_at"],
            "signal_price":item["signal_price"],"score":item["score"]})
    history=history[-500:]
    st["daily_signal_history"]=history
    counts={"symbols_scanned":len(symbols),"futures_symbols_scanned":len(futures_symbols),
        "spot_symbols_scanned":len(spot_symbols),"daily_rank_coverage":len(daily_rank_metrics),
        "data_errors":sum(1 for value in bundles.values() if value.get("reason")!="ok"),
        "all_market_pending_1m":len(pending),"all_market_candidates":len(final),
        "all_market_signals":len(emitted),**reasons}
    st["last_cycle_filter_rejections"]=counts
    st["last_cycle_filter_rejections_at_ms"]=now
    s.save_state(state)
    initial=st.get("initial_status_report_visible_sent") is True
    if not emitted and initial and not manual_report: return 0
    btcdata=bundles.get(btc,{})
    if btcdata.get("reason")!="ok":
        btcdata={"reason":"unavailable","macd_30m_direction":"N/A","macd_5m_direction":"N/A","rsi_1h":None}
    btcdata["macd_30m_direction"]=s.impulse_macd_direction(btcdata.get("c30",[])) or "N/A" if btcdata.get("reason")=="ok" else "N/A"
    ordered=sorted(emitted,key=lambda x:(x["market_type"],x["symbol"],x["direction"]))
    for item in ordered:
        try:
            item["report_technical_ratings"],item["report_impulse_macd"]=s.fetch_signal_reporting_indicators(
                item["symbol"],bundles.get(item["symbol"],{}))
        except Exception as exc:
            LOG.warning("Report indicators unavailable for %s: %s",item["symbol"],exc)
            item["report_technical_ratings"]={tf:"N/A" for tf in ("5m","15m","30m","1h","4h","1d")}
            item["report_impulse_macd"]={tf:"N/A" for tf in ("5m","15m","30m","1h","4h","1d")}
    ratings=s.fetch_technical_ratings([btc],bundles=bundles)
    btc_ratings=s.fetch_btc_reporting_technical_ratings(btc,btcdata,ratings.get(btc,{}))
    report_date,report_number=s._next_report_number(st)
    message=s.build_report(report_number,btc,btcdata,ordered,btcdata.get("rsi_1h"),btc_ratings,
        include_signal_technical_details=True,xaut_symbol=s.XAUT_SYMBOL,xaut_data=bundles.get(s.XAUT_SYMBOL,{}),
        market_phases=phases)
    message=message.replace("Scanner 7.97","Scanner 3")
    message+=(f"\n\n🌐 پوشش همین چرخه: Futures {len(futures_symbols)} نماد | Spot {len(spot_symbols)} نماد | مجموع {len(symbols)}")
    if manual_report:
        message+="\n\n📊 آمار چرخه و فیلترها"
        message+="\n"+"\n".join(f"{key}: {value}" for key,value in sorted(counts.items()))
        message+="\n\nمراحل رد فیلترها:\n"+(
            "\n".join(f"{key.removeprefix('all_market_')}: {value}" for key,value in sorted(reasons.items()))
            or "در این چرخه موردی رد نشده است.")
        prices={}
        hist_symbols=sorted({x["symbol"] for x in history})
        with ThreadPoolExecutor(max_workers=s.WORKERS) as pool:
            jobs={pool.submit(s._fetch_latest_closed_1m_price,symbol):symbol for symbol in hist_symbols}
            for future in as_completed(jobs):
                try: key,value=future.result(); prices[key]=value
                except Exception: prices[jobs[future]]=None
        message+="\n\n"+s._daily_signal_history_text(history,prices)
    images=[]
    try:
        import tempfile
        with tempfile.TemporaryDirectory(prefix="scanner3_charts_") as directory:
            try:
                first,second=s.create_btc_chart_images(btc,directory)
                images.extend([(first,"BTC | 30m"),(second,"BTC | 1h")])
            except Exception as exc: LOG.warning("BTC chart failed: %s",exc)
            try: images.append((s.create_symbol_1h_chart(s.XAUT_SYMBOL,directory,"xaut_1h.png"),"XAUT | 1h"))
            except Exception as exc: LOG.warning("XAUT chart failed: %s",exc)
            for item in ordered:
                if item["symbol"] in {btc,s.XAUT_SYMBOL}: continue
                try: images.append((s.create_symbol_1h_chart(item["symbol"],directory,item["symbol"]+"_1h.png"),item["symbol"]+" | 1h"))
                except Exception as exc: LOG.warning("Chart failed for %s: %s",item["symbol"],exc)
            delivered=s.send_telegram_report_with_images(message,images)
    except Exception as exc:
        LOG.exception("Scanner3 report failed: %s",exc); delivered=False
    if delivered:
        st["report_date_tehran"]=report_date; st["report_counter_tehran"]=report_number
        st["initial_status_report_sent"]=True; st["initial_status_report_visible_sent"]=True
        st["daily_signal_count_tehran_date"]=today; st["daily_signal_count"]=len(history)
    s.save_state(state)
    return 0

