"""jesse-x402 — pay-per-use x402 data feeds inside Jesse strategies.

One drop-in module. Jesse already ships both ingredients (`requests` and `eth-account`
are core dependencies), so there is nothing else to install except the x402 SDK:

    pip install "x402[evm]"        # in the Jesse env / docker image

Usage inside a strategy (call from `before()` — Jesse strategies are synchronous and
run once per closed candle of the route's timeframe):

    from x402_feed import X402Feed

    class MyStrategy(Strategy):
        def before(self):
            if 'funding' not in self.vars:
                self.vars['funding'] = X402Feed(
                    url="https://cryptopulse.theaslangroupllc.com/api/funding-check?coin=ETH",
                    columns={"funding_annualized_pct": "markets.0.funding_annualized_pct"},
                    max_price_usdc="0.05",       # refuse any single call above this
                    max_session_usdc="5.00",     # hard stop for the whole session
                    ttl_seconds=3600,            # one paid call per hour, cached between
                )
            self.vars['funding_now'] = self.vars['funding'].get()  # dict | None

        def should_long(self) -> bool:
            f = self.vars.get('funding_now')
            return f is not None and f["funding_annualized_pct"] < 0  # shorts pay us

Cost model: one paid call per TTL expiry, NOT per candle — a 1h TTL on a $0.02 endpoint
is $0.48/day regardless of route timeframe. The TTL cache optionally persists through
Jesse's cache service, so a session restart never re-buys within TTL.

Backtesting: a live paid tick cannot honestly provide point-in-time history. Pass
`backtest_file=` (CSV rows: iso_timestamp,<columns...> recorded by your own live runs or
an archive); `get()` then returns the latest row at-or-before the current backtest candle
time — never a future value, never a fabricated past. Without a file, `get()` returns
None in backtests.

Payments are gasless EIP-3009 USDC authorizations on Base — the wallet needs a few
dollars of USDC and no ETH. Use a dedicated hot wallet.

SPDX-License-Identifier: Apache-2.0
"""
from __future__ import annotations

import csv
import json
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

import requests
from eth_account import Account
from x402 import x402ClientSync
from x402.client import PaymentRequired
from x402.http import PAYMENT_SIGNATURE_HEADER, encode_payment_signature_header
from x402.mechanisms.evm import EthAccountSigner
from x402.mechanisms.evm.exact import ExactEvmScheme

USDC_DECIMALS = 6

# Jesse is imported lazily so this module works (and is testable) outside a Jesse runtime.
def _jesse_helpers():
    try:
        import jesse.helpers as jh
        return jh
    except ImportError:
        return None


def _jesse_cache():
    try:
        from jesse.services.cache import cache
        return cache
    except ImportError:
        return None


def _log_error(msg: str) -> None:
    try:
        from jesse.services import logger
        logger.error(msg)
    except Exception:
        print(f"[x402_feed] ERROR: {msg}")


def extract_json_path(payload: Any, path: str) -> Optional[float]:
    """Dotted-path numeric extraction; None (never a silent zero) when missing."""
    node = payload
    if path:
        for part in path.split("."):
            if isinstance(node, list):
                try:
                    node = node[int(part)]
                except (ValueError, IndexError):
                    return None
            elif isinstance(node, dict):
                if part not in node:
                    return None
                node = node[part]
            else:
                return None
    if isinstance(node, bool) or not isinstance(node, (int, float, str)):
        return None
    try:
        return float(node)
    except (TypeError, ValueError):
        return None


