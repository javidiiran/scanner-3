# Scanner 3 — Next Phase Execution Plan

Status: active empirical research. Initial data collection and first-pass historical experiments have been executed; extended data and final candidate replay remain in progress. No production signal code changed.

## Verified repository state (2026-12-10)

- Production branch: `main`, HEAD `9c9dcc1d316565c07d74d62b82665ecaf598eb52`.
- Research branch: `research/50-asset-start-study`.
- The production tree includes the full-market Spot + Futures scanner, unified signal engine, continuous runner, validation workflow, and six-symbol backtest.
- The research branch contains the study protocol and code audit. The README on this branch has been corrected to describe the actual current implementation and its limitations.
- Keep `main` unchanged until the research candidate passes replay, out-of-sample, and shadow validation.

## Latest baseline workflow evidence

GitHub Actions run: https://github.com/javidiiran/scanner-3/actions/runs/48490912879

- Run number: 50; commit: `9c9dcc1d316565c07d74d62b82665ecaf598eb52`.
- Job and self-tests completed successfully.
- Artifact: `scanner3-backtest-48490912879` (JSON, CSV, Markdown); artifact expires 2027-01-09.
- Requested evaluation window: 2026-11-09 06:50 UTC to 2026-12-09 06:50 UTC.
- Fixed sample: WLFI, STRK, ENA, LDO, WIF, ZRO; Kraken Futures only.
- Each symbol reported 20,142 1m, 4,428 5m, 1,999 15m, 1,243 1h, and 95 1d candles. These counts do not constitute a complete 30-day lower-timeframe series.
- Combined engine: 6 signals, 6 resolved, 1 win, 5 losses, 16.67% win rate, mean realized result -0.5833R.
- The legacy engine_1 / engine_2 subtotals are zero because the result label is ENGINE_ALL_MARKETS while the report still groups by old labels. Do not interpret those subtotals as engine performance.
- Reported average MFE +5.8677R and MAE -10.4998R are not trade-lifetime metrics: the implementation evaluates the full forward horizon after the simulated exit. They must not be used for entry/exit decisions.
- Independent SMC-only sample: 221 events, 95 wins, 126 losses, 42.99% hit rate, gross mean +0.0747R before transaction costs. This is not sufficient evidence of a tradable edge.
- Fees, spread, and slippage are absent from this baseline.

## Work order — execute in this order

### Phase A — reproducible sample and coverage

1. Freeze a dated market-cap ranking snapshot and random seed.
2. Select at least 50 assets stratified across rank, volatility, liquidity, and venue availability.
3. Save a manifest with canonical asset, rank, stratum, Kraken Spot pair, Kraken Futures contract, inclusion status, and explicit exclusion reason.
4. Never count the same coin on two venues as two independent assets. Preserve venue-level observations separately.
5. Produce a candle-coverage matrix per asset × venue × timeframe: first timestamp, last timestamp, expected bars, received bars, duplicate count, missing intervals, and source.
6. Mark unavailable lower-timeframe Spot history as missing. Do not silently substitute Futures or another exchange. Cross-venue data, if used, must be separately tagged.
7. Do not start performance evaluation until coverage is sufficient and data integrity checks pass.

### Phase B — causal trend-event catalogue

For both BUY and SELL, label independently:
- pre-expansion compression / accumulation or distribution;
- earliest detectable impulse;
- 1h trend-start candidate and confirmation;
- 4h trend-start candidate with 1d context;
- first pullback after start;
- later pullbacks and second-wave continuation before the next 1h MACD cross;
- failure, reversal, and exhaustion.

Every label must have an as-of timestamp and must use only candles available at that time. Overlapping moves must be clustered so one trend is not counted as many independent wins.

### Phase C — entry-family experiments

Run independent and combined comparisons:
1. Pre-1h-cross early impulse.
2. 1h MACD cross + 15m SMC/OB break.
3. OB formed before the 1h cross but broken after it.
4. First controlled pullback / retest after start.
5. 15m MACD line slope/turn and histogram acceleration between hourly crosses.
6. 5m SQZMOM peak/trough transition as a timing feature, not an assumed mandatory gate.
7. 1m confirmation as optional refinement; quantify delay and missed-trend cost.
8. 4h start with 1d context.
9. ADX rising versus absolute ADX; ER and volume/volatility features.
10. Wick-only OB penetration versus candle close-through and structural invalidation.

