"""Scanner 5 chart rendering only. SMC overlays are never signal gates."""
from __future__ import annotations
import os,tempfile
from pathlib import Path
from datetime import datetime,timezone
from dataclasses import dataclass
from scanner import fetch_candles,impulse,rsi,ema
COLORS={("internal",1):"#3179F5",("internal",-1):"#F77C80",("swing",1):"#1848CC",("swing",-1):"#B22833"}
@dataclass
class OB:
    top:float;bottom:float;bias:int;source:int
def boxes(cs,length,kind):
    if len(cs)<length*2+5:return []
    hs=[x.high for x in cs];ls=[x.low for x in cs];cl=[x.close for x in cs];out=[]
    for i in range(length,len(cs)-length):
        typ="H" if hs[i]==max(hs[i-length:i+length+1]) else "L" if ls[i]==min(ls[i-length:i+length+1]) else None
        if not typ:continue
        level=hs[i] if typ=="H" else ls[i];end=min(len(cs)-1,i+length*3)
        broken=any((cl[j]>level if typ=="H" else cl[j]<level) for j in range(i+1,end+1))
        if not broken:continue
        idx=min(range(max(0,i-1),i+1),key=lambda k:ls[k]) if typ=="H" else max(range(max(0,i-1),i+1),key=lambda k:hs[k])
        out.append((kind,OB(hs[idx],ls[idx],1 if typ=="H" else -1,idx)))
    return out[-5:]
def draw_smc(ax,cs,offset,count):
    from matplotlib.patches import Rectangle
    found=boxes(cs,5,"internal")+boxes(cs,50,"swing")
    for kind,ob in found:
        lo,hi=min(ob.top,ob.bottom),max(ob.top,ob.bottom)
        if hi<=lo:continue
        x=max(0,min(count-1,ob.source-offset));color=COLORS[(kind,ob.bias)]
        ax.add_patch(Rectangle((x-.4,lo),count-.2-(x-.4),hi-lo,facecolor=color,edgecolor=color,alpha=.22,linewidth=1,zorder=1))
        ax.text(count-.7,(lo+hi)/2,f"15m {kind.upper()} {'BULL' if ob.bias==1 else 'BEAR'}",fontsize=6,color=color,ha="right")
    return len(found)
def draw_candles(ax,cs):
    from matplotlib.patches import Rectangle
    for i,c in enumerate(cs):
        color="#26A69A" if c.close>=c.open else "#EF5350";ax.vlines(i,c.low,c.high,color=color,linewidth=.9,zorder=2)
        lo=min(c.open,c.close);h=max(abs(c.close-c.open),abs(c.close)*.00005)
        ax.add_patch(Rectangle((i-.32,lo),.64,h,facecolor=color,edgecolor=color,zorder=3))
def make_chart(sym,path,direction=None):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    h1=fetch_candles(sym,"1h");m15=fetch_candles(sym,"15m");m5=fetch_candles(sym,"5m")
    if min(len(h1),len(m15),len(m5))<100:raise RuntimeError("Insufficient chart candles")
    vis=h1[-50:];fig,axs=plt.subplots(5,1,figsize=(14,18),gridspec_kw={"height_ratios":[3.8,1.3,1.3,1.3,1.3]},constrained_layout=True)
    price,im1,ra,im15,im5=axs;draw_candles(price,vis);n=draw_smc(price,m15,max(0,len(m15)-50),50)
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
    fig.savefig(path,dpi=130,bbox_inches="tight");plt.close(fig)
def send_signal_charts(symbols,signals):
    token=os.getenv("TELEGRAM_BOT_TOKEN","").strip();chat=os.getenv("TELEGRAM_CHAT_ID","").strip()
    if not token or not chat:return
    import requests
    dirs={x["symbol"]:x["direction"] for x in signals}
    with tempfile.TemporaryDirectory() as d:
        for i,sym in enumerate(dict.fromkeys(symbols)):
            try:
                path=str(Path(d)/f"scanner5_{i}.png");make_chart(sym,path,dirs.get(sym))
                with open(path,"rb") as f:
                    r=requests.post(f"https://api.telegram.org/bot{token}/sendPhoto",data={"chat_id":chat,"caption":f"Scanner 5 chart | {sym}"},files={"photo":f},timeout=90);r.raise_for_status()
            except Exception as e:print(f"Chart skipped {sym}: {e}")
