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

def build_baskets(instruments,tickers,btc):
    candidates=_preferred_instruments(instruments,tickers,btc)
    daily_change={}
    strength={}
    def one(sym):
        candles=s.fetch_candles(sym,"1d",DAILY_MS)
        if len(candles)<35 or s.candle_is_stale(candles[-1],DAILY_MS):
            return sym,None,None
        ch=s.ticker_change_24h(tickers.get(sym))
        adxs=s.adx_values(candles,s.DAILY_STRENGTH_LENGTH)
        adx=adxs[-1] if adxs else None
        er=s._daily_efficiency_ratio(candles,s.DAILY_STRENGTH_LENGTH)
        if ch is None or adx is None or er is None: return sym,ch,None
        return sym,float(ch),{"adx_1d":float(adx),"er_1d":float(er),
             "daily_score":s._daily_strength_score(float(adx),float(er))}
    with ThreadPoolExecutor(max_workers=s.WORKERS) as pool:
        futures=[pool.submit(one,x) for x in candidates]
        for f in as_completed(futures):
            try:
                sym,ch,met=f.result()
                if ch is not None: daily_change[sym]=ch
                if met: strength[sym]=met
            except Exception as exc: LOG.warning("Daily basket candidate failed: %s",exc)
    gainers=sorted(((k,v) for k,v in daily_change.items() if v>0),key=lambda x:(-x[1],x[0]))[:TOP_GAINERS]
    losers=sorted(((k,v) for k,v in daily_change.items() if v<0),key=lambda x:(x[1],x[0]))[:TOP_LOSERS]
    strength_rank=sorted(((k,v["daily_score"]) for k,v in strength.items()),key=lambda x:(-x[1],x[0]))[:TOP_STRENGTH]
    mover=[x[0] for x in gainers+losers]
    trend=[x[0] for x in strength_rank]
    LOG.info("Scanner3 baskets built: daily movers %d/20, ADX+ER %d/20",len(mover),len(trend))
    return mover,trend,daily_change,strength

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


def _entry_confirmation(candles, direction):
    """Closed-bar classic MACD + native Overall Technical Rating + RSI alignment."""
    if len(candles)<260:
        return None, "technical_rating_history"
    if s.candle_is_stale(candles[-1], 5*60*1000 if candles[-1].time > 0 else 0):
        # The caller validates timeframe-specific freshness; this is only defensive.
        pass
    closes=[float(c.close) for c in candles]
    rating=s.calculate_technical_rating(candles)
    rsi=s.rsi_values(closes,14)
    fast=s.ema(closes,12)
    slow=s.ema(closes,26)
    macd=[(float(a)-float(b)) if a is not None and b is not None else None
          for a,b in zip(fast,slow)]
    signal=s.ema([float(x) if x is not None else 0.0 for x in macd],9)
    valid=[i for i in range(len(candles)) if macd[i] is not None and signal[i] is not None and rsi[i] is not None]
    if len(valid)<2:
        return None,"indicator_warmup"
    i,j=valid[-1],valid[-2]
    hist_now=float(macd[i])-float(signal[i])
    hist_prev=float(macd[j])-float(signal[j])
    rsi_now=float(rsi[i]); rsi_prev=float(rsi[j])
    if direction=="BUY":
        macd_ok=macd[i]>signal[i] and hist_now>hist_prev
        rsi_ok=50.0<rsi_now<72.0 and rsi_now>=rsi_prev
    else:
        macd_ok=macd[i]<signal[i] and hist_now<hist_prev
        rsi_ok=28.0<rsi_now<50.0 and rsi_now<=rsi_prev
    rating_ok=rating==direction
    if not rating_ok: return {"rating":rating,"macd_ok":macd_ok,"rsi":round(rsi_now,2),"rsi_ok":rsi_ok},"technical_rating"
    if not macd_ok: return {"rating":rating,"macd_ok":False,"rsi":round(rsi_now,2),"rsi_ok":rsi_ok},"macd"
    if not rsi_ok: return {"rating":rating,"macd_ok":True,"rsi":round(rsi_now,2),"rsi_ok":False},"rsi"
    return {"rating":rating,"macd_ok":True,"rsi":round(rsi_now,2),"rsi_ok":True,
            "macd_histogram":round(hist_now,8)},None