New features to test include relative-volume percentile, volume impulse, OBV/CMF/MFI, candle body/range and close-location value, wick imbalance, ATR percentile and expansion, Bollinger/Keltner squeeze, Donchian distance, ROC acceleration, MACD histogram slope/curvature, normalized moving-average slope, BOS/CHoCH and sweep/reclaim quality, BTC-relative strength and residual return. Futures-only OI/funding/basis/liquidation features require actual historical records; otherwise null.

### Phase D — correct execution and evaluation

- Use realistic next-bar or limit/retest fills without look-ahead.
- Calculate trade MFE/MAE only until the actual exit; separately calculate event-level MFE/MAE over a fixed event horizon.
- Include fees, spread, and slippage; report sensitivity under conservative and normal assumptions.
- Resolve same-bar stop/target ambiguity conservatively.
- Report net expectancy, median R, profit factor, drawdown, time in trade, early-capture rate, false-start rate, missed-trend rate, and delay from earliest detectable start.
- Break down BUY/SELL, Spot/Futures, 1h/4h, BTC-aligned/opposed, and asset strata.
- Split by both time and asset; keep related events from the same asset/time cluster in one split.
- Use bootstrap confidence intervals and minimum-sample warnings. No threshold tuning on the untouched test set.

### Phase E — decision and promotion

Each hypothesis is marked ACCEPT, REJECT, MODIFY, or INCONCLUSIVE with event count, out-of-sample effect, uncertainty, and costs.
A candidate is not promoted because it raises win rate alone. It must improve net expectancy/risk-adjusted quality while retaining early trend capture and not sharply increasing missed moves.
Only after deterministic replay, untouched out-of-sample testing, and live shadow validation may a production patch be proposed.

## Current blockers (updated after first artifact inspection)

- Spot 1m/5m/15m history is not present in the frozen artifact; the 95 Spot instruments currently have 1h/4h/1d only.
- The full production engine replay is constrained to the last two matured days because Futures 1m history is only three days.
- The current production engine has no separate 4h trend-start route.
- The first event catalogue uses volatility barriers; event persistence, trend quality, first-pullback timing and continuation labels still need a separate causal catalogue.
- Exact-engine replay and entry-family comparisons are not yet complete.
- Cost-adjusted out-of-sample performance has not yet been established.

## Explicit non-goals

- Do not change Scanner 7.97.
- Do not add a basket or rank-based restriction to live Scanner 3.
- Do not change production thresholds based on the six-symbol baseline.
- Do not claim the 50-asset study is complete until its data manifest, coverage report, event catalogue, ablations, and out-of-sample artifacts exist and have been inspected.


## Data collection implementation

- Added `research/collect_research_data.py` and isolated workflow `.github/workflows/scanner3-research-data.yml`.
- Baseline is 100 assets, selected from rank bands 1–50, 51–150, 151–300, and 301–500; BTC is forced into the sample.
- The collector writes a frozen manifest and separate Spot/Futures OHLC files. Futures coverage requests 180d 1h/4h/1d, 30d 15m, 14d 5m, and 3d 1m. Spot REST coverage is recorded separately and capped by Kraken's 720-candle OHLC limit.
- A draft research PR exists only to validate this isolated research workflow; it is not approved for merge. Production main remains unchanged.
- Initial collector attempts exposed a variable-scope bug before data collection. The failure was confirmed from Actions logs and corrected. Do not count those failed attempts as data or results.
- Corrected collector run 48494683193 completed successfully. Its artifact was downloaded and inspected: 100 assets, 95 Spot assets, 51 Futures contracts, 591 coverage rows, no empty files and no data-integrity flags in the initial audit.
- Detailed coverage and first-pass findings are in research/FIRST_PASS_RESULTS.md.
- Added research/replay_100_engine.py and an isolated replay workflow. The workflow downloads the frozen artifact and invokes the exact current _engine_one production engine using historical candles; it also corrects trade-lifetime MFE/MAE and reports 5/10/20 bps cost sensitivity.


