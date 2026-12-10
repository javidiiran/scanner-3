#!/usr/bin/env python3
"""Causal 1h/4h Impulse-MACD cross and SQZMOM entry-family replay.

Runs only on the frozen Kraken research artifact. All indicator inputs are closed
candles; event labels use future candles only as outcomes, never as features.
"""
from __future__ import annotations
import argparse, bisect, csv, gzip, json, math, sys
from collections import defaultdict
from pathlib import Path
import statistics

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import scanner as s
import backtest_scanner3 as bt

TF_MS = {"1m":60000,"5m":300000,"15m":900000,"1h":3600000,"4h":14400000,"1d":86400000}
HORIZONS = {"1h":48,"4h":42}
BARRIERS = {"1h":3.0,"4h":4.0}
STOP_R, TARGET_R, MAX_HOLD_BARS = 1.0, 1.5, 288

def load_coverage(data_dir):
    with (data_dir/"coverage.csv").open(newline="",encoding="utf-8") as f:
        return {(r["symbol"],r["venue"],r["timeframe"]):r for r in csv.DictReader(f)}

def load_candles(data_dir, coverage_row):
    if not coverage_row:
        return []
    path=data_dir/coverage_row["file"]
    if not path.exists():
        return []
    out=[]
    with gzip.open(path,"rt",newline="",encoding="utf-8") as f:
        for r in csv.DictReader(f):
            try:
                timestamp=r.get("timestamp_ms") or r.get("time")
                out.append(s.Candle(
                    time=int(float(timestamp)),
                    open=float(r["open"]),high=float(r["high"]),
                    low=float(r["low"]),close=float(r["close"]),
                    volume=float(r.get("volume") or 0.0)))
            except (TypeError,ValueError,KeyError,OverflowError):
                continue
    out.sort(key=lambda x:x.time)
    by_time={x.time:x for x in out}
    return [by_time[k] for k in sorted(by_time)]

def first_barrier_label(candles, index, timeframe, atr_values):
    horizon=HORIZONS[timeframe]; barrier=BARRIERS[timeframe]
    if index+horizon>=len(candles):
        return 0, None, False
    if index>=len(atr_values):
        return 0, None, False
    atr=atr_values[index]
    if atr is None or not math.isfinite(float(atr)) or atr<=0:
        return 0, None, True
    close=float(candles[index].close)
    upper=close+barrier*float(atr); lower=close-barrier*float(atr)
    for j in range(index+1,index+horizon+1):
        up=candles[j].high>=upper; down=candles[j].low<=lower
        if up and down: return 0,j-index,True
        if up: return 1,j-index,True
        if down: return -1,j-index,True
    return 0,None,True

def daily_context(daily, event_close_ms):
    close_times=[x.time+TF_MS["1d"] for x in daily]
    k=bisect.bisect_right(close_times,event_close_ms)-1
    if k<0:
        return {"daily_direction":None,"daily_adx":None,"daily_er":None}
    closed=daily[:k+1]
    direction=s.impulse_macd_direction(closed)
    adx=s.adx_values(closed,14)
    er=s._daily_efficiency_ratio(closed,14)
    return {"daily_direction":direction,
            "daily_adx":float(adx[-1]) if adx and adx[-1] is not None else None,
            "daily_er":float(er) if er is not None else None}

def event_features(candles, index, timeframe, md, signal, atr, adx):
    close=float(candles[index].close)
    atr_now=atr[index] if index<len(atr) else None
    adx_now=adx[index] if index<len(adx) else None
    adx_prev=adx[index-3] if index>=3 and index-3<len(adx) else None
    er=s._timeframe_efficiency_ratio(candles[:index+1],14)
    ema=s.ema([float(x.close) for x in candles[:index+1]],20)
    ema_slope=(float(ema[-1])-float(ema[-4]))/float(atr_now) if len(ema)>=4 and ema[-1] is not None and ema[-4] is not None and atr_now else None
    prior=candles[max(0,index-20):index]
    avg_vol=sum(max(0.0,float(x.volume)) for x in prior)/max(1,len(prior))
    vol_ratio=float(candles[index].volume)/avg_vol if avg_vol>0 else None
    active_ratio20=sum(1 for x in candles[max(0,index-19):index+1] if float(x.volume)>0)/min(20,index+1)
    rng=max(0.0,float(candles[index].high)-float(candles[index].low))
    clv=(float(candles[index].close)-float(candles[index].low))/rng if rng>0 else .5
    body=abs(float(candles[index].close)-float(candles[index].open))
    hist=(float(md[index])-float(signal[index])) if md[index] is not None and signal[index] is not None else None
    hist_prev=(float(md[index-3])-float(signal[index-3])) if index>=3 and md[index-3] is not None and signal[index-3] is not None else None
    roc3=(close/float(candles[index-3].close)-1.0) if index>=3 and candles[index-3].close else None
    return {
        "atr_pct":float(atr_now)/close if atr_now and close else None,
        "adx":float(adx_now) if adx_now is not None else None,
        "adx_rising":bool(adx_now is not None and adx_prev is not None and adx_now>adx_prev),
        "er":float(er) if er is not None else None,
        "ema20_slope_atr":ema_slope,
        "volume_ratio":vol_ratio,
        "active_ratio20":active_ratio20,
        "range_atr":rng/float(atr_now) if atr_now else None,
        "body_atr":body/float(atr_now) if atr_now else None,
        "close_location":clv,
        "macd_hist_atr":hist/float(atr_now) if hist is not None and atr_now else None,
        "macd_hist_change3_atr":(hist-hist_prev)/float(atr_now) if hist is not None and hist_prev is not None and atr_now else None,
        "roc3":roc3,
    }

def discover_cross_events(data_dir, coverage):
    events=[]
    assets=sorted({key[0] for key in coverage})
    btc_cache={}
    for venue in ("spot","futures"):
        for tf in ("1h","4h","1d"):
            btc_cache[(venue,tf)]=load_candles(data_dir,coverage.get(("BTC",venue,tf)))
    btc_close_cache={(venue,tf):[x.time+TF_MS[tf] for x in rows] for (venue,tf),rows in btc_cache.items()}
    for asset in assets:
        for venue in ("spot","futures"):
            daily=load_candles(data_dir,coverage.get((asset,venue,"1d")))
            if not daily: continue
            btc_daily=btc_cache.get((venue,"1d"),[])
            for tf in ("1h","4h"):
                candles=load_candles(data_dir,coverage.get((asset,venue,tf)))
                if len(candles)<80: continue
                md,signal=s.impulse_macd_series(candles)
                transitions=s.impulse_macd_transition_markers(md,signal)
                atr=s.atr_values(candles,14); adx=s.adx_values(candles,14)
                last_seen={"BUY":-10**30,"SELL":-10**30}
                for index,direction in transitions:
                    if index<60: continue
                    event_ms=int(candles[index].time)+TF_MS[tf]
                    cooldown=HORIZONS[tf]*TF_MS[tf]
                    if event_ms-last_seen[direction]<cooldown:
                        continue
                    last_seen[direction]=event_ms
                    label,bars,_maturity_check=first_barrier_label(candles,index,tf,atr)
                    last_close_ms=int(candles[-1].time)+TF_MS[tf]
                    matured=bool(event_ms+HORIZONS[tf]*TF_MS[tf] <= last_close_ms)
                    context=daily_context(daily,event_ms)
                    btc_context=daily_context(btc_daily,event_ms) if btc_daily else {"daily_direction":None,"daily_adx":None,"daily_er":None}
                    features=event_features(candles,index,tf,md,signal,atr,adx)
                    btc_rows=btc_cache.get((venue,tf),[])
                    btc_closes=btc_close_cache.get((venue,tf),[])
                    btc_i=bisect.bisect_right(btc_closes,event_ms)-1
                    btc_roc3=(float(btc_rows[btc_i].close)/float(btc_rows[btc_i-3].close)-1.0) if btc_i>=3 and btc_rows[btc_i-3].close else None
                    relative_roc3=(features["roc3"]-btc_roc3) if features.get("roc3") is not None and btc_roc3 is not None else None
                    events.append({
                        "asset":asset,"venue":venue,"timeframe":tf,
                        "direction":direction,"event_index":index,
                        "event_time_ms":event_ms,"event_label":label,
                        "event_matured":matured,"series_length":len(candles),
                        "bars_to_barrier":bars,
                        "btc_daily_direction":btc_context.get("daily_direction"),
                        "btc_daily_adx":btc_context.get("daily_adx"),
                        "btc_daily_er":btc_context.get("daily_er"),
                        "btc_roc3":btc_roc3,"relative_roc3":relative_roc3,
                        **context,**features,
                    })
    return events

