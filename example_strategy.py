# Example Jesse strategy using a paid x402 data feed as a funding-regime filter.
# Put x402_feed.py in your Jesse project root; pip install "x402[evm]" in the Jesse env
# (requests and eth-account are already Jesse core dependencies); export X402_PRIVATE_KEY.
#
# Cost: one paid call per ttl_seconds regardless of timeframe — 1h TTL on a $0.02
# endpoint is $0.48/day, shared by every route that reads self.vars.
#
# SPDX-License-Identifier: Apache-2.0
from jesse.strategies import Strategy
import jesse.indicators as ta

from x402_feed import X402Feed


class FundingRegimeExample(Strategy):
    """Long-only trend entries, but only while perp funding is not punishing longs.

    The paid feed answers one question the candles can't: "who is paying whom to hold
    this position right now, across venues?" — a regime filter, not a signal.
    """

    def before(self):
        if 'funding_feed' not in self.vars:
            self.vars['funding_feed'] = X402Feed(
                url="https://cryptopulse.theaslangroupllc.com/api/funding-check?coin=ETH",
                columns={"funding_annualized_pct": "markets.0.funding_annualized_pct",
                         "oi_usd": "markets.0.open_interest_usd"},
                max_price_usdc="0.05",
                max_session_usdc="5.00",
                ttl_seconds=3600,
                backtest_file="storage/x402/eth-funding-history.csv",  # optional, see README
            )
        self.vars['funding'] = self.vars['funding_feed'].get()

    def should_long(self) -> bool:
        f = self.vars.get('funding')
        if f is None:
            return False  # no data, no trade — never trade blind on a missing feed
        funding_ok = f["funding_annualized_pct"] < 15  # longs not paying >15%/yr to hold
        trend_ok = self.price > ta.ema(self.candles, 50)
        return funding_ok and trend_ok

    def should_short(self) -> bool:
        return False

    def go_long(self):
        qty = self.position_size_to_qty(self.balance * 0.1)
        self.buy = qty, self.price

    def should_cancel_entry(self) -> bool:
        return True

    def position_size_to_qty(self, size_usd):
        return size_usd / self.price