## Updated execution state — 2026-12-10

- The frozen artifact was produced from collector commit 9742f3e53e67a7e3e3e73a3662adc832bc6dc4b7. The current research branch retains the same collector source blob, so the data-to-collector lineage is verified.
- First-pass event labels use symmetric ±3 ATR (1h, 48-bar horizon) and ±4 ATR (4h, 42-bar horizon) barriers. The catalogue contains 9,699 1h and 3,679 4h clustered directional candidates; these are research labels, not confirmed tradable trends.
- The first three staggered offset folds are kept separate because their forward windows overlap across folds. Do not pool the folds as independent observations.
- Initial feature probes show weak and fold-sensitive out-of-sample classification. The newly tested OBV/CMF/MFI, sweep/reclaim, divergence and volatility-expansion features have not yet demonstrated robust incremental value. No signal filter is accepted.
- The exact production-engine replay is currently being run on the 51 Futures contracts over the last two matured days. Its result must be inspected before entry rules are changed.
- Production main and Scanner 7.97 remain unchanged. The research PR remains Draft and must not be merged automatically.


## Current verified execution status — 2026-12-10

### Frozen data and coverage
- Original frozen 100-asset artifact: workflow run [48494683193](https://github.com/javidiiran/scanner-3/actions/runs/48494683193), artifact ID 16377447163.
- Original manifest covers 100 distinct assets, 95 Spot pair mappings, and 51 Futures contracts. Market mappings are reused exactly; the extended collection does not reselect or silently replace assets.
- Separate Spot entry supplement: workflow run [48506551792](https://github.com/javidiiran/scanner-3/actions/runs/48506551792), artifact ID 16384700876. It successfully collected 95 Spot pairs × 5m/15m (190 series, about 721 candles per series). Five sample assets have no Spot pair.
- The Spot supplement's initial replay exposed a timestamp-column mismatch (\`time\` versus \`timestamp_ms\`); the loader has been corrected to accept both. Do not rely on the first merged Spot entry replay.
- Extended Futures collection is in progress using the same frozen manifest: 1m 7d, 5m 30d, 15m 90d, and 1h/4h/1d 180d. The workflow reuses frozen pair/contract mappings to avoid transient market-listing API failures.
- Kraken Spot REST remains limited to the latest 720 candles per interval. Spot 5m/15m currently covers only about 2.5/7.5 days. The official multi-part OHLCVT archive is documented in \`DATA_SOURCE_CONSTRAINTS.md\` but has not been ingested.

### Completed first-pass experiments
- Mature cross catalogue: 7,076 1h and 3,214 4h mature Impulse MACD transitions across the frozen Spot/Futures sample.
- Five-fold held-out asset/time tests found that requiring both the asset's daily Impulse direction and BTC's daily Impulse direction to match the candidate direction improved total cross precision in all five folds. This is a context feature, not yet a universal hard gate; the sample is regime-skewed.
- Other tested features (EMA slope, MACD histogram acceleration, 3-bar ROC, BTC-relative ROC, close location, range expansion, volume ratio, ADX/ER) did not show a similarly consistent OOS improvement.
- The current exact unified 1h engine's first two-day replay produced 14 signals (6 wins, 8 losses), gross mean +0.071R and net mean -0.417R at 10 bps. BUY and SELL results were asymmetric; the SELL path was weak. This is too small for a production conclusion.
- Preliminary 4h entry candidate: 4h cross + asset daily alignment + 5m SQZMOM + 15m Impulse alignment. On 20 liquid-subset entries it produced 15 wins and +0.435R net/trade at 10 bps with a 1 ATR stop; a 1.5 ATR stop remained positive at 20 bps (+0.039R). This is only a 14-day exploratory sample and has not passed independent validation.
- Mandatory SMC fresh-break/retest entry gates were late and weak in the first sample. SMC is now being tested as optional confluence/stop-location context rather than a mandatory late trigger.
- Research details and all limitations are in \`FIRST_PASS_RESULTS.md\`.


- Venue-separated OOS replay confirms the dual asset+BTC daily context improves 1h and 4h cross precision in all five held-out folds for both Spot and Futures. Full fold values are in `FIRST_PASS_RESULTS.md`.
- The corrected entry-time replay shows the preliminary 4h Futures entry edge is almost entirely SELL (19 SELL, 1 BUY among 20 daily-aligned entries); 1h entry families remain weak after realistic costs. Treat the 4h route as SELL-only research until extended data says otherwise.
- The merged initial artifact plus Spot supplement passed a strict audit: 781 series, 100 frozen assets, zero critical issues and no irregular timestamp gaps. The initial Futures lower-timeframe coverage is still only 3 days of 1m and 14 days of 5m.


- Extended frozen-data collection completed successfully: run [48505996897](https://github.com/javidiiran/scanner-3/actions/runs/48505996897), artifact ID `16385068385` (latest successful duplicate collection; same frozen sample and row coverage) (about 20.9 MB). It retains the same 100 assets, 51 Futures contracts, and 95 Spot pairs. Futures coverage is exactly 180d of 1h/4h/1d, 90d of 15m, 30d of 5m, and 7d of 1m (10,080 1m bars, 8,640 5m bars, 8,640 15m bars per contract). The Spot 5m/15m supplement remains a separate artifact.
- Entry and exact-engine workflows now default to the extended artifact; the exact-engine workflow defaults to a six-matured-day replay. The merged extended-data audit has passed with zero critical issues. The extended entry replay is complete; the exact-engine six-day replay and additional causal entry-feature experiments are the current validation gate.


- The extended entry replay is complete (workflow run [48509540758](https://github.com/javidiiran/scanner-3/actions/runs/48509540758), artifact ID `16385516123`). It covers 10,308 mature 1h/4h cross events. The dual asset+BTC daily context remains robust across venue-separated OOS folds, but none of the tested entry methods produced a stable positive result after costs. The earlier 14-day 4h SELL edge failed to replicate on 30-day 5m Futures history and is withdrawn. See sections 16–19 in `FIRST_PASS_RESULTS.md`.
- Current decision: no entry rule is ready for production. Continue discovery of causal first-pullback/structure/volume entry families and validate on a genuinely untouched time window. The exact unified engine's six-day replay is complete: 85 signals, -0.131R average net at 10 bps; 117 deduplicated 1m-pending candidates averaged -0.0066R net at 10 bps and were delayed 46 minutes on average. Details are in section 20 of FIRST_PASS_RESULTS.md.


- The latest causal entry-feature replay (workflow run [48510418096](https://github.com/javidiiran/scanner-3/actions/runs/48510418096), artifact ID `16386141321`) tested relative volume, close location, EMA slope, MACD histogram acceleration, Impulse alignment, range expansion, and BTC-relative 5m ROC. A few subsets improved the 10 bps result slightly, but every tested subset remained negative at 20 bps. The next run adds held-out asset/time folds for the most promising filters; none is accepted yet.


- The first held-out asset/time diagnostics for entry-feature filters are complete (run [48510980499](https://github.com/javidiiran/scanner-3/actions/runs/48510980499), artifact ID `16386995613`). The most promising 1h filters had only 15–31 test entries across five folds; 4h filters had about 10. Results were mixed and not resilient to 20 bps costs. No filter passes.

### Immediate next actions
1. Complete the exact unified-engine six-day replay and analyze rejection reasons, confirmed signals, and counterfactual 5m entries held at the 1m confirmation gate.
2. Run causal entry-time filters on the extended sample: relative volume, candle close location/body/range, 5m EMA slope, MACD histogram acceleration, 5m/15m Impulse alignment, and BTC-relative 5m ROC. Report BUY/SELL and Spot/Futures separately, with held-out asset/time folds and 5/10/20 bps cost sensitivity.
3. Expand first-pullback and market-structure entry families (sweep/reclaim, higher-low/lower-high, OB retest, displacement and reclaim) using only information available at the entry timestamp.
4. Only if an entry family survives OOS and costs, assemble the research-only unified candidate with the three routes: 1h trend start, 1h continuation/re-entry, and 4h start with daily context.
5. Replay the locked candidate on the same frozen 100 assets; compare missed/late/false starts and entry quality against historical events, correct it, and rerun. No production merge before robust validation and shadow testing.