def rule_metrics(rows, side=None, baseline_rows=None):
    baseline_rows = baseline_rows if baseline_rows is not None else rows
    if side:
        rows=[r for r in rows if r["direction"]==side]
        baseline=[r for r in baseline_rows if r["direction"]==side]
        sign=1 if side=="BUY" else -1
        n=len(rows)
        if not n:
            return {"signals":0,"precision":None,"base_rate":None,"recall":None}
        correct=sum(1 for r in rows if r["event_label"]==sign)
        base_correct=sum(1 for r in baseline if r["event_label"]==sign)
        return {"signals":n,"correct":correct,"precision":correct/n,
                "base_rate":base_correct/len(baseline) if baseline else None,
                "recall":correct/base_correct if base_correct else None}
    n=len(rows)
    if not n:
        return {"signals":0,"precision":None,"base_rate":None,"recall":None}
    correct=sum(1 for r in rows if r["event_label"]==(1 if r["direction"]=="BUY" else -1))
    base_correct=sum(1 for r in baseline_rows if r["event_label"]==(1 if r["direction"]=="BUY" else -1))
    return {"signals":n,"correct":correct,"precision":correct/n,
            "base_rate":base_correct/len(baseline_rows) if baseline_rows else None,
            "recall":correct/base_correct if base_correct else None}

def evaluate_cross_rules(events):
    rules={
        "cross_only":lambda r:True,
        "daily_aligned":lambda r:r["daily_direction"]==r["direction"],
        "daily_not_opposed":lambda r:r["daily_direction"] in (None,r["direction"]),
        "adx_rising":lambda r:r["adx_rising"],
        "er_ge_0_20":lambda r:r["er"] is not None and r["er"]>=.20,
        "volume_ratio_ge_1_2":lambda r:r["volume_ratio"] is not None and r["volume_ratio"]>=1.2,
        "active_ratio20_ge_0_5":lambda r:r["active_ratio20"]>=.5,
        "ema20_slope_aligned":lambda r:r["ema20_slope_atr"] is not None and r["ema20_slope_atr"]*(1 if r["direction"]=="BUY" else -1)>0,
        "macd_hist_acceleration_aligned":lambda r:r["macd_hist_change3_atr"] is not None and r["macd_hist_change3_atr"]*(1 if r["direction"]=="BUY" else -1)>0,
        "roc3_aligned":lambda r:r["roc3"] is not None and r["roc3"]*(1 if r["direction"]=="BUY" else -1)>0,
        "btc_relative_strength_aligned":lambda r:r["relative_roc3"] is not None and r["relative_roc3"]*(1 if r["direction"]=="BUY" else -1)>0,
        "close_location_directional":lambda r:r["close_location"]>=.65 if r["direction"]=="BUY" else r["close_location"]<=.35,
        "range_expansion_ge_1_2_atr":lambda r:r["range_atr"] is not None and r["range_atr"]>=1.2,
        "daily_aligned_btc_aligned":lambda r:r["daily_direction"]==r["direction"] and r["btc_daily_direction"]==r["direction"],
        "adx_rising_and_er":lambda r:r["adx_rising"] and r["er"] is not None and r["er"]>=.20,
        "daily_aligned_adx_er":lambda r:r["daily_direction"]==r["direction"] and r["adx_rising"] and r["er"] is not None and r["er"]>=.20,
        "daily_aligned_ema_hist":lambda r:r["daily_direction"]==r["direction"] and r["ema20_slope_atr"] is not None and r["macd_hist_change3_atr"] is not None and r["ema20_slope_atr"]*(1 if r["direction"]=="BUY" else -1)>0 and r["macd_hist_change3_atr"]*(1 if r["direction"]=="BUY" else -1)>0,
    }
    out={}
    for tf in ("1h","4h"):
        subset=[r for r in events if r["timeframe"]==tf and r.get("event_matured")]
        out[tf]={"all_events":len(subset),"buy_events":sum(r["direction"]=="BUY" for r in subset),
                 "sell_events":sum(r["direction"]=="SELL" for r in subset),"rules":{}}
        for name,fn in rules.items():
            selected=[r for r in subset if fn(r)]
            out[tf]["rules"][name]={
                "all":rule_metrics(selected,baseline_rows=subset),
                "BUY":rule_metrics(selected,"BUY",baseline_rows=subset),
                "SELL":rule_metrics(selected,"SELL",baseline_rows=subset),
            }
    return out

def oos_cross_rules(events):
    out={}
    for tf in ("1h","4h"):
        all_tf=[r for r in events if r["timeframe"]==tf and r.get("event_matured")]
        assets=sorted({r["asset"] for r in all_tf})
        folds=[]
        for fold in range(5):
            held=set(assets[fold::5])
            cutoff=sorted(r["event_time_ms"] for r in all_tf)[int(.70*len(all_tf))] if all_tf else 0
            test=[r for r in all_tf if r["asset"] in held and r["event_time_ms"]>cutoff]
            if not test: continue
            fold_result={"fold":fold,"test_events":len(test),"test_assets":len({r["asset"] for r in test}),"rules":{}}
            for name,fn in {
                "cross_only":lambda r:True,
                "daily_aligned":lambda r:r["daily_direction"]==r["direction"],
                "daily_not_opposed":lambda r:r["daily_direction"] in (None,r["direction"]),
                "adx_rising_er":lambda r:r["adx_rising"] and r["er"] is not None and r["er"]>=.20,
                "ema20_slope_aligned":lambda r:r["ema20_slope_atr"] is not None and r["ema20_slope_atr"]*(1 if r["direction"]=="BUY" else -1)>0,
                "macd_hist_acceleration_aligned":lambda r:r["macd_hist_change3_atr"] is not None and r["macd_hist_change3_atr"]*(1 if r["direction"]=="BUY" else -1)>0,
                "btc_relative_strength_aligned":lambda r:r["relative_roc3"] is not None and r["relative_roc3"]*(1 if r["direction"]=="BUY" else -1)>0,
                "daily_aligned_btc_aligned":lambda r:r["daily_direction"]==r["direction"] and r["btc_daily_direction"]==r["direction"],
                "daily_aligned_ema_hist":lambda r:r["daily_direction"]==r["direction"] and r["ema20_slope_atr"] is not None and r["macd_hist_change3_atr"] is not None and r["ema20_slope_atr"]*(1 if r["direction"]=="BUY" else -1)>0 and r["macd_hist_change3_atr"]*(1 if r["direction"]=="BUY" else -1)>0,
                "daily_aligned_adx_er":lambda r:r["daily_direction"]==r["direction"] and r["adx_rising"] and r["er"] is not None and r["er"]>=.20,
            }.items():
                sel=[r for r in test if fn(r)]
                fold_result["rules"][name]={"all":rule_metrics(sel,baseline_rows=test),"BUY":rule_metrics(sel,"BUY",baseline_rows=test),"SELL":rule_metrics(sel,"SELL",baseline_rows=test)}
            folds.append(fold_result)
        out[tf]=folds
    return out

