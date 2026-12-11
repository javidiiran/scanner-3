"""Scanner 5 chart rendering and shared SMC order-block calculations."""
from __future__ import annotations
import os,tempfile,math
from pathlib import Path
from datetime import datetime,timezone
from dataclasses import dataclass
from scanner import fetch_candles,impulse,rsi,ema
SMC_INTERNAL_ENABLED = True
SMC_SWING_ENABLED = True
SMC_INTERNAL_LENGTH = 5
SMC_SWING_LENGTH = 50
SMC_OB_ATR_LENGTH = 200
SMC_OB_DISPLAY_COUNT = 5
SMC_COLORS = {
    ("internal", 1): "#3179F5", ("internal", -1): "#F77C80",
    ("swing", 1): "#1848CC", ("swing", -1): "#B22833",
}
@dataclass
class _SMCOrderBlock:
    bar_high: float
    bar_low: float
    bias: int
    source_index: int
    created_index: int


def _smc_true_ranges(candles: list[Candle]) -> list[float]:
    out = []
    for i, candle in enumerate(candles):
        out.append(candle.high-candle.low if i == 0 else max(
            candle.high-candle.low,
            abs(candle.high-candles[i-1].close),
            abs(candle.low-candles[i-1].close)))
    return out

def _smc_rma(values: list[float], length: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if len(values) < length:
        return out
    current = sum(values[:length]) / length
    out[length-1] = current
    for i in range(length, len(values)):
        current = (current*(length-1)+values[i])/length
        out[i] = current
    return out

def _smc_pine_leg_values(candles: list[Candle], length: int) -> list[int]:
    n=len(candles); legs=[0]*n; state=0
    highs=[x.high for x in candles]; lows=[x.low for x in candles]
    for i in range(n):
        if i >= length:
            pivot_i=i-length
            recent_high=max(highs[i-length+1:i+1])
            recent_low=min(lows[i-length+1:i+1])
            new_leg_high=highs[pivot_i]>recent_high
            new_leg_low=lows[pivot_i]<recent_low
            if new_leg_high: state=0
            elif new_leg_low: state=1
        legs[i]=state
    return legs

def _smc_pine_pivot_levels(candles: list[Candle], length: int):
    legs=_smc_pine_leg_values(candles,length)
    highs=[x.high for x in candles]; lows=[x.low for x in candles]
    out_high=[None]*len(candles); out_low=[None]*len(candles)
    pivot_high=None; pivot_low=None; previous_leg=legs[0] if legs else 0
    for i in range(1,len(candles)):
        if legs[i] != previous_leg:
            candidate=i-length
            if candidate>=0:
                if legs[i]==1: pivot_low=lows[candidate]
                else: pivot_high=highs[candidate]
        previous_leg=legs[i]
        out_high[i]=pivot_high; out_low[i]=pivot_low
    if out_high:
        out_high[0]=None; out_low[0]=None
    return out_high,out_low

def _smc_build_order_blocks(candles: list[Candle], length=SMC_INTERNAL_LENGTH, kind="internal", return_latest=False, return_all_active=False):
    """Port Scanner 10.3 LuxAlgo structure gating, OB extraction and mitigation."""
    n=len(candles)
    if n < max(SMC_OB_ATR_LENGTH,length)+2:
        return []
    atr=_smc_rma(_smc_true_ranges(candles),SMC_OB_ATR_LENGTH)
    parsed_high=[]; parsed_low=[]
    for i,bar in enumerate(candles):
        high_volatility=atr[i] is not None and (bar.high-bar.low)>=2.0*atr[i]
        parsed_high.append(bar.low if high_volatility else bar.high)
        parsed_low.append(bar.high if high_volatility else bar.low)
    legs=_smc_pine_leg_values(candles,length)
    if kind == "internal":
        swing_high_levels,swing_low_levels=_smc_pine_pivot_levels(candles,SMC_SWING_LENGTH)
    else:
        swing_high_levels=swing_low_levels=None
    pivot_high=None; pivot_low=None
    pivot_high_index=-1; pivot_low_index=-1
    pivot_high_crossed=False; pivot_low_crossed=False
    active=[]; latest_created=None; previous_leg=legs[0]
    for i in range(1,n):
        if legs[i] != previous_leg:
            candidate=i-length
            if candidate>=0:
                if legs[i]==1:
                    pivot_low=candles[candidate].low
                    pivot_low_index=candidate
                    pivot_low_crossed=False
                else:
                    pivot_high=candles[candidate].high
                    pivot_high_index=candidate
                    pivot_high_crossed=False
        previous_leg=legs[i]
        high_extra=(kind != "internal" or
                    (pivot_high is not None and swing_high_levels[i] is not None
                     and pivot_high != swing_high_levels[i]))
        low_extra=(kind != "internal" or
                   (pivot_low is not None and swing_low_levels[i] is not None
                    and pivot_low != swing_low_levels[i]))
        if (high_extra and pivot_high is not None and not pivot_high_crossed
                and candles[i-1].close<=pivot_high and candles[i].close>pivot_high):
            pivot_high_crossed=True
            if i>pivot_high_index:
                idx=min(range(max(0,pivot_high_index),i),key=lambda k:parsed_low[k])
                latest_created=_SMCOrderBlock(parsed_high[idx],parsed_low[idx],1,idx,i)
                active.insert(0,latest_created)
                if len(active)>100: active.pop()
        if (low_extra and pivot_low is not None and not pivot_low_crossed
                and candles[i-1].close>=pivot_low and candles[i].close<pivot_low):
            pivot_low_crossed=True
            if i>pivot_low_index:
                idx=max(range(max(0,pivot_low_index),i),key=lambda k:parsed_high[k])
                latest_created=_SMCOrderBlock(parsed_high[idx],parsed_low[idx],-1,idx,i)
                active.insert(0,latest_created)
                if len(active)>100: active.pop()
        survivors=[]
        for ob in active:
            invalid=(ob.bias==-1 and candles[i].high>ob.bar_high) or (ob.bias==1 and candles[i].low<ob.bar_low)
            if not invalid: survivors.append(ob)
        active=survivors
    if return_latest:
        # A newly created block can be mitigated by a later closed candle.
        # Return the newest surviving/active block, not that stale creation.
        latest_active=max(active,key=lambda ob:ob.created_index,default=None)
        return [(kind,latest_active)] if latest_active is not None else []
    if return_all_active:
        return [(kind,ob) for ob in active]
    return [(kind,ob) for ob in active[:SMC_OB_DISPLAY_COUNT]]

def _smc_build_all_boxes(candles: list[Candle]):
    boxes=[]
    if SMC_INTERNAL_ENABLED:
        boxes.extend(_smc_build_order_blocks(candles,SMC_INTERNAL_LENGTH,"internal"))
    if SMC_SWING_ENABLED:
        boxes.extend(_smc_build_order_blocks(candles,SMC_SWING_LENGTH,"swing"))
    return boxes

def _smc_recent_opposite_touch(candles: list[Candle], expected_bias: int, lookback: int = 5):
    """True if any of the last closed candles touched an opposing OB active before that candle.

    None means insufficient history; callers must fail closed rather than treating it as clear.
    """
    if expected_bias not in (-1, 1) or lookback < 1:
        return None
    required=max(SMC_OB_ATR_LENGTH,SMC_SWING_LENGTH)+2+lookback
    if len(candles) < required:
        return None
    configs=(("internal",SMC_INTERNAL_LENGTH),("swing",SMC_SWING_LENGTH))
    for index in range(len(candles)-lookback,len(candles)):
        candle=candles[index]
        prior=candles[:index]
        for kind,length in configs:
            active=_smc_build_order_blocks(prior,length,kind,return_all_active=True)
            for _,ob in active:
                if ob.bias == expected_bias:
                    continue
                zone_low,zone_high=_smc_price_bounds(ob)
                # Full candle range includes wick and body; equality counts as a touch.
                if candle.low <= zone_high and candle.high >= zone_low:
                    return True
    return False


def _smc_price_bounds(ob: _SMCOrderBlock):
    return min(ob.bar_high,ob.bar_low),max(ob.bar_high,ob.bar_low)

def _smc_visible_boxes(boxes, candles: list[Candle], visible_bars=50):
    if not candles: return []
    view=candles[-visible_bars:]
    lows=[bar.low for bar in view]; highs=[bar.high for bar in view]
    span=max(max(highs)-min(lows),max(highs)*0.001)
    y_min=min(lows)-span*0.08; y_max=max(highs)+span*0.08
    visible=[]
    for kind,ob in boxes:
        lo,hi=_smc_price_bounds(ob)
        if math.isfinite(lo) and math.isfinite(hi) and hi>y_min and lo<y_max:
            visible.append((kind,ob))
    return visible

def _draw_15m_smc_boxes_on_1h(ax, candles_15m_all: list[Candle],
                                candles_1h_visible: list[Candle]) -> int:
    """Project active 15m Internal/Swing order blocks onto the visible 1h price chart."""
    from matplotlib.patches import Rectangle

    if not candles_15m_all or not candles_1h_visible:
        return 0
    boxes = _smc_build_all_boxes(candles_15m_all)
    if not boxes:
        return 0
    first_visible_ms = candles_1h_visible[0].time
    visible_lows = [bar.low for bar in candles_1h_visible]
    visible_highs = [bar.high for bar in candles_1h_visible]
    span = max(max(visible_highs) - min(visible_lows), max(visible_highs) * 0.001)
    y_min = min(visible_lows) - span * 0.08
    y_max = max(visible_highs) + span * 0.08
    times_1h = [bar.time for bar in candles_1h_visible]
    drawn = 0
    for kind, ob in boxes:
        lo, hi = _smc_price_bounds(ob)
        if not (math.isfinite(lo) and math.isfinite(hi)) or hi <= y_min or lo >= y_max:
            continue
        if ob.source_index < 0 or ob.source_index >= len(candles_15m_all):
            continue
        source_time = candles_15m_all[ob.source_index].time
        # Find the 1h candle containing the source 15m candle; older active
        # blocks remain visible from the left edge of the displayed window.
        left = 0
        for index, candle_time in enumerate(times_1h):
            if candle_time <= source_time:
                left = index
            else:
                break
        color = SMC_COLORS.get((kind, ob.bias), "#9CA3AF")
        ax.add_patch(Rectangle((left - 0.42, lo), 49.8 - (left - 0.42), hi - lo,
                               facecolor=color, edgecolor=color, alpha=0.25,
                               linewidth=1.1, zorder=1))
        label = f"15m {kind.upper()} {'BULL' if ob.bias == 1 else 'BEAR'}"
        ax.text(49.0, (lo + hi) / 2, label, color=color, fontsize=7,
                ha="right", va="center",
                bbox={"facecolor": "#111827", "edgecolor": "none",
                      "alpha": 0.72, "pad": 1.1}, zorder=5)
        drawn += 1
    return drawn

def draw_smc(ax, candles_15m, candles_1h):
    return _draw_15m_smc_boxes_on_1h(ax, candles_15m, candles_1h)

def draw_candles(ax,cs):
    from matplotlib.patches import Rectangle
    for i,c in enumerate(cs):
        color="#26A69A" if c.close>=c.open else "#EF5350";ax.vlines(i,c.low,c.high,color=color,linewidth=.9,zorder=2)
        lo=min(c.open,c.close);h=max(abs(c.close-c.open),abs(c.close)*.00005)
        ax.add_patch(Rectangle((i-.32,lo),.64,h,facecolor=color,edgecolor=color,zorder=3))
def _format_chart_time_axis(ax, candles: list[Candle]) -> None:
    count = len(candles)
    if not count:
        return
    tick_count = min(8, count)
    positions = sorted(set(round(i * (count - 1) / max(tick_count - 1, 1))
                           for i in range(tick_count)))
    labels = [datetime.fromtimestamp(candles[pos].time / 1000, tz=timezone.utc).strftime("%m-%d %H:%M")
              for pos in positions]
    ax.set_xticks(positions)
    ax.set_xticklabels(labels, rotation=20, ha="right", fontsize=8)
    ax.set_xlim(-1, count)



# ---------------------------------------------------------------------------
# Scanner 10.3 LuxAlgo SMC Order Block calculation shared by the signal filter
# and the chart overlay. Only active, unmitigated blocks qualify for confirmation.
# ---------------------------------------------------------------------------
SMC_INTERNAL_ENABLED = True
SMC_SWING_ENABLED = True
SMC_INTERNAL_LENGTH = 5
SMC_SWING_LENGTH = 50
SMC_OB_ATR_LENGTH = 200
SMC_OB_FILTER = "ATR"
SMC_OB_MITIGATION = "HIGHLOW"
SMC_OB_DISPLAY_COUNT = 5
SMC_COLORS = {
    ("internal", 1): "#3179F5", ("internal", -1): "#F77C80",
    ("swing", 1): "#1848CC", ("swing", -1): "#B22833",
}

@dataclass
class _SMCOrderBlock:
    # Keep LuxAlgo's raw parsedHighs/parsedLows ordering, including its
    # deliberate high-volatility swap, exactly as Scanner 10.3 does.
    bar_high: float
    bar_low: float
    bias: int
    source_index: int
    created_index: int

def make_chart(sym,path,direction=None):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    h1=fetch_candles(sym,"1h");m15=fetch_candles(sym,"15m");m5=fetch_candles(sym,"5m")
    if min(len(h1),len(m15),len(m5))<100:raise RuntimeError("Insufficient chart candles")
    vis=h1[-50:];fig,axs=plt.subplots(5,1,figsize=(14,18),gridspec_kw={"height_ratios":[3.8,1.3,1.3,1.3,1.3]},constrained_layout=True)
    price,im1,ra,im15,im5=axs;draw_candles(price,vis);n=draw_smc(price,m15,vis)
    price.set_title(f"{sym} | 1H PRICE + 15M SMC ORDER BLOCKS ({n})"+(f" | {direction}" if direction else ""))
    for ax,cs,label in ((im1,h1,"1H"),(im15,m15,"15M"),(im5,m5,"5M")):
        md,sg=impulse(cs);md=md[-50:];sg=sg[-50:]
        ax.plot(range(len(md)),md,label=f"Impulse MD {label}",color="#2962FF");ax.plot(range(len(sg)),sg,label="Impulse Signal",color="#FF6D00")
        ax.axhline(0,color="#888",linewidth=.7);ax.legend(loc="upper left",frameon=False)
    raw=rsi([c.close for c in h1]);valid=[float(x) for x in raw if x is not None];sig=ema(valid,9)
    ra.plot(range(len(raw[-50:])),raw[-50:],label="RSI (14)",color="#7E57C2");ra.plot(range(len(sig[-50:])),sig[-50:],label="RSI Signal (EMA 9)",color="#FBC02D")
    for y in (30,50,70):ra.axhline(y,color="#888",linestyle="--",linewidth=.7)
    ra.set_ylim(0,100);ra.set_title("1H RSI (14) + RSI SIGNAL (EMA 9)");ra.legend(loc="upper left",frameon=False)
    for ax in axs:ax.grid(True,alpha=.2)
    for ax,cs in ((price,vis),(im1,h1[-50:]),(ra,vis),(im15,m15[-50:]),(im5,m5[-50:])):
        _format_chart_time_axis(ax,cs)
    price.set_ylabel("Price");im1.set_ylabel("Impulse");ra.set_ylabel("RSI");im15.set_ylabel("Impulse");im5.set_ylabel("Impulse")
    fig.savefig(path,dpi=130,bbox_inches="tight");plt.close(fig)
def send_signal_charts(symbols,signals,archive_dir=None):
    token=os.getenv("TELEGRAM_BOT_TOKEN","").strip();chat=os.getenv("TELEGRAM_CHAT_ID","").strip()
    if (not token or not chat) and archive_dir is None:return
    import requests
    dirs={x["symbol"]:x["direction"] for x in signals}
    archive_charts=Path(archive_dir)/"charts" if archive_dir else None
    if archive_charts is not None:archive_charts.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory() as d:
        for i,sym in enumerate(dict.fromkeys(symbols)):
            try:
                path=str(Path(d)/f"scanner5_{i}.png");make_chart(sym,path,dirs.get(sym))
                if archive_charts is not None:
                    safe_symbol="".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(sym))
                    (archive_charts/f"{safe_symbol}.png").write_bytes(Path(path).read_bytes())
                if token and chat:
                    with open(path,"rb") as f:
                        r=requests.post(f"https://api.telegram.org/bot{token}/sendPhoto",data={"chat_id":chat,"caption":f"Scanner 5 chart | {sym}"},files={"photo":f},timeout=90);r.raise_for_status()
                        if not r.json().get("ok"):raise RuntimeError("Telegram sendPhoto returned ok=false")
            except Exception as e:print(f"Chart skipped {sym}: {e}")