class X402Feed:
    def __init__(self, url: str, columns: dict[str, str],
                 private_key_env: str = "X402_PRIVATE_KEY",
                 max_price_usdc: str = "0.10",
                 max_session_usdc: str = "10.00",
                 ttl_seconds: float = 3600.0,
                 timeout_seconds: float = 8.0,
                 backtest_file: str | None = None,
                 persist_cache: bool = True,
                 _force_live: bool | None = None):
        self.url = url
        self.columns = dict(columns)
        self._private_key_env = private_key_env
        self.max_price = Decimal(max_price_usdc)
        self.max_session = Decimal(max_session_usdc)
        self.ttl = ttl_seconds
        self.timeout = timeout_seconds
        self.backtest_file = backtest_file
        self.persist_cache = persist_cache
        self._force_live = _force_live

        self.spent_usdc = Decimal("0")
        self._client: Optional[x402ClientSync] = None
        self._challenge: Optional[tuple[float, PaymentRequired, Decimal]] = None
        self._last: Optional[tuple[float, dict[str, float]]] = None  # (monotonic_ts, values)
        self._backtest_rows: Optional[list[tuple[datetime, dict[str, float]]]] = None

    # ---- mode -----------------------------------------------------------------

    def _is_live(self) -> bool:
        if self._force_live is not None:
            return self._force_live
        jh = _jesse_helpers()
        if jh is None:
            return True  # standalone use outside Jesse
        return bool(jh.is_livetrading() or jh.is_paper_trading())

    # ---- payment layer (same detached-header flow as lean-x402, verified live) --

    def _get_client(self) -> x402ClientSync:
        if self._client is None:
            import os
            key = os.environ.get(self._private_key_env)
            if not key:
                raise ValueError(f"missing environment variable {self._private_key_env} "
                                 "(wallet holding USDC on Base — no ETH needed)")
            cap_atomic = int(self.max_price * (10 ** USDC_DECIMALS))

            def _cap_policy(version, accepts):
                allowed = [a for a in accepts
                           if int(getattr(a, "amount", None) or getattr(a, "max_amount_required", 0) or 0) <= cap_atomic]
                if not allowed:
                    raise ValueError(f"x402 challenge exceeds max_price_usdc={self.max_price}")
                return allowed

            client = x402ClientSync()
            client.register_policy(_cap_policy)
            client.register("eip155:*", ExactEvmScheme(EthAccountSigner(Account.from_key(key))))
            self._client = client
        return self._client

    def _fresh_challenge(self) -> tuple[PaymentRequired, Decimal]:
        if self._challenge and time.monotonic() - self._challenge[0] < 3600:
            return self._challenge[1], self._challenge[2]
        resp = requests.get(self.url, timeout=self.timeout)
        if resp.status_code != 402:
            raise RuntimeError(f"expected 402 challenge, got HTTP {resp.status_code}")
        pr = PaymentRequired.model_validate(resp.json())
        amounts = [int(getattr(a, "amount", None) or getattr(a, "max_amount_required", 0) or 0)
                   for a in pr.accepts]
        price = Decimal(min(a for a in amounts if a > 0)) / (10 ** USDC_DECIMALS)
        self._challenge = (time.monotonic(), pr, price)
        return pr, price

    def _paid_fetch(self) -> dict[str, float]:
        pr, price = self._fresh_challenge()
        if self.spent_usdc + price > self.max_session:
            raise RuntimeError(f"session budget exhausted: spent {self.spent_usdc} + {price} "
                               f"> max_session_usdc={self.max_session}")
        payload = self._get_client().create_payment_payload(pr)
        header = encode_payment_signature_header(payload)
        resp = requests.get(self.url, headers={PAYMENT_SIGNATURE_HEADER: header},
                            timeout=self.timeout)
        if resp.status_code != 200:
            raise RuntimeError(f"paid fetch failed: HTTP {resp.status_code}: {resp.text[:150]}")
        self.spent_usdc += price
        data = json.loads(resp.text)
        values: dict[str, float] = {}
        for column, path in self.columns.items():
            v = extract_json_path(data, path)
            if v is not None:
                values[column] = v
        if not values:
            raise RuntimeError(f"no configured json paths resolved in response from {self.url}")
        return values

    # ---- public ----------------------------------------------------------------

    def get(self, backtest_time: Optional[datetime] = None) -> Optional[dict[str, float]]:
        """Live/paper: TTL-cached paid fetch (stale values survive a failed poll — a gap is
        visible, a fabricated zero is not). Backtest: point-in-time row from backtest_file.
        Returns a dict of column values, or None when nothing honest is available."""
        if not self._is_live():
            return self._backtest_get(backtest_time)

        now = time.monotonic()
        if self._last and now - self._last[0] < self.ttl:
            return dict(self._last[1])

        # persistent-cache layer: a restarted session must not re-buy within TTL
        cache_key = f"x402_feed:{self.url}"
        if self._last is None and self.persist_cache:
            c = _jesse_cache()
            if c is not None:
                stored = c.get_value(cache_key)
                if stored:
                    age = time.time() - stored["wall_ts"]
                    if age < self.ttl:
                        self._last = (now - age, stored["values"])
                        return dict(stored["values"])

        try:
            values = self._paid_fetch()
            self._last = (now, values)
            if self.persist_cache:
                c = _jesse_cache()
                if c is not None:
                    c.set_value(cache_key, {"wall_ts": time.time(), "values": values},
                                expire_seconds=int(self.ttl))
            return dict(values)
        except Exception as exc:
            _log_error(f"x402_feed poll failed for {self.url}: {exc}")
            return dict(self._last[1]) if self._last else None

    def _backtest_get(self, backtest_time: Optional[datetime]) -> Optional[dict[str, float]]:
        if not self.backtest_file:
            return None
        if self._backtest_rows is None:
            rows: list[tuple[datetime, dict[str, float]]] = []
            with open(self.backtest_file, newline="") as fh:
                for row in csv.reader(fh):
                    if not row or row[0].startswith("#"):
                        continue
                    ts = datetime.fromisoformat(row[0])
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    vals = {c: float(row[i]) for i, c in enumerate(self.columns, start=1)}
                    rows.append((ts, vals))
            rows.sort(key=lambda r: r[0])
            self._backtest_rows = rows
        if backtest_time is None:
            jh = _jesse_helpers()
            if jh is None:
                return None
            backtest_time = datetime.fromtimestamp(jh.now_to_timestamp() / 1000, tz=timezone.utc)
        elif backtest_time.tzinfo is None:
            backtest_time = backtest_time.replace(tzinfo=timezone.utc)
        # latest row at-or-before the candle time — never a future value
        candidate = None
        for ts, vals in self._backtest_rows:
            if ts <= backtest_time:
                candidate = vals
            else:
                break
        return dict(candidate) if candidate else None