def trade_outcome(c5, signal_index, direction, atr_value, stop_atr=1.0, target_multiple=1.5):
    if signal_index+1>=len(c5) or c5[signal_index+1].time!=c5[signal_index].time+TF_MS["5m"]:
        return None
    if atr_value is None or not math.isfinite(float(atr_value)) or atr_value<=0:
        return None
    end=min(len(c5)-1,signal_index+MAX_HOLD_BARS)
    if end-signal_index!=MAX_HOLD_BARS: return None
    entry=float(c5[signal_index+1].open); risk=float(atr_value)*float(stop_atr)
    sign=1 if direction=="BUY" else -1
    stop=entry-sign*risk; target=entry+sign*risk*float(target_multiple)
    outcome="TIMEOUT"; exit_price=float(c5[end].close); exit_idx=end
    for j in range(signal_index+1,end+1):
        bar=c5[j]
        stop_hit=bar.low<=stop if direction=="BUY" else bar.high>=stop
        target_hit=bar.high>=target if direction=="BUY" else bar.low<=target
        if stop_hit and target_hit:
            outcome="LOSS_SAME_BAR_CONSERVATIVE";exit_price=stop;exit_idx=j;break
        if stop_hit: outcome="LOSS";exit_price=stop;exit_idx=j;break
        if target_hit: outcome="WIN";exit_price=target;exit_idx=j;break
    life=c5[signal_index+1:exit_idx]
    highs=[entry,exit_price]+[float(x.high) for x in life]
    lows=[entry,exit_price]+[float(x.low) for x in life]
    mfe=(max(highs)-entry)/risk if direction=="BUY" else (entry-min(lows))/risk
    mae=(min(lows)-entry)/risk if direction=="BUY" else (entry-max(highs))/risk
    gross=((exit_price-entry)/risk)*sign
    return {"outcome":outcome,"gross_r":gross,"mfe_r":mfe,"mae_r":mae,
            "net_r_5bps":gross-(entry*.0005/risk),
            "net_r_10bps":gross-(entry*.0010/risk),
            "net_r_20bps":gross-(entry*.0020/risk),"entry_price":entry,
            "exit_price":exit_price,"stop_atr":float(stop_atr),"target_multiple":float(target_multiple),
            "risk_pct":100.0*risk/entry if entry else None,
            "cost_r_5bps":(entry*.0005/risk),"cost_r_10bps":(entry*.0010/risk),"cost_r_20bps":(entry*.0020/risk)}

def activity_ratio(candles, timeframe, asof_ms, lookback_bars):
    if not candles:
        return None, 0, 0
    close_times=[x.time+TF_MS[timeframe] for x in candles]
    end=bisect.bisect_right(close_times,int(asof_ms))
    sample=candles[max(0,end-lookback_bars):end]
    if not sample:
        return None, 0, 0
    active=sum(1 for x in sample if float(x.volume)>0)
    return active/len(sample),active,len(sample)

def entry_liquidity_metrics(c1m,c5,c15,asof_ms):
    r5,n5,total5=activity_ratio(c5,"5m",asof_ms,12)
    r15,n15,total15=activity_ratio(c15,"15m",asof_ms,8)
    r1h,n1h,total1h=activity_ratio(c1m,"1m",asof_ms,60)
    r15m,n15m,total15m=activity_ratio(c1m,"1m",asof_ms,15)
    liquid=bool(r5 is not None and r15 is not None and r5>=.50 and r15>=.70)
    engine_liquid=bool(liquid and r1h is not None and r1h>=.20 and n15m>=3)
    return {
        "active5m_last1h":r5,"active15m_last2h":r15,
        "active1m_last1h":r1h,"active1m_last15m":r15m,
        "active1m_count_last15m":n15m,
        "liquid_entry":liquid,"engine_liquid_entry":engine_liquid,
    }

def smc_confluence_metrics(smc_snapshots,c15,c15_close_times,atr15,asof_ms,direction,price,cross15_index):
    k=bisect.bisect_right(c15_close_times,int(asof_ms))-1
    if k<0 or k>=len(smc_snapshots):
        return {"smc_active_zone_match":False,"smc_post_cross_zone_match":False,
                "smc_recent_fresh_break":False,"smc_recent_retest":False,"smc_distance_atr":None}
    snap=smc_snapshots[k]
    same=[b for b in snap.get("active",[]) if b.get("direction")==direction]
    post=[b for b in same if int(b.get("created_index",-1))>cross15_index]
    def distance(block):
        lo=float(block.get("low",price)); hi=float(block.get("high",price))
        return 0.0 if lo<=price<=hi else min(abs(price-lo),abs(price-hi))
    atr=float(atr15[k]) if atr15[k] is not None and float(atr15[k])>0 else None
    d_all=min((distance(b) for b in same),default=None)
    d_post=min((distance(b) for b in post),default=None)
    recent=smc_snapshots[max(0,k-3):k+1]
    fresh=any(any(x.get("direction")==direction for x in x_snap.get("fresh",[])) for x_snap in recent)
    retest=any(direction in x_snap.get("retests",[]) for x_snap in recent)
    return {
        "smc_active_zone_match":bool(d_all is not None and atr is not None and d_all/atr<=.25),
        "smc_post_cross_zone_match":bool(d_post is not None and atr is not None and d_post/atr<=.25),
        "smc_recent_fresh_break":bool(fresh),
        "smc_recent_retest":bool(retest),
        "smc_distance_atr":(d_all/atr if d_all is not None and atr is not None else None),
    }

