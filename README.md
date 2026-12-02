# Stocks 24h Trend Bot

[![make.fun](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400)

Staged trend bot for [make.fun's stocks-race-24h-20261202-0400](https://make.fun/bounty/stocks-race-24h-20261202-0400): trades NVDAx, QQQx, SPYx and TSLAx on 1-minute bars with $1,000 of paper money.

Strategy: 10% starter slice per asset, then three confirmed adds (close above the 30/60/120-bar-ago close), two-step take-profit (+100bps sell a third, +200bps sell half of what's left), 100bps trailing stop, one breakout re-entry per asset after a stop-out. Dev window: +$7.70 net PnL, 25 trades, 0.63% max drawdown.