def _entry_gate(bundle, direction):
    checks={}
    for tf,key in (("15m","c15"),("5m","c5")):
        result,reason=_entry_confirmation(bundle.get(key,[]),direction)
        checks[tf]=result or {"reason":reason}
        if reason:
            return False,checks,f"{tf}_{reason}"
    return True,checks,None

def _engine_one(symbol,bundle):
    """General engine: both directions, early breakout/continuation/reversal candidates."""
    if bundle.get("reason")!="ok": return None,"bad_data"
    c5,c15=bundle["c5"],bundle["c15"]
    d5,d15=_direction(c5),_direction(c15)
    if d5 not in ("BUY","SELL") or d5!=d15: return None,"multi_tf_direction"
    entry_ok,entry_checks,entry_reason=_entry_gate(bundle,d5)
    if not entry_ok: return None,"entry_"+entry_reason
    a5=s.adx_values(c5); a15=s.adx_values(c15)
    adx5=a5[-1] if a5 else None; adx15=a15[-1] if a15 else None
    if adx5 is None or adx15 is None or adx5<18 or adx15<16: return None,"adx"
    er=s._timeframe_efficiency_ratio(c5,14)
    structure=_market_structure(c5,d5)
    volume=_volume_expansion(c5)
    # Direction agreement plus a breakout, volume expansion, or improving efficiency
    # avoids requiring all conditions and allows valid early continuation setups.
    if not (structure or volume or (er is not None and er>=0.35)): return None,"setup_quality"
    score=min(100.0,35+min(float(adx5),40)*0.7+min(float(adx15),40)*0.35+
              (15 if structure else 0)+(10 if volume else 0)+(10 if er is not None and er>=0.35 else 0))
    return {"symbol":symbol,"direction":d5,"engine":"ENGINE_1_GENERAL",
        "signal_type":"general_breakout_or_continuation","score":round(score,1),
        "adx_5m":round(float(adx5),2),"adx_15m":round(float(adx15),2),
        "er_5m":round(float(er),3) if er is not None else None,
        "entry_checks":entry_checks,
        "change1h":s.change_1h(c15),"change24h":None,
        "signal_price":float(c5[-1].close),"confirmed_at":int(c5[-1].time)+s.SQZ_INTERVAL_MS},None