def entry_family_replay(data_dir, coverage, events):
    records=[]
    debug={venue:{tf:{"assets_in_universe":0,"assets_with_lower_tf":0,"assets_skipped_short_history":0,
                      "events_total":0,"events_no_lower_tf_history":0,"events_before_5m_history":0,"events_after_5m_history":0,
                      "events_in_5m_history":0,"events_skipped_recent":0,
                      "events_with_24h_outcome":0,"event_time_min":None,"event_time_max":None,
                      "lower_tf_start_ms":None,"lower_tf_end_ms":None}
                  for tf in ("1h","4h")} for venue in ("futures","spot")}
    now_ms=max(int(r["last"]) for r in coverage.values() if r.get("last"))
    btc_daily_cache={venue:load_candles(data_dir,coverage.get(("BTC",venue,"1d"))) for venue in ("futures","spot")}
    btc_daily_close_cache={venue:[x.time+TF_MS["1d"] for x in rows] for venue,rows in btc_daily_cache.items()}
    btc_5m_cache={venue:load_candles(data_dir,coverage.get(("BTC",venue,"5m"))) for venue in ("futures","spot")}
    btc_5m_close_cache={venue:[x.time+TF_MS["5m"] for x in rows] for venue,rows in btc_5m_cache.items()}
    btc_context_cache={venue:{} for venue in ("futures","spot")}
    assets_by_venue={venue:{asset for asset,v,tf in coverage if v==venue} for venue in ("futures","spot")}
    event_counts={(venue,tf):sum(1 for r in events if r["venue"]==venue and r["timeframe"]==tf)
                  for venue in ("futures","spot") for tf in ("1h","4h")}
    for venue in ("futures","spot"):
        for tf in ("1h","4h"):
            debug[venue][tf]["assets_in_universe"]=len(assets_by_venue[venue])
            debug[venue][tf]["events_total"]=event_counts[(venue,tf)]
    for asset in sorted({k[0] for k in coverage}):
      for venue in ("futures","spot"):
        if asset not in assets_by_venue[venue]:
            continue
        c1m=load_candles(data_dir,coverage.get((asset,venue,"1m")))
        c5=load_candles(data_dir,coverage.get((asset,venue,"5m")))
        c15=load_candles(data_dir,coverage.get((asset,venue,"15m")))
        daily_asset=load_candles(data_dir,coverage.get((asset,venue,"1d")))
        asset_events_for_venue=[r for r in events if r["asset"]==asset and r["venue"]==venue]
        for tf in ("1h","4h"):
            dbg=debug[venue][tf]
            if len(c5)>=400 and len(c15)>=200:
                dbg["assets_with_lower_tf"]+=1
                first_ms=int(c5[0].time)+TF_MS["5m"]
                last_ms=int(c5[-1].time)+TF_MS["5m"]
                dbg["lower_tf_start_ms"]=first_ms if dbg["lower_tf_start_ms"] is None else min(dbg["lower_tf_start_ms"],first_ms)
                dbg["lower_tf_end_ms"]=last_ms if dbg["lower_tf_end_ms"] is None else max(dbg["lower_tf_end_ms"],last_ms)
            else:
                dbg["assets_skipped_short_history"]+=1
                dbg["events_no_lower_tf_history"]+=sum(r["timeframe"]==tf for r in asset_events_for_venue)
        if len(c5)<400 or len(c15)<200: continue
        c5_times=[x.time for x in c5]
        c5_close_times=[x.time+TF_MS["5m"] for x in c5]
        c15_close_times=[x.time+TF_MS["15m"] for x in c15]
        daily_asset_close_times=[x.time+TF_MS["1d"] for x in daily_asset]
        daily_asset_context_cache={}
        hist5=s.sqzmom_histogram(c5); colors5=s.histogram_colors(hist5)
        hist15=s.sqzmom_histogram(c15); colors15=s.histogram_colors(hist15)
        md15,sg15=s.impulse_macd_series(c15)
        ema15=s.ema([float(x.close) for x in c15],20); atr15=s.atr_values(c15,14)
        smc_tracker=bt.SMCReplay()
        smc_snapshots=[smc_tracker.add(x) for x in c15]
        atr5=s.atr_values(c5,14)
        ema5=s.ema([float(x.close) for x in c5],20)
        md5,sg5=s.impulse_macd_series(c5)
        def entry_feature_metrics(j,asof_ms,trade_direction):
            atr=float(atr5[j]) if j<len(atr5) and atr5[j] else None
            candle=c5[j]
            rng=max(0.0,float(candle.high)-float(candle.low))
            clv=(float(candle.close)-float(candle.low))/rng if rng>0 else .5
            prior5=c5[max(0,j-20):j]
            avg5=sum(max(0.0,float(x.volume)) for x in prior5)/max(1,len(prior5))
            vr5=float(candle.volume)/avg5 if avg5>0 else None
            kk=bisect.bisect_right(c15_close_times,int(asof_ms))-1
            vr15=None; impulse15=None
            if kk>=0:
                prior15=c15[max(0,kk-20):kk]
                avg15=sum(max(0.0,float(x.volume)) for x in prior15)/max(1,len(prior15))
                vr15=float(c15[kk].volume)/avg15 if avg15>0 else None
                if md15[kk] is not None and sg15[kk] is not None:
                    impulse15=s.impulse_direction_from_values([md15[kk]],[sg15[kk]],c15[kk].close)
            ema_slope=((float(ema5[j])-float(ema5[j-3]))/atr
                       if j>=3 and ema5[j] is not None and ema5[j-3] is not None and atr else None)
            hist_accel=None
            if j>=3 and md5[j] is not None and sg5[j] is not None and md5[j-3] is not None and sg5[j-3] is not None and atr:
                hist_accel=((float(md5[j])-float(sg5[j]))-(float(md5[j-3])-float(sg5[j-3])))/atr
            impulse5=s.impulse_direction_from_values([md5[j]],[sg5[j]],candle.close) if md5[j] is not None and sg5[j] is not None else None
            roc3=(float(candle.close)/float(c5[j-3].close)-1.0) if j>=3 and c5[j-3].close else None
            btc_rows=btc_5m_cache[venue]; btc_closes=btc_5m_close_cache[venue]
            btc_i=bisect.bisect_right(btc_closes,int(asof_ms))-1
            btc_roc3=(float(btc_rows[btc_i].close)/float(btc_rows[btc_i-3].close)-1.0) if btc_i>=3 and btc_rows[btc_i-3].close else None
            relroc=(roc3-btc_roc3) if roc3 is not None and btc_roc3 is not None else None
            sign=1 if trade_direction=="BUY" else -1
            return {
                "volume_ratio_5m":vr5,"volume_ratio_15m":vr15,
                "close_location_5m":clv,
                "range_atr_5m":rng/atr if atr else None,
                "body_atr_5m":abs(float(candle.close)-float(candle.open))/atr if atr else None,
                "ema20_slope_atr_5m":ema_slope,"macd_hist_accel_atr_5m":hist_accel,
                "impulse5_direction":impulse5,"impulse15_direction":impulse15,
                "roc3_5m":roc3,"btc_relative_roc3_5m":relroc,
                "volume_5m_ge_1_2":bool(vr5 is not None and vr5>=1.2),
                "volume_5m_ge_1_5":bool(vr5 is not None and vr5>=1.5),
                "volume_15m_ge_1_2":bool(vr15 is not None and vr15>=1.2),
                "close_location_directional":bool(clv>=.65 if trade_direction=="BUY" else clv<=.35),
                "ema20_slope_aligned":bool(ema_slope is not None and ema_slope*sign>0),
                "macd_hist_accel_aligned":bool(hist_accel is not None and hist_accel*sign>0),
                "impulse5_aligned":bool(impulse5==trade_direction),
                "impulse15_aligned":bool(impulse15==trade_direction),
                "btc_relative_roc3_aligned":bool(relroc is not None and relroc*sign>0),
                "range_expansion_ge_1_2_atr":bool(atr is not None and rng/atr>=1.2),
                "body_ge_0_5_atr":bool(atr is not None and abs(float(candle.close)-float(candle.open))/atr>=.5),
            }
        def context_flags(asof_ms,trade_direction):
            ai=bisect.bisect_right(daily_asset_close_times,int(asof_ms))-1
            if ai>=0 and ai not in daily_asset_context_cache:
                daily_asset_context_cache[ai]=daily_context(daily_asset,int(asof_ms))
            asset_ctx=daily_asset_context_cache.get(ai,{})
            bi=bisect.bisect_right(btc_daily_close_cache[venue],int(asof_ms))-1
            if bi>=0 and bi not in btc_context_cache[venue]:
                btc_context_cache[venue][bi]=daily_context(btc_daily_cache[venue],int(asof_ms))
            btc_ctx=btc_context_cache[venue].get(bi,{})
            asset_aligned=asset_ctx.get("daily_direction")==trade_direction
            btc_aligned=btc_ctx.get("daily_direction")==trade_direction
            return {"daily_aligned":bool(asset_aligned),"btc_daily_aligned":bool(btc_aligned),
                    "daily_and_btc_aligned":bool(asset_aligned and btc_aligned),
                    "daily_direction_at_entry":asset_ctx.get("daily_direction"),
                    "btc_daily_direction_at_entry":btc_ctx.get("daily_direction"),
                    "daily_asset_bars":len(daily_asset),"btc_daily_bars":len(btc_daily_cache[venue]),
                    "daily_asset_index":ai,"btc_daily_index":bi}
        asset_events=[r for r in events if r["asset"]==asset and r["venue"]==venue and r["timeframe"] in ("1h","4h")]
        for event in asset_events:
            cross_ms=int(event["event_time_ms"]); direction=event["direction"]; tf=event["timeframe"]
            dbg=debug[venue][tf]
            if dbg["event_time_min"] is None or cross_ms<dbg["event_time_min"]: dbg["event_time_min"]=cross_ms
            if dbg["event_time_max"] is None or cross_ms>dbg["event_time_max"]: dbg["event_time_max"]=cross_ms
            first_lower_close=int(c5[0].time)+TF_MS["5m"]
            last_lower_close=int(c5[-1].time)+TF_MS["5m"]
            if cross_ms < first_lower_close:
                dbg["events_before_5m_history"]+=1
                continue
            if cross_ms > last_lower_close:
                dbg["events_after_5m_history"]+=1
                continue
            dbg["events_in_5m_history"]+=1
            if cross_ms > now_ms-24*60*60*1000:
                dbg["events_skipped_recent"]+=1
                continue
            dbg["events_with_24h_outcome"]+=1
            start=bisect.bisect_left(c5_times,cross_ms)
            if start<=0 or start>=len(c5)-MAX_HOLD_BARS-1: continue
            window_bars=48 if tf=="1h" else 96
            cross15_index=bisect.bisect_right(c15_close_times,cross_ms)-1
            end=min(len(c5)-MAX_HOLD_BARS-1,start+window_bars)
            # Entry on first 5m open after the higher-timeframe cross.
            immediate_signal=start-1
            if c5[start].time==cross_ms and c5[immediate_signal].time+TF_MS["5m"]==c5[start].time:
                activity=entry_liquidity_metrics(c1m,c5,c15,cross_ms)
                for stop_atr in (1.0,1.5,2.0):
                    result=trade_outcome(c5,immediate_signal,direction,atr5[immediate_signal],stop_atr=stop_atr)
                    if result:
                        smc=smc_confluence_metrics(smc_snapshots,c15,c15_close_times,atr15,cross_ms,direction,result["entry_price"],cross15_index)
                        records.append({"asset":asset,"venue":venue,"timeframe":tf,"direction":direction,
                            "method":"immediate_5m","signal_time_ms":cross_ms,"entry_delay_minutes":0.0,
                            "start_time_ms":cross_ms,"event_family":event.get("family", "impulse_cross"),
                            "event_families":event.get("families", [event.get("family", "impulse_cross")]),
                            "candidate_variant":event.get("candidate_variant", "baseline"),
                            "daily_direction_at_cross":event.get("daily_direction"),
                            "btc_daily_direction_at_cross":event.get("btc_daily_direction"),
                            **context_flags(cross_ms,direction),**entry_feature_metrics(immediate_signal,cross_ms,direction),**activity,**smc,**result})
            first_sqz=None; first_sqz_color=None; first_sqz_impulse=None
            pullback_seen=False; pullback_index=None; first_pullback_sqz=None
            # Find a fresh aligned OB break formed after the higher-timeframe cross,
            # then the first subsequent directional retest in the same post-cross window.
            start15=bisect.bisect_right(c15_close_times,cross_ms)
            end15=bisect.bisect_right(c15_close_times,cross_ms+window_bars*TF_MS["5m"])
            smc_fresh_ms=None; smc_retest_ms=None; smc_fresh_index=None
            for k_smc in range(max(0,start15),min(end15,len(smc_snapshots))):
                snap=smc_snapshots[k_smc]
                if smc_fresh_ms is None:
                    for fresh_event in snap.get("fresh",[]):
                        if fresh_event.get("direction")!=direction: continue
                        matched=next((b for b in snap.get("active",[])
                            if b.get("kind")==fresh_event.get("kind")
                            and b.get("direction")==direction
                            and abs(float(b.get("low",0))-float(fresh_event.get("low",0)))<=max(1e-10,abs(float(fresh_event.get("low",0)))*1e-6)
                            and abs(float(b.get("high",0))-float(fresh_event.get("high",0)))<=max(1e-10,abs(float(fresh_event.get("high",0)))*1e-6)),None)
                        if matched and int(matched.get("created_index",-1))>cross15_index:
                            smc_fresh_ms=int(c15[k_smc].time)+TF_MS["15m"]
                            smc_fresh_index=k_smc
                            break
                elif k_smc>smc_fresh_index and direction in snap.get("retests",[]):
                    post_cross_blocks=[b for b in snap.get("active",[])
                        if b.get("direction")==direction and int(b.get("created_index",-1))>cross15_index]
                    if post_cross_blocks:
                        smc_retest_ms=int(c15[k_smc].time)+TF_MS["15m"]
                        break
            def first_sqzmom_after(start_ms, end_ms, require_impulse=False):
                j0=bisect.bisect_left(c5_times,int(start_ms))
                j1=bisect.bisect_left(c5_times,int(end_ms))
                for jj in range(max(2,j0),min(j1,len(c5)-MAX_HOLD_BARS-1)):
                    if jj+1>=len(c5) or any(x is None for x in colors5[jj-2:jj+1]): continue
                    if s.sqzmom_direction_from_colors(colors5[jj-2:jj+1])!=direction: continue
                    asof_j=c5[jj].time+TF_MS["5m"]
                    kk=bisect.bisect_right(c15_close_times,asof_j)-1
                    if require_impulse:
                        if kk<0 or md15[kk] is None or sg15[kk] is None: continue
                        impulse_j=s.impulse_direction_from_values(md15[:kk+1],sg15[:kk+1],c15[kk].close)
                        if impulse_j!=direction: continue
                    return jj
                return None
            def first_sweep_reclaim(start_idx,end_idx,require_impulse=False):
                for jj in range(max(12,start_idx),min(end_idx,len(c5)-MAX_HOLD_BARS-1)):
                    prior=c5[jj-12:jj]
                    prior_low=min(float(x.low) for x in prior)
                    prior_high=max(float(x.high) for x in prior)
                    candle=c5[jj]
                    rng=max(0.0,float(candle.high)-float(candle.low))
                    clv=(float(candle.close)-float(candle.low))/rng if rng>0 else .5
                    if direction=="BUY":
                        valid=float(candle.low)<prior_low and float(candle.close)>prior_low and clv>=.60
                    else:
                        valid=float(candle.high)>prior_high and float(candle.close)<prior_high and clv<=.40
                    if not valid: continue
                    if require_impulse:
                        asof_j=c5_close_times[jj]
                        kk=bisect.bisect_right(c15_close_times,asof_j)-1
                        if kk<0 or md15[kk] is None or sg15[kk] is None: continue
                        if s.impulse_direction_from_values([md15[kk]],[sg15[kk]],c15[kk].close)!=direction: continue
                    return jj
                return None

            def first_ema_reclaim(start_idx,end_idx,require_impulse=False):
                for jj in range(max(20,start_idx),min(end_idx,len(c5)-MAX_HOLD_BARS-1)):
                    if ema5[jj] is None or ema5[jj-1] is None: continue
                    candle=c5[jj]
                    slope=float(ema5[jj])-float(ema5[jj-3]) if jj>=3 and ema5[jj-3] is not None else 0.0
                    rng=max(0.0,float(candle.high)-float(candle.low))
                    clv=(float(candle.close)-float(candle.low))/rng if rng>0 else .5
                    if direction=="BUY":
                        valid=float(candle.low)<=float(ema5[jj]) and float(candle.close)>float(ema5[jj]) and slope>0 and clv>=.55
                    else:
                        valid=float(candle.high)>=float(ema5[jj]) and float(candle.close)<float(ema5[jj]) and slope<0 and clv<=.45
                    if not valid: continue
                    if require_impulse:
                        asof_j=c5_close_times[jj]
                        kk=bisect.bisect_right(c15_close_times,asof_j)-1
                        if kk<0 or md15[kk] is None or sg15[kk] is None: continue
                        if s.impulse_direction_from_values([md15[kk]],[sg15[kk]],c15[kk].close)!=direction: continue
                    return jj
                return None

            def pre_cross_candidates(pre_start_ms,pre_end_ms,require_impulse=False,require_color=False):
                j0=bisect.bisect_left(c5_close_times,int(pre_start_ms))
                j1=bisect.bisect_left(c5_close_times,int(pre_end_ms))
                found=[]
                for jj in range(max(2,j0),min(j1,len(c5)-MAX_HOLD_BARS-1)):
                    if any(x is None for x in colors5[jj-2:jj+1]): continue
                    if s.sqzmom_direction_from_colors(colors5[jj-2:jj+1])!=direction: continue
                    asof_j=c5_close_times[jj]
                    kk=bisect.bisect_right(c15_close_times,asof_j)-1
                    if kk<0: continue
                    if require_impulse:
                        if md15[kk] is None or sg15[kk] is None: continue
                        if s.impulse_direction_from_values(md15[:kk+1],sg15[:kk+1],c15[kk].close)!=direction: continue
                    if require_color:
                        if colors15[kk] is None or not s._sqzmom_15m_confirms(colors15[kk],direction): continue
                    found.append(jj)
                return found

            for j in range(max(2,start-1),end):
                if j+1>=len(c5) or atr5[j] is None: continue
                asof=c5[j].time+TF_MS["5m"]
                k=bisect.bisect_right(c15_close_times,asof)-1
                if k<0: continue
                # A confirmed 15m EMA20 retest/reclaim, measured only from the last closed 15m candle.
                if ema15[k] is not None and atr15[k] is not None and atr15[k]>0:
                    if direction=="BUY":
                        touched=c5[j].low<=float(ema15[k])+.20*float(atr15[k]) and c5[j].close>=float(ema15[k])
                    else:
                        touched=c5[j].high>=float(ema15[k])-.20*float(atr15[k]) and c5[j].close<=float(ema15[k])
                    if touched and not pullback_seen:
                        pullback_seen=True; pullback_index=j
                if j<2 or any(x is None for x in colors5[j-2:j+1]): continue
                trigger=s.sqzmom_direction_from_colors(colors5[j-2:j+1])
                if trigger!=direction: continue
                if first_sqz is None: first_sqz=j
                color_ok=s._sqzmom_15m_confirms(colors15[k],direction) if colors15[k] is not None else False
                if color_ok and first_sqz_color is None: first_sqz_color=j
                impulse_dir=s.impulse_direction_from_values(md15[:k+1],sg15[:k+1],c15[k].close) if md15[k] is not None and sg15[k] is not None else None
                if impulse_dir==direction and first_sqz_impulse is None: first_sqz_impulse=j
                if pullback_seen and pullback_index is not None and j-pullback_index<=12 and first_pullback_sqz is None:
                    first_pullback_sqz=j
            pre_window_bars=12 if tf=="1h" else 48
            pre_candidates=pre_cross_candidates(cross_ms-pre_window_bars*TF_MS["5m"],cross_ms,False,False)
            pre_impulse=pre_cross_candidates(cross_ms-pre_window_bars*TF_MS["5m"],cross_ms,True,False)
            pre_color=pre_cross_candidates(cross_ms-pre_window_bars*TF_MS["5m"],cross_ms,False,True)
            pre_start_idx=bisect.bisect_left(c5_close_times,cross_ms-pre_window_bars*TF_MS["5m"])
            pre_end_idx=bisect.bisect_left(c5_close_times,cross_ms)
            pre_sweeps=[]
            pre_sweeps_impulse=[]
            for jj in range(max(12,pre_start_idx),min(pre_end_idx,len(c5)-MAX_HOLD_BARS-1)):
                if first_sweep_reclaim(jj,jj+1,False) is not None: pre_sweeps.append(jj)
                if first_sweep_reclaim(jj,jj+1,True) is not None: pre_sweeps_impulse.append(jj)
            methods={"sqzmom5":first_sqz,"sqzmom5_15m_color":first_sqz_color,
                     "sqzmom5_15m_impulse":first_sqz_impulse,"pullback_sqzmom5":first_pullback_sqz,
                     "pre_cross_first_sqzmom5":pre_candidates[0] if pre_candidates else None,
                     "pre_cross_last_sqzmom5":pre_candidates[-1] if pre_candidates else None,
                     "pre_cross_first_sqzmom5_15m_impulse":pre_impulse[0] if pre_impulse else None,
                     "pre_cross_last_sqzmom5_15m_impulse":pre_impulse[-1] if pre_impulse else None,
                     "pre_cross_first_sqzmom5_15m_color":pre_color[0] if pre_color else None,
                     "pre_cross_last_sqzmom5_15m_color":pre_color[-1] if pre_color else None,
                     "sweep_reclaim5":first_sweep_reclaim(start,end,False),
                     "sweep_reclaim5_15m_impulse":first_sweep_reclaim(start,end,True),
                     "ema20_reclaim5":first_ema_reclaim(start,end,False),
                     "ema20_reclaim5_15m_impulse":first_ema_reclaim(start,end,True),
                     "pre_cross_first_sweep_reclaim5":pre_sweeps[0] if pre_sweeps else None,
                     "pre_cross_last_sweep_reclaim5":pre_sweeps[-1] if pre_sweeps else None,
                     "pre_cross_first_sweep_reclaim5_15m_impulse":pre_sweeps_impulse[0] if pre_sweeps_impulse else None,
                     "pre_cross_last_sweep_reclaim5_15m_impulse":pre_sweeps_impulse[-1] if pre_sweeps_impulse else None}
            if smc_fresh_ms is not None:
                methods["smc_fresh_break_sqzmom5"]=first_sqzmom_after(smc_fresh_ms,cross_ms+window_bars*TF_MS["5m"],False)
                methods["smc_fresh_break_sqzmom5_15m_impulse"]=first_sqzmom_after(smc_fresh_ms,cross_ms+window_bars*TF_MS["5m"],True)
            if smc_retest_ms is not None:
                methods["smc_retest_sqzmom5"]=first_sqzmom_after(smc_retest_ms,cross_ms+window_bars*TF_MS["5m"],False)
                methods["smc_retest_sqzmom5_15m_impulse"]=first_sqzmom_after(smc_retest_ms,cross_ms+window_bars*TF_MS["5m"],True)
            for method,j in methods.items():
                if j is None or j+1>=len(c5) or atr5[j] is None: continue
                signal_ms=c5[j].time+TF_MS["5m"]
                activity=entry_liquidity_metrics(c1m,c5,c15,signal_ms)
                for stop_atr in (1.0,1.5,2.0):
                    result=trade_outcome(c5,j,direction,atr5[j],stop_atr=stop_atr)
                    if not result: continue
                    smc=smc_confluence_metrics(smc_snapshots,c15,c15_close_times,atr15,signal_ms,direction,result["entry_price"],cross15_index)
                    records.append({"asset":asset,"venue":venue,"timeframe":tf,"direction":direction,
                        "method":method,"signal_time_ms":signal_ms,
                        "entry_delay_minutes":round((signal_ms-cross_ms)/60000,2),
                        "start_time_ms":cross_ms,"event_family":event.get("family", "impulse_cross"),
                        "event_families":event.get("families", [event.get("family", "impulse_cross")]),
                        "candidate_variant":event.get("candidate_variant", "baseline"),
                        "daily_direction_at_cross":event.get("daily_direction"),
                        "btc_daily_direction_at_cross":event.get("btc_daily_direction"),
                        **context_flags(signal_ms,direction),**entry_feature_metrics(j,signal_ms,direction),**activity,**smc,**result})
    return records,debug

