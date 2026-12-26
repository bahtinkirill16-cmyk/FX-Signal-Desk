# Backtest Expert — BTC quality audit (research only)

The FX Signal Desk audit is adapted from [TraderMonty Backtest Expert](https://github.com/tradermonty/claude-trading-skills/tree/main/skills/backtest-expert). It does not import or execute the third-party project and is not its evaluator. The audit is independent of scan, Groq and Telegram. It does not change current signal behavior.

Run:
```bash
python -m fxbot.backtest_expert --days 180 --out quality-audit
```

The GitHub workflow **quality-audit** runs manually or on Sunday at 06:15 UTC. The artifact includes the complete simulated trade ledger and machine-readable audit with data digest. Failure to obtain contiguous completed Binance M15 data fails the run; it never creates substitute prices. An offline CSV can be supplied for replay; the provider of a local CSV is not independently authenticated.

## What gets tested

Two retrospective candidate variants: first-hour sweep/reclaim followed by displacement with relative M15 volume >=1.5 times the median of the previous twelve bars; with or without the directional H1/H4 filter. Tokyo, Sydney, London and New York are DST-aware local session windows. Short (4h) and medium (72h) horizons, two target ladders (1/1.5/2/3R and 1/2/3/4R), 25% at each target. Medium stop uses the closed H1 structure. Candidates and higher timeframes only use bars closed by the decision. Entry is next M15 open. Each experiment holds at most one simulated position. Stops are conservative and use adverse opening gaps, with original initial stop held after partial exits. Timeout closes the remaining position at the last observed close. Long and synthetic short paths are simulated on spot prices; funding, borrowing and actual broker costs are unknown.

The base assumptions are 10 bps fee and 2 bps slippage each side; stress doubles both. These are illustrative, not verified account fees. Results include expectancy, profit factor, maximum R drawdown, targets reached, and cost-adjusted results. They are not percentages of account equity.

## Research gates

Chronological development/evaluation split is 70/30; no position extends beyond its partition. Since these variants and history were already explored, this is **not a genuinely unseen holdout**. No selection of a winning strategy based on this report is allowed: all eight comparisons are reported. Fewer than 30 trades in either partition is insufficient; nonpositive expectancy in normal or stressed comparison means reject or refine. Even positive metrics are a candidate for prospective paper review only, not a probability estimate or live-trading permission. Extend the historical regimes and use future paper observations before judging deployment.

The primary four-asset FX scanner remains unchanged. This first implementation audits BTCUSDT only because it has a directly available exchange feed; adding FX/indices requires verified appropriate data, closing clocks, and realistic instrument-specific costs. The module does not claim to implement the user's complete Storyline methodology.
