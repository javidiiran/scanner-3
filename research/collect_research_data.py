#!/usr/bin/env python3
import argparse, csv, gzip, json, random, re, time, urllib.request, urllib.parse
from pathlib import Path
from datetime import datetime, timezone

def get(url):
    last_error=None
    for attempt in range(6):
        req=urllib.request.Request(url, headers={"User-Agent":"Scanner3Research/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=60) as response:
                return json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            last_error=exc
            if exc.code not in (408,429,500,502,503,504) or attempt==5:
                raise
            retry_after=exc.headers.get("Retry-After")
            try: delay=float(retry_after) if retry_after else min(2**attempt,30)
            except (TypeError,ValueError): delay=min(2**attempt,30)
            time.sleep(delay+random.random())
        except (urllib.error.URLError,TimeoutError) as exc:
            last_error=exc
            if attempt==5: raise
            time.sleep(min(2**attempt,30)+random.random())
    raise RuntimeError(f"Market-data request failed after retries: {url}") from last_error

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--count",type=int,default=100)
    p.add_argument("--days",type=int,default=180)
    p.add_argument("--seed",type=int,default=3972026)
    p.add_argument("--sample-symbols-file",default=None,
                   help="Freeze the exact research sample symbols instead of reselecting by current ranks")
    p.add_argument("--frozen-assets-file",default=None,
                   help="Reuse an earlier manifest's exact assets, Spot pairs and Futures contracts without querying market listings")
    p.add_argument("--source-artifact-id",default=None)
    p.add_argument("--out",default="scanner3_research_data")
    a=p.parse_args()
    out=Path(a.out); out.mkdir(parents=True,exist_ok=True)
    frozen_source={}
    if a.frozen_assets_file:
        frozen_source=json.loads(Path(a.frozen_assets_file).read_text(encoding="utf-8"))
        sample=frozen_source.get("assets",[])
        if len(sample)!=a.count or len({x.get("symbol") for x in sample})!=a.count:
            raise RuntimeError("Frozen assets manifest must contain exactly --count unique assets")
    else:
        coins=[]
        for page in (1,2):
            coins += get("https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&order=market_cap_desc&per_page=250&page=%d&sparkline=false"%page)
            time.sleep(1.5)
        spot=get("https://api.kraken.com/0/public/AssetPairs")["result"]
        futures=get("https://futures.kraken.com/derivatives/api/v3/instruments")["instruments"]
        sp={}
        for k,v in spot.items():
            ws=v.get("wsname","")
            if v.get("status") not in (None,"online") or "/" not in ws: continue
            base,quote=ws.split("/",1)
            if quote not in ("USD","USDT","USDC"): continue
            base={"XBT":"BTC","XXBT":"BTC","XDG":"DOGE"}.get(base,base)
            sp.setdefault(base,[]).append(k)
        fu={}
        for v in futures:
            sym=v.get("symbol","").upper()
            m=re.match(r"^(?:PF|PI)_([A-Z0-9]+?)(?:USD|USDT|USDC)$",sym)
            if m and v.get("tradeable",True):
                base={"XBT":"BTC","XDG":"DOGE"}.get(m.group(1),m.group(1))
                fu.setdefault(base,[]).append(sym)
        eligible=[]
        seen=set()
        for coin in coins:
            symbol=coin.get("symbol","").upper()
            if symbol in seen or symbol in {"USDT","USDC","DAI","USDE","TUSD","FDUSD","USDP"}: continue
            seen.add(symbol); symbol={"XBT":"BTC"}.get(symbol,symbol)
            if symbol not in sp and symbol not in fu: continue
            eligible.append({"id":coin["id"],"name":coin["name"],"symbol":symbol,"rank":coin["market_cap_rank"],
                             "market_cap":coin.get("market_cap"),"spot_pairs":sp.get(symbol,[]),"futures":sorted(fu.get(symbol,[]),key=lambda x:(not x.startswith("PF_"),x))[:1]})
        if a.sample_symbols_file:
            frozen_symbols=[x.strip().upper() for x in Path(a.sample_symbols_file).read_text().splitlines() if x.strip()]
            if len(frozen_symbols)!=a.count or len(set(frozen_symbols))!=a.count:
                raise RuntimeError("Frozen symbol file must contain exactly --count unique symbols")
            by_symbol={x["symbol"]:x for x in eligible}
            missing=[symbol for symbol in frozen_symbols if symbol not in by_symbol]
            if missing:
                raise RuntimeError("Frozen sample symbols no longer eligible on Kraken/CoinGecko: "+",".join(missing))
            sample=[by_symbol[symbol] for symbol in frozen_symbols]
        else:
            rng=random.Random(a.seed)
            bands=[(1,50),(51,150),(151,300),(301,500)]
            sample=[]
            for lo,hi in bands:
                group=[x for x in eligible if x["rank"] and lo<=x["rank"]<=hi]
                rng.shuffle(group); sample.extend(group[:a.count//4])
            have={x["symbol"] for x in sample}
            rest=[x for x in eligible if x["symbol"] not in have]
            rng.shuffle(rest); sample.extend(rest[:a.count-len(sample)])
            btc=next((x for x in eligible if x["symbol"]=="BTC"),None)
            if btc and "BTC" not in {x["symbol"] for x in sample}: sample[-1]=btc
            sample=sorted(sample,key=lambda x:x["rank"])
        if len(sample)<a.count: raise RuntimeError("Not enough Kraken-listed assets; do not lower sample silently")
    manifest={"created_utc":datetime.now(timezone.utc).isoformat(),"seed":frozen_source.get("seed",a.seed),"count":len(sample),
              "futures_history_days":a.days,"lower_timeframe_lookbacks_days":{"15m":180,"5m":180,"1m":7},
              "sample_symbols_frozen":bool(a.sample_symbols_file or a.frozen_assets_file),
              "source_artifact_id":a.source_artifact_id,
              "source_manifest_created_utc":frozen_source.get("created_utc"),
              "rank_snapshot":frozen_source.get("rank_snapshot","CoinGecko USD market cap ranks, frozen now"),
              "assets":sample,"coverage":[]}
    now=int(time.time())
    for i,asset in enumerate(sample,1):
        print("[%d/%d] %s rank=%s"%(i,len(sample),asset["symbol"],asset["rank"]),flush=True)
        for contract in asset["futures"]:
            for tf,mins,lookback in (("1h",60,a.days),("4h",240,a.days),("1d",1440,a.days),("15m",15,180),("5m",5,180),("1m",1,7)):
                interval_seconds=mins*60
                last_closed_open=(now//interval_seconds)*interval_seconds-interval_seconds
                start=((last_closed_open-lookback*86400)//interval_seconds)*interval_seconds
                rows=[]
                while start<=last_closed_open:
                    # The Futures chart endpoint truncates responses at about 2,000 bars.
                    # Request 1,900 aligned candle opens and advance exactly one interval.
                    end=min(last_closed_open,start+interval_seconds*1899)
                    url="https://futures.kraken.com/api/charts/v1/trade/%s/%s?from=%d&to=%d"%(contract,tf,start,end)
                    data=get(url)
                    batch=data.get("candles",[])
                    for c in batch:
                        t=int(c["time"]); t=t*1000 if t<10**12 else t
                        rows.append([t,c.get("open"),c.get("high"),c.get("low"),c.get("close"),c.get("volume")])
                    start=end+interval_seconds
                    time.sleep(.1)
                uniq={r[0]:r for r in rows}; rows=[uniq[k] for k in sorted(uniq)]
                rel="futures/%s_%s_%s.csv.gz"%(asset["symbol"],contract,tf)
                path=out/rel; path.parent.mkdir(parents=True,exist_ok=True)
                with gzip.open(path,"wt",newline="") as f:
                    w=csv.writer(f); w.writerow(["timestamp_ms","open","high","low","close","volume"]); w.writerows(rows)
                manifest["coverage"].append({"symbol":asset["symbol"],"venue":"futures","contract":contract,
                    "timeframe":tf,"rows":len(rows),"first":rows[0][0] if rows else None,
                    "last":rows[-1][0] if rows else None,"file":rel})
        for pair in asset["spot_pairs"][:1]:
            for interval,tf in ((60,"1h"),(240,"4h"),(1440,"1d")):
                try:
                    d=get("https://api.kraken.com/0/public/OHLC?pair=%s&interval=%d"%(urllib.parse.quote(pair),interval))
                    key=next(k for k in d["result"] if k!="last")
                    rows=[[int(float(c[0])*1000),*c[1:7]] for c in d["result"][key]]
                    rel="spot/%s_%s.csv.gz"%(asset["symbol"],tf); path=out/rel; path.parent.mkdir(parents=True,exist_ok=True)
                    with gzip.open(path,"wt",newline="") as f:
                        w=csv.writer(f); w.writerow(["timestamp_ms","open","high","low","close","vwap","volume","count"]); w.writerows(rows)
                    manifest["coverage"].append({"symbol":asset["symbol"],"venue":"spot","timeframe":tf,
                        "rows":len(rows),"first":rows[0][0] if rows else None,"last":rows[-1][0] if rows else None,
                        "file":rel,"limit":"REST OHLC max 720 candles"})
                except Exception as e:
                    manifest["coverage"].append({"symbol":asset["symbol"],"venue":"spot","timeframe":tf,"rows":0,"error":str(e)})
                time.sleep(.25)
    (out/"manifest.json").write_text(json.dumps(manifest,indent=2))
    with (out/"coverage.csv").open("w",newline="") as f:
        w=csv.DictWriter(f,fieldnames=["symbol","venue","contract","timeframe","rows","first","last","file","limit","error"])
        w.writeheader(); w.writerows(manifest["coverage"])
    print("COLLECTION_COMPLETE assets=%d coverage=%d"%(len(sample),len(manifest["coverage"])),flush=True)

if __name__=="__main__": main()