def summarize_basic(rows):
    if not rows:
        return {"signals":0}
    wins=sum(r["outcome"]=="WIN" for r in rows)
    return {
        "signals":len(rows),"wins":wins,"losses":len(rows)-wins,
        "win_rate":wins/len(rows),"avg_gross_r":statistics.mean(r["gross_r"] for r in rows),
        "avg_net_r_5bps":statistics.mean(r["net_r_5bps"] for r in rows),
        "avg_net_r_10bps":statistics.mean(r["net_r_10bps"] for r in rows),
        "avg_net_r_20bps":statistics.mean(r["net_r_20bps"] for r in rows),
        "median_net_r_10bps":statistics.median(r["net_r_10bps"] for r in rows),
        "median_risk_pct":statistics.median(r["risk_pct"] for r in rows),
        "median_delay_minutes":statistics.median(r["entry_delay_minutes"] for r in rows),
        "daily_aligned_share":statistics.mean(bool(r["daily_aligned"]) for r in rows),
        "btc_daily_aligned_share":statistics.mean(bool(r["btc_daily_aligned"]) for r in rows),
    }

def summarize_rows(rows):
    result=summarize_basic(rows)
    result["by_direction"]={
        side:summarize_basic([r for r in rows if r["direction"]==side])
        for side in ("BUY","SELL")
    }
    return result

