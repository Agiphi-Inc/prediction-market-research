# Prediction Market Research

*An Agiphi Research project. Agiphi builds and verifies infrastructure where money moves.*

A small research harness for short-dated prediction markets. It downloads public history for one series of markets and asks one question of a trading rule:

> When the rule buys a side, how often does that side win at settlement, compared with the price paid plus fees?

It uses public, unauthenticated market data only. There is no trading code, no account access and no API keys.

Maintained by Agiphi, Inc. Author: Precious O. Agi.

## What it does

- **`pmresearch.download`:** for one series (for example Kalshi's `KXBTC15M`, 15-minute BTC markets), it downloads every settled market with its strike and result and its 1-minute bid/ask candles, plus 1-minute candles of the underlying from Coinbase. Everything is stored in SQLite and the download can be resumed.
- **`pmresearch.report`:** runs three checks.
  1. **Calibration:** buy the favourite at the ask in each 5-cent price bucket and compare the settlement win rate with the price paid.
  2. **A rule:** one trade per market, the first minute in the entry window where the rule's side has its ask inside the band, held to settlement. It is scored three ways:
     - as a **taker**: buy at the ask and pay the fee 0.07 × P × (1 − P);
     - as a **resting bid**: post at the side's bid for N minutes under two fill models, *through* (pessimistic: the price traded below the bid) and *touch* (optimistic: the price only reached the bid). The truth lies between them.
  3. **Brier score:** the market's own price against a simple realised-volatility model of P(YES).

Every result is shown as cents per contract with a 95% interval, and for three chronological thirds of the data.

## The testing bar

A rule counts as an **EDGE** only if:

1. the whole 95% interval is above zero, **and**
2. all three chronological thirds are positive.

Other rules:

- **Score by settlement, never by exit win rate.** A strategy that wins 80% of exits can still lose money, because small wins and large losses don't net out.
- **Choose on one period, score on another.** Settings tuned on the same markets they are scored on will look profitable and fail on new data.
- **Count what you searched.** If you test 48 cells, the best one will look good by chance.

## How to run

Python 3.11 or later, standard library only.

```bash
python -m pmresearch.download data/kxbtc15m.db --days 60
python -m pmresearch.report data/kxbtc15m.db
```

The default rule is the one in the example below: the favourite at $0.70–0.75, entered in minutes 2–10, when the underlying moved its way in the last minute. To try others:

```bash
python -m pmresearch.report data/kxbtc15m.db --rule favourite --band 0.60 0.65
python -m pmresearch.report data/kxbtc15m.db --rule against-momentum --minutes 3 8 --wait 2
python -m pmresearch.download data/kxeth15m.db --days 60 --series KXETH15M --product ETH-USD
```

Rules available: `favourite`, `underdog`, `with-momentum`, `against-momentum`. Add your own in `pmresearch/rules.py`.

Tests (no network): `python -m unittest discover -s tests -t .`

## Example: a momentum rule that failed

Data: 6,640 settled `KXBTC15M` markets, 2026-09-07 to 2026-11-15. The rule: buy the favourite at the ask, held to settlement.

| Rule | Trades | Side won | Price paid | Cents per contract |
|---|---|---|---|---|
| Favourite at $0.70–0.75 | 4,406 | 72.6% | 72.4% | −1.15 ± 1.32 |
| …and BTC moved its way in the last minute | 3,688 | 73.2% | 72.4% | −0.57 ± 1.43 |
| …and BTC moved against it | 1,958 | 71.7% | 72.5% | −2.20 ± 2.00 |

What the data showed:

- The market was calibrated to within about half a point in every price bucket from $0.50 to $0.90.
- Momentum added about 0.6 points of win rate, less than half the taker fee.
- The market price predicted settlement better than every volatility window tested (Brier 0.1573 against 0.1598 for the best model).
- The same rule on ETH, SOL and XRP (about 6,400 markets each) had no taker edge either.
- Exits made it worse. Stops, take-profits and quick scalps all lost more than holding, and the more a style traded, the more it lost.

The live record of the same rule agreed with the replay, and the strategy was retired.

## Limitations

- Prices are 1-minute candle closes. Anything that happens inside a minute is invisible, and a live engine that reacts every second can get very different fills from a per-minute backtest. Check live fills against the backtest before trusting it.
- The two fill models bracket the truth for resting orders; neither is exact. Queue position is unknown.
- The maker fee defaults to zero (`--maker-fee-rate`). Check the venue's current fee schedule.
- One series per database; the spot table must cover the same period.

## Disclaimer

This is research code, for education only. It is not investment advice and it does not trade. Past results do not predict future results. Prediction markets and derivatives can lose money quickly; check the rules that apply where you live before trading.

## License

MIT