def _engine_two(symbol,bundle,daily_metrics):
    """Trend hunter: daily dominant direction -> fresh 1h wave -> 5m/1m entry."""
    if bundle.get("reason")!="ok": return None,"bad_data"
    daily=s.fetch_candles(symbol,"1d",DAILY_MS)
    if len(daily)<45 or s.candle_is_stale(daily[-1],DAILY_MS): return None,"daily_data"
    daily_dir=_direction(daily)
    h1=bundle["c1h"]; h1_dir=_direction(h1)
    if daily_dir not in ("BUY","SELL") or h1_dir!=daily_dir: return None,"daily_hourly_direction"
    a1=s.adx_values(h1); adx1=a1[-1] if a1 else None
    er1=s._timeframe_efficiency_ratio(h1,14)
    if adx1 is None or adx1<20 or er1 is None or er1<0.30: return None,"hourly_strength"
    # Avoid late entries: require recent compression/rest before a fresh 1h expansion.
    atr=s.atr_values(h1,14)
    if len(h1)<30 or not atr or atr[-1] is None: return None,"hourly_history"
    recent_ranges=[x.high-x.low for x in h1[-8:-1]]
    prior_ranges=[x.high-x.low for x in h1[-25:-8]]
    if not prior_ranges or sum(recent_ranges)/len(recent_ranges)>sum(prior_ranges)/len(prior_ranges)*1.25:
        return None,"no_rest_compression"
    c5=bundle["c5"]
    if _direction(c5)!=daily_dir: return None,"five_minute_entry"
    entry_ok,entry_checks,entry_reason=_entry_gate(bundle,daily_dir)
    if not entry_ok: return None,"entry_"+entry_reason
    c1=s.fetch_candles(symbol,"1m",ONE_MIN_MS)
    if len(c1)<45 or s.candle_is_stale(c1[-1],ONE_MIN_MS) or _direction(c1)!=daily_dir:
        return None,"one_minute_timing"
    score=min(100.0,45+min(float(adx1),45)*0.6+float(er1)*20+
              (10 if _market_structure(h1,daily_dir) else 0))
    return {"symbol":symbol,"direction":daily_dir,"engine":"ENGINE_2_TREND_HUNTER",
        "signal_type":"daily_aligned_multi_day_trend_start","score":round(score,1),
        "daily_direction":daily_dir,"adx_1h":round(float(adx1),2),
        "er_1h":round(float(er1),3),"entry_checks":entry_checks,"signal_price":float(c1[-1].close),
        "change1h":s.change_1h(bundle["c15"]),"confirmed_at":int(c1[-1].time)+ONE_MIN_MS},None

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
    if st.get("scanner3_basket_hour_utc")!=hour or not st.get("scanner3_baskets_ready"):
        movers,trend,changes,metrics=build_baskets(instruments,tickers,btc)
        st.update({"scanner3_basket_hour_utc":hour,"scanner3_daily_mover_basket":movers,
            "scanner3_strength_basket":trend,"scanner3_daily_changes":changes,
            "scanner3_strength_metrics":metrics,"scanner3_baskets_ready":len(movers)==20 and len(trend)==20})
    movers=list(st.get("scanner3_daily_mover_basket",[]))
    trend=list(st.get("scanner3_strength_basket",[]))
    symbols=sorted(set(movers)|set(trend)|{btc,s.XAUT_SYMBOL})
    bundles={}
    with ThreadPoolExecutor(max_workers=s.WORKERS) as pool:
        futures={pool.submit(s.fetch_symbol_bundle,x):x for x in symbols}
        for f in as_completed(futures):
            sym=futures[f]
            try: _,data=f.result()
            except Exception as exc: data={"reason":"fetch_or_analysis_error","error":str(exc)}
            bundles[sym]=data
    final=[]; reasons={}
    for sym in symbols:
        bundle=bundles.get(sym,{})
        candidate,reason=_engine_one(sym,bundle)
        if reason: reasons["engine1_"+reason]=reasons.get("engine1_"+reason,0)+1
        if candidate:
            candidate["change24h"]=s.ticker_change_24h(tickers.get(sym))
            candidate["change7d"]=None
            final.append(candidate)
        if sym in trend:
            candidate2,reason2=_engine_two(sym,bundle,st.get("scanner3_strength_metrics",{}).get(sym,{}))
            if reason2: reasons["engine2_"+reason2]=reasons.get("engine2_"+reason2,0)+1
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
        daily_mover_changes={},hourly_basket_metrics={},xaut_symbol=s.XAUT_SYMBOL,
        xaut_data=bundles.get(s.XAUT_SYMBOL,{}),include_signal_technical_details=True)
    message=message.replace("Scanner 7.97","Scanner 3")
    message=message.replace("WEEKLY +10","DAILY +10").replace("WEEKLY -10","DAILY -10")
    message+="\n\n🧭 موتور ۱: شکار عمومی دوطرفه | موتور ۲: شکار شروع روند چندروزه هم‌جهت با روزانه"
    message+=f"\nسبد حرکت روزانه: {len(movers)}/20 | سبد ADX+ER روزانه: {len(trend)}/20"
    message+="\n\n📊 آمار موتورهای همین چرخه\n"+ "\n".join(f"{k}: {v}" for k,v in counts.items())
    if manual_report:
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