def summarize_entries(records):
    out={}
    for tf in ("1h","4h"):
        out[tf]={}
        for venue in ("futures","spot"):
            out[tf][venue]={}
            for method in ("immediate_5m","sqzmom5","sqzmom5_15m_color","sqzmom5_15m_impulse","pullback_sqzmom5",
                           "smc_fresh_break_sqzmom5","smc_fresh_break_sqzmom5_15m_impulse",
                           "smc_retest_sqzmom5","smc_retest_sqzmom5_15m_impulse","pre_cross_first_sqzmom5","pre_cross_last_sqzmom5",
                           "pre_cross_first_sqzmom5_15m_impulse","pre_cross_last_sqzmom5_15m_impulse",
                           "pre_cross_first_sqzmom5_15m_color","pre_cross_last_sqzmom5_15m_color","sweep_reclaim5","sweep_reclaim5_15m_impulse",
                           "ema20_reclaim5","ema20_reclaim5_15m_impulse","pre_cross_first_sweep_reclaim5",
                           "pre_cross_last_sweep_reclaim5","pre_cross_first_sweep_reclaim5_15m_impulse",
                           "pre_cross_last_sweep_reclaim5_15m_impulse"):
                out[tf][venue][method]={}
                for stop_atr in (1.0,1.5,2.0):
                    rows=[r for r in records if r["timeframe"]==tf and r["venue"]==venue
                          and r["method"]==method and r["stop_atr"]==stop_atr]
                    liquid=[r for r in rows if r["liquid_entry"]]
                    engine_liquid=[r for r in rows if r["engine_liquid_entry"]]
                    out[tf][venue][method][str(stop_atr)]={
                        "all":summarize_rows(rows),
                        "liquid_entry":summarize_rows(liquid),
                        "liquid_daily_aligned":summarize_rows([r for r in liquid if r["daily_aligned"]]),
                        "liquid_daily_unaligned":summarize_rows([r for r in liquid if not r["daily_aligned"]]),
                        "liquid_daily_and_btc_aligned":summarize_rows([r for r in liquid if r["daily_and_btc_aligned"]]),
                        "liquid_daily_aligned_smc_zone":summarize_rows([r for r in liquid if r["daily_aligned"] and r["smc_active_zone_match"]]),
                        "liquid_daily_aligned_smc_post_cross_zone":summarize_rows([r for r in liquid if r["daily_aligned"] and r["smc_post_cross_zone_match"]]),
                        "liquid_daily_aligned_smc_recent_break":summarize_rows([r for r in liquid if r["daily_aligned"] and r["smc_recent_fresh_break"]]),
                        "liquid_daily_aligned_smc_recent_retest":summarize_rows([r for r in liquid if r["daily_aligned"] and r["smc_recent_retest"]]),
                        "engine_liquid_entry":summarize_rows(engine_liquid),
                        "engine_liquid_daily_aligned":summarize_rows([r for r in engine_liquid if r["daily_aligned"]]),
                    }
    return out

