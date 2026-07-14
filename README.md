# jesse-x402 — pay-per-use data feeds for Jesse strategies

A single drop-in module that lets any [Jesse](https://jesse.trade) strategy consume
[x402](https://x402.org)-payable APIs: per-call USDC micropayments on Base (gasless for
the payer), TTL-cached, budget-capped, with honest point-in-time backtest replay.

Fourth of a series: [hummingbot-x402](https://github.com/GTCC777/hummingbot-x402) ·
[freqtrade-x402](https://github.com/GTCC777/freqtrade-x402) ·
[lean-x402](https://github.com/GTCC777/lean-x402) · jesse-x402.

**Why it's especially light here:** Jesse's core already ships `requests` *and*
`eth-account` (used for Hyperliquid signing) — the two ingredients of an x402 client.
One extra pip install and one file.

## Install

```bash
pip install "x402[evm]"          # in the Jesse env / docker image
```

Copy `x402_feed.py` into your Jesse project root. Fund a dedicated hot wallet with a few
dollars of **USDC on Base** (no ETH needed — payments are gasless
[EIP-3009](https://eips.ethereum.org/EIPS/eip-3009) authorizations) and:

```bash
export X402_PRIVATE_KEY=0x...
```

## Use

```python
from x402_feed import X402Feed

class MyStrategy(Strategy):
    def before(self):
        if 'funding' not in self.vars:
            self.vars['funding'] = X402Feed(
                url="https://cryptopulse.theaslangroupllc.com/api/funding-check?coin=ETH",
                columns={"funding_annualized_pct": "markets.0.funding_annualized_pct"},
                max_price_usdc="0.05",      # refuse any single call above this
                max_session_usdc="5.00",    # hard stop for the whole session
                ttl_seconds=3600,           # one paid call per hour, cached between
            )
        self.vars['f'] = self.vars['funding'].get()   # dict | None

    def should_long(self) -> bool:
        f = self.vars.get('f')
        return f is not None and f["funding_annualized_pct"] < 15
```

Full runnable example: [`example_strategy.py`](example_strategy.py).

## Cost model

One paid call per `ttl_seconds` expiry — **not** per candle, and shared by every route
that reads it. A 1h TTL on a $0.02 endpoint is **$0.48/day**. Two caps guard the wallet:
`max_price_usdc` refuses any single over-priced challenge; `max_session_usdc` hard-stops
the session's total spend (stale values keep serving, loudly logged). The TTL cache also
persists via Jesse's cache service, so a restarted session never re-buys within TTL.

## Honest backtests

A live paid tick cannot honestly provide history, so in backtests `get()` reads
`backtest_file` — a CSV (`iso_timestamp,<columns...>`) recorded from your own live runs
or an archive — and returns the latest row **at or before** the current candle time.
Never a future value, never a fabricated past; without a file it returns `None`.
PulseNetwork endpoints carry an `available_at` timestamp so recorded history is
lookahead-safe.

## Verified

The module's live path was verified with real settled payments: paid fetch → TTL cache
(second call spends nothing) → session-budget refusal at the cap (stale served, error
logged) → point-in-time backtest replay including "before first row = None". The payment
flow (402 challenge → offline mint → bare GET with `PAYMENT-SIGNATURE`) is the same one
verified in the three sibling bridges.

## Example endpoints

| Endpoint | Price | Columns worth extracting |
|---|---|---|
| `cryptopulse…/api/funding-check?coin=ETH` | $0.02 | annualized funding, open interest |
| `cryptopulse…/api/funding-arb-scan` | $0.05 | best cross-venue funding spread |
| `cryptopulse…/api/volatility-check?coin=BTC` | $0.02 | realized vol, NATR |
| `cryptopulse…/api/equity-marks?symbol=TSLA` | $0.03 | stock/commodity/FX mark **24/7 incl. weekends**, 24h change |
| `cryptopulse…/api/mark-quality?symbol=SKHX` | $0.03 | HIP-3 price trust score, oracle divergence |
| `cryptopulse…/api/lending-rates?token=USDC` | $0.03 | native borrow/supply APR, utilization |
| `cryptopulse…/api/event-odds?q=fed` | $0.03 | real-money FOMC / event implied odds |
| `cryptopulse…/api/whale-positions?address=0x…` | $0.03 | any wallet's net long/short skew |
| `macropulse…/api/macro/bls-series?series=cpi` | $0.02 | US CPI with computed YoY |

Full catalog (~900 endpoints, each with `/pricing.md`): https://pulse.theaslangroupllc.com
— works with **any** x402 endpoint, not just ours.

## License

Apache-2.0. Not affiliated with or endorsed by Jesse. Data feeds are inputs, not trading
advice. Operated by The Aslan Group LLC (info@theaslangroupllc.com).