def entry_asset_time_holdout(records):
    out={}
    for tf in ("1h","4h"):
        out[tf]={}
        for venue in ("futures","spot"):
            out[tf][venue]={}
            for method in ("immediate_5m","sqzmom5","sqzmom5_15m_color","sqzmom5_15m_impulse","pullback_sqzmom5",
                           "smc_fresh_break_sqzmom5","smc_fresh_break_sqzmom5_15m_impulse",
                           "smc_retest_sqzmom5","smc_retest_sqzmom5_15m_impulse","pre_cross_first_sqzmom5","pre_cross_last_sqzmom5",
                           "pre_cross_first_sqzmom5_15m_impulse","pre_cross_last_sqzmom5_15m_impulse",
                           "pre_cross_first_sqzmom5_15m_color","pre_cross_last_sqzmom5_15m_color","sweep_reclaim5","sweep_reclaim5_15m_impulse",
                           "ema20_reclaim5","ema20_reclaim5_15m_impulse","pre_cross_first_sweep_reclaim5",
                           "pre_cross_last_sweep_reclaim5","pre_cross_first_sweep_reclaim5_15m_impulse",
                           "pre_cross_last_sweep_reclaim5_15m_impulse"):
                out[tf][venue][method]={}
                for stop_atr in (1.0,1.5,2.0):
                    rows=[r for r in records if r["timeframe"]==tf and r["venue"]==venue and r["method"]==method
                          and r["stop_atr"]==stop_atr and r["liquid_entry"]]
                    assets=sorted({r["asset"] for r in rows})
                    if len(rows)<10 or not assets:
                        out[tf][venue][method][str(stop_atr)]={"folds":[],"note":"too few liquid entries for holdout"}
                        continue
                    times=sorted(int(r["signal_time_ms"]) for r in rows)
                    cutoff=times[int(.70*(len(times)-1))]
                    folds=[]
                    for fold in range(5):
                        held=set(assets[fold::5])
                        test=[r for r in rows if r["asset"] in held and int(r["signal_time_ms"])>cutoff]
                        folds.append({
                            "fold":fold,"test_signals":len(test),"test_assets":len({r["asset"] for r in test}),
                            "all":summarize_rows(test),
                            "daily_aligned":summarize_rows([r for r in test if r["daily_aligned"]]),
                            "daily_and_btc_aligned":summarize_rows([r for r in test if r["daily_and_btc_aligned"]]),
                        })
                    out[tf][venue][method][str(stop_atr)]={"folds":folds,
                        "note":"asset/time holdout diagnostic; candidate selection used the same initial sample, so this is not an untouched final test"}
    return out

def entry_feature_filter_summary(records):
    out={}
    methods=("pre_cross_first_sqzmom5","pre_cross_first_sqzmom5_15m_impulse",
             "sqzmom5_15m_impulse","smc_fresh_break_sqzmom5","sweep_reclaim5",
             "sweep_reclaim5_15m_impulse","ema20_reclaim5","ema20_reclaim5_15m_impulse",
             "pre_cross_first_sweep_reclaim5","pre_cross_last_sweep_reclaim5",
             "pre_cross_first_sweep_reclaim5_15m_impulse","pre_cross_last_sweep_reclaim5_15m_impulse")
    filters={
        "volume_5m_ge_1_2":lambda r:r["volume_5m_ge_1_2"],
        "volume_5m_ge_1_5":lambda r:r["volume_5m_ge_1_5"],
        "volume_15m_ge_1_2":lambda r:r["volume_15m_ge_1_2"],
        "close_location_directional":lambda r:r["close_location_directional"],
        "ema20_slope_aligned":lambda r:r["ema20_slope_aligned"],
        "macd_hist_accel_aligned":lambda r:r["macd_hist_accel_aligned"],
        "impulse5_aligned":lambda r:r["impulse5_aligned"],
        "impulse15_aligned":lambda r:r["impulse15_aligned"],
        "btc_relative_roc3_aligned":lambda r:r["btc_relative_roc3_aligned"],
        "range_expansion_ge_1_2_atr":lambda r:r["range_expansion_ge_1_2_atr"],
        "body_ge_0_5_atr":lambda r:r["body_ge_0_5_atr"],
        "daily_aligned":lambda r:r["daily_aligned"],
        "daily_and_btc_aligned":lambda r:r["daily_and_btc_aligned"],
        "daily_btc_plus_volume":lambda r:r["daily_and_btc_aligned"] and r["volume_5m_ge_1_2"],
        "daily_btc_plus_ema":lambda r:r["daily_and_btc_aligned"] and r["ema20_slope_aligned"],
    }
    for tf in ("1h","4h"):
        out[tf]={}
        for venue in ("futures","spot"):
            out[tf][venue]={}
            for method in methods:
                base=[r for r in records if r["timeframe"]==tf and r["venue"]==venue
                      and r["method"]==method and r["stop_atr"]==1.5 and r["liquid_entry"]]
                out[tf][venue][method]={"base":summarize_rows(base),
                    "filters":{name:summarize_rows([r for r in base if predicate(r)])
                               for name,predicate in filters.items()}}
    return out


def entry_feature_filter_oos(records):
    tests=[
        ("1h","futures","pre_cross_first_sqzmom5","volume_15m_ge_1_2",lambda r:r["volume_15m_ge_1_2"]),
        ("1h","futures","pre_cross_first_sqzmom5","range_expansion_ge_1_2_atr",lambda r:r["range_expansion_ge_1_2_atr"]),
        ("1h","futures","pre_cross_first_sqzmom5_15m_impulse","range_expansion_ge_1_2_atr",lambda r:r["range_expansion_ge_1_2_atr"]),
        ("4h","futures","pre_cross_first_sqzmom5_15m_impulse","btc_relative_roc3_aligned",lambda r:r["btc_relative_roc3_aligned"]),
        ("4h","futures","smc_fresh_break_sqzmom5","impulse5_aligned",lambda r:r["impulse5_aligned"]),
    ]
    out={}
    for tf,venue,method,filter_name,predicate in tests:
        rows=[r for r in records if r["timeframe"]==tf and r["venue"]==venue
              and r["method"]==method and r["stop_atr"]==1.5 and r["liquid_entry"] and predicate(r)]
        assets=sorted({r["asset"] for r in rows})
        item={"filter":filter_name,"full_sample":summarize_rows(rows),"folds":[]}
        if len(rows)<10 or not assets:
            item["note"]="too few filtered entries for held-out asset/time diagnostics"
            out.setdefault(tf,{}).setdefault(venue,{})[method+":"+filter_name]=item
            continue
        times=sorted(int(r["signal_time_ms"]) for r in rows)
        cutoff=times[int(.70*(len(times)-1))]
        for fold in range(5):
            held=set(assets[fold::5])
            test=[r for r in rows if r["asset"] in held and int(r["signal_time_ms"])>cutoff]
            item["folds"].append({
                "fold":fold,"test_signals":len(test),"test_assets":len({r["asset"] for r in test}),
                "all":summarize_rows(test),
            })
        item["note"]="asset/time holdout diagnostic; these filters were discovered on this same sample, so folds are diagnostic rather than an untouched final test"
        out.setdefault(tf,{}).setdefault(venue,{})[method+":"+filter_name]=item
    return out


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--data",default="scanner3_research_data")
    ap.add_argument("--output",default="scanner3_trend_cross_entry_replay.json")
    args=ap.parse_args()
    data_dir=Path(args.data);coverage=load_coverage(data_dir)
    events=discover_cross_events(data_dir,coverage)
    cross_rules=evaluate_cross_rules(events)
    oos=oos_cross_rules(events)
    cross_rules_by_venue={}
    cross_oos_by_venue={}
    venue_event_summary={}
    for venue in ("spot","futures"):
        venue_events=[r for r in events if r["venue"]==venue]
        cross_rules_by_venue[venue]=evaluate_cross_rules(venue_events)
        cross_oos_by_venue[venue]=oos_cross_rules(venue_events)
        venue_event_summary[venue]={
            tf:{"events":sum(r["timeframe"]==tf for r in venue_events),
                "matured":sum(r["timeframe"]==tf and bool(r.get("event_matured")) for r in venue_events),
                "assets":len({r["asset"] for r in venue_events if r["timeframe"]==tf})}
            for tf in ("1h","4h")
        }
    entries,entry_debug=entry_family_replay(data_dir,coverage,events)
    maturity_debug={}
    for tf in ("1h","4h"):
        subset=[r for r in events if r["timeframe"]==tf]
        maturity_debug[tf]={
            "total":len(subset),
            "matured":sum(bool(r.get("event_matured")) for r in subset),
            "index_min":min((int(r["event_index"]) for r in subset),default=None),
            "index_max":max((int(r["event_index"]) for r in subset),default=None),
            "series_lengths":sorted({int(r["series_length"]) for r in subset}),
            "event_time_min":min((int(r["event_time_ms"]) for r in subset),default=None),
            "event_time_max":max((int(r["event_time_ms"]) for r in subset),default=None),
        }
    payload={
        "dataset":{"assets":len({k[0] for k in coverage}),"coverage_rows":len(coverage),
                   "spot_assets":len({k[0] for k in coverage if k[1]=="spot"}),
                   "futures_assets":len({k[0] for k in coverage if k[1]=="futures"})},
        "label_definition":{"1h":"first +/-3 ATR touch within 48 closed 1h bars",
                            "4h":"first +/-4 ATR touch within 42 closed 4h bars",
                            "same_bar_both_touched":"neutral","no_touch":"neutral"},
        "cross_event_count":len(events),
        "matured_cross_event_count":sum(bool(r.get("event_matured")) for r in events),
        "maturity_debug":maturity_debug,
        "cross_rules":cross_rules,"cross_oos":oos,
        "cross_rules_by_venue":cross_rules_by_venue,
        "cross_oos_by_venue":cross_oos_by_venue,
        "venue_event_summary":venue_event_summary,
        "entry_family_summary":summarize_entries(entries),
        "entry_feature_filter_summary":entry_feature_filter_summary(entries),
        "entry_feature_filter_oos":entry_feature_filter_oos(entries),
        "entry_replay_debug":entry_debug,
        "entry_asset_time_holdout":entry_asset_time_holdout(entries),
        "entry_records":entries,
        "limitations":[
            "Exact Scanner LazyBear Impulse MACD and SQZMOM implementations are used.",
            "Entry replay diagnostics distinguish events before, inside, and after the available lower-timeframe history; zero trades with events outside that window are not evidence of no signals.",
            "1m confirmation is not included in these entry-family variants; the separate exact-engine replay measures the current 1m-gated engine.",
            "The 4h start path is experimental and not part of the production engine.",
            "SMC fresh-break and retest entry variants are exploratory and use the causal research SMC tracker; they are not production gates.",
        "Entry holdout diagnostics are internal robustness checks because the candidate method was selected after inspecting the initial sample; they are not an untouched final test.",
            "No historical order-book, funding, open-interest, or liquidation series is available.",
        ],
    }
    out=Path(args.output)
    out.write_text(json.dumps(payload,indent=2,allow_nan=False),encoding="utf-8")
    pd_rows=entries
    if pd_rows:
        with out.with_suffix(".csv").open("w",newline="",encoding="utf-8") as f:
            w=csv.DictWriter(f,fieldnames=list(pd_rows[0].keys()));w.writeheader();w.writerows(pd_rows)
    md=[
        "# Scanner 3 — 1h/4h cross and entry-family replay","",
        f"- Frozen assets: {payload['dataset']['assets']}; cross events: {len(events)}.",
        "- Trend-start candidates use the exact Scanner LazyBear Impulse MACD transition markers.",
        "- Outcomes use symmetric volatility barriers; future candles are labels only.",
        "- Entry timing uses the exact Scanner SQZMOM histogram/color implementation.",
        "- Entries: immediate after cross, first 5m SQZMOM, 5m SQZMOM with 15m color confirmation, 5m SQZMOM with 15m Impulse MACD alignment, and first 15m EMA20 pullback/reclaim followed by 5m SQZMOM.",
        "",
        "## Entry family results","",
    ]
    for tf,venues in payload["entry_family_summary"].items():
        md += [f"### {tf}",""]
        for venue,methods in venues.items():
            md += [f"#### {venue}",""]
            for name,stops in methods.items():
                for stop_atr,scopes in stops.items():
                    x=scopes["liquid_entry"]; aligned=scopes["liquid_daily_aligned"]; both=scopes["liquid_daily_and_btc_aligned"]
                    md.append(f"- {name}, stop={stop_atr} ATR, liquid-only: n={x.get('signals',0)}, win rate={x.get('win_rate')}, net R 5/10/20 bps={x.get('avg_net_r_5bps')}/{x.get('avg_net_r_10bps')}/{x.get('avg_net_r_20bps')}; asset-daily aligned n={aligned.get('signals',0)}, net10={aligned.get('avg_net_r_10bps')}; asset+BTC daily aligned n={both.get('signals',0)}, net10={both.get('avg_net_r_10bps')}.")
            md.append("")
    md += ["## Lower-timeframe coverage and event eligibility","",
           "| Venue | TF | Assets in universe | Assets with usable 5m/15m | Assets skipped (short history) | Events total | Events missing lower TF | Before 5m history | Inside 5m history | After 5m history | Recent (<24h; not replayed) |",
           "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for venue in ("spot","futures"):
        for tf in ("1h","4h"):
            d=entry_debug[venue][tf]
            md.append(f"| {venue} | {tf} | {d['assets_in_universe']} | {d['assets_with_lower_tf']} | {d['assets_skipped_short_history']} | {d['events_total']} | {d['events_no_lower_tf_history']} | {d['events_before_5m_history']} | {d['events_in_5m_history']} | {d['events_after_5m_history']} | {d['events_skipped_recent']} |")
    md += ["","Times in the replay coverage diagnostics are based on actual received candle timestamps, not requested lookback lengths.","",
           "## Limitations",""]+["- "+x for x in payload["limitations"]]
    out.with_suffix(".md").write_text("\n".join(md)+"\n",encoding="utf-8")
    print(json.dumps({"cross_event_count":len(events),"cross_rules":cross_rules,
                      "entry_family_summary":payload["entry_family_summary"]},indent=2,allow_nan=False))

if __name__=="__main__":
    main()
