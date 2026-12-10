"""Coingecko on-chain client: pro API with a key, keyless GeckoTerminal fallback.

Key mode:  https://pro-api.coingecko.com/api/v3/onchain   header x-cg-pro-api-key
No key:    https://api.geckoterminal.com/api/v2           no header

The key is read once from COINGECKO_PRO_KEY and is never logged, echoed, put in an
error message, or written to any output file.

Shapes confirmed by live calls (keyless) on 2026-12-05:
- ohlcv_list rows are [unix_seconds, open, high, low, close, volume_usd], newest first,
  at most 1000 per call. Minutes with no trades are simply absent (gaps are normal).
- minute aggregate must be 1, 5 or 15 (anything else is HTTP 400); hour 1, 4, 12; day 1.
- A pool's reserve_in_usd can be null.
- Keyless rate limit is tight: HTTP 429 with Retry-After: 0 after a few quick calls.
- /rwas/list is not on the keyless API (404). On pro it lives on the main API root, not
  under /onchain (confirmed 2026-12-05 with a key): a list of {id, symbol, name, asset_type},
  asset_type one of stock, etf, commodity. It carries no contract or Solana address.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone

PRO_ROOT = "https://pro-api.coingecko.com/api/v3"
PRO_BASE = PRO_ROOT + "/onchain"
FREE_BASE = "https://api.geckoterminal.com/api/v2"
NETWORK = "solana"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"

ALLOWED_AGGREGATES = {"minute": {1, 5, 15}, "hour": {1, 4, 12}, "day": {1}}
STEP_SECONDS = {"minute": 60, "hour": 3600, "day": 86400}
MAX_LIMIT = 1000
# How many bars back one OHLCV answer reaches from before_timestamp, measured live on MU pools
# 2026-12-07. 4h, 12h and day are lower bounds: all of MU's history (about 132 days) fit in one
# answer. bars_between steps back REACH_SAFETY of this after a short or empty page.
REACH_BARS = {("minute", 1): 15400, ("minute", 5): 3879, ("minute", 15): 1960,
              ("hour", 1): 1360, ("hour", 4): 791, ("hour", 12): 264, ("day", 1): 132}
REACH_SAFETY = 0.9
POOLS = 3      # the busiest USDC pools merged per bar
THIN = 0.10    # a pool bar this far from the bar's reference price is a thin print


class CoingeckoError(Exception):
    """Request failed. Message holds the status and path only: never the key or headers."""

    def __init__(self, status: int | None, path: str, detail: str = ""):
        self.status = status
        self.path = path
        super().__init__(f"Coingecko {status or 'network error'} on {path}" + (f": {detail}" if detail else ""))


@dataclass(frozen=True)
class Bar:
    ts: int  # bar open, unix seconds UTC
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class Pool:
    address: str
    name: str
    dex: str
    base_mint: str
    quote_mint: str
    reserve_usd: float  # 0.0 when the API gives null
    created_at: str
    volume_24h: float = 0.0  # USD traded in the last 24 hours; how playback ranks "busiest"


def _rel(rel: dict, key: str) -> str:
    # Relationship ids look like "solana_<address>"; a missing one is "".
    return str(((rel.get(key) or {}).get("data") or {}).get("id") or "").removeprefix(f"{NETWORK}_")


def _seg(x) -> str:
    """One path segment: a caller's mint or pool address, quoted so it cannot change the path."""
    return urllib.parse.quote(str(x or ""), safe="")


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def parse_pools(payload: dict) -> list[Pool]:
    """One Pool per row the API describes well enough to use. A row with no address, or a
    missing attributes or relationships block, is skipped rather than raised on: the API has
    answered with such rows, and one odd pool must not stop the others."""
    pools = []
    for p in (payload or {}).get("data") or []:
        if not isinstance(p, dict):
            continue
        a, r = p.get("attributes") or {}, p.get("relationships") or {}
        address = str(a.get("address") or str(p.get("id") or "").removeprefix(f"{NETWORK}_") or "")
        if not address:
            continue
        pools.append(Pool(
            address=address,
            name=str(a.get("name") or ""),
            dex=_rel(r, "dex"),
            base_mint=_rel(r, "base_token"),
            quote_mint=_rel(r, "quote_token"),
            reserve_usd=_num(a.get("reserve_in_usd")),
            created_at=a.get("pool_created_at") or "",
            volume_24h=_num((a.get("volume_usd") or {}).get("h24")),
        ))
    return pools


def parse_bars(payload: dict) -> list[Bar]:
    """Oldest first, one bar per timestamp. An answer that is not a list of bars is a
    CoingeckoError, not a KeyError deep in the parse."""
    rows = (((payload or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list")
    if not isinstance(rows, list):
        raise CoingeckoError(None, "ohlcv", "the answer is not a list of bars")
    by_ts = {}
    for r in rows:
        try:
            if len(r) < 6:
                raise TypeError
            b = Bar(int(r[0]), *(float(x) for x in r[1:6]))
        except (TypeError, ValueError):
            raise CoingeckoError(None, "ohlcv", "a bar row is not six numbers") from None
        by_ts[b.ts] = b
    return [by_ts[t] for t in sorted(by_ts)]


def parse_search(payload: dict) -> list[dict]:
    """A /search/pools answer (with include=base_token) as
    [{mint, symbol, name, pools: [{pool, name, dex, reserve_usd}]}], pools by reserve, most first.
    A token that is only ever the quote side of the pools found is not listed; neither is a
    pool on another network. reserve_usd is None when the API gives none."""
    toks: dict[str, dict] = {}
    for t in (payload or {}).get("included") or []:
        if not isinstance(t, dict):
            continue
        a = t.get("attributes") or {}
        m = str(a.get("address") or str(t.get("id") or "").removeprefix(f"{NETWORK}_"))
        if m:
            toks[m] = {"mint": m, "symbol": a.get("symbol"), "name": a.get("name"), "pools": []}
    for p in (payload or {}).get("data") or []:
        if not isinstance(p, dict) or not str(p.get("id") or "").startswith(f"{NETWORK}_"):
            continue
        a, r = p.get("attributes") or {}, p.get("relationships") or {}
        m = _rel(r, "base_token")
        pool = str(a.get("address") or str(p.get("id")).removeprefix(f"{NETWORK}_"))
        if m not in toks or not pool:
            continue
        money = a.get("reserve_in_usd")
        toks[m]["pools"].append({"pool": pool, "name": a.get("name"), "dex": _rel(r, "dex"),
                                 "reserve_usd": _num(money) if money is not None else None})
    out = [t for t in toks.values() if t["pools"]]
    for t in out:
        t["pools"].sort(key=lambda p: -(p["reserve_usd"] or 0))
    return out


# --- merging pools ------------------------------------------------------------------------

def merge_pools(per_pool: list[list[Bar]], keep=()) -> tuple[list[Bar], list[dict]]:
    """One bar per timestamp from several pools' bars, plus the thin prints left out.

    Per bar: low the lowest, high the highest, open and close weighted by each pool's dollar
    volume (a plain mean when there is none), volume the sum.

    Thin prints: a pool bar more than THIN from the bar's reference price is left out of that
    bar (it happened, but it was one pool's price, not the market's). The reference is the median
    close when three or more pools traded; with two, the last merged close before; with one, there
    is no call. A bar where every pool is off keeps them all. Bars whose timestamp is in `keep`
    (the bars holding the fills) are never trimmed. A pool's next bar opens at its thin print;
    that echo stays in, with its open moved to its own close.
    """
    keep = set(keep)
    by_ts: dict[int, list[tuple[int, Bar]]] = {}
    for i, bars in enumerate(per_pool):
        for b in bars:
            by_ts.setdefault(b.ts, []).append((i, b))
    out: list[Bar] = []
    thin: list[dict] = []
    last: float | None = None          # merged close of the bar before, clean pools only
    printed: dict[int, float | None] = {}  # pool -> its thin close in its last bar
    for ts in sorted(by_ts):
        pools = by_ts[ts]
        if len(pools) >= 3:
            ref = _median([b.close for _, b in pools])
        elif len(pools) == 2 and last is not None:
            ref = last
        else:
            ref = None
        off, echo = [], set()
        if ref and ts not in keep:
            for i, b in pools:
                if max(abs(b.open - ref), abs(b.close - ref)) / ref <= THIN:
                    continue
                if (abs(b.close - ref) / ref <= THIN and printed.get(i) is not None
                        and abs(b.open - printed[i]) <= 1e-9 * abs(b.open)):
                    echo.add(i)
                    continue
                price = b.open if abs(b.open - ref) >= abs(b.close - ref) else b.close
                off.append({"pool": i, "ts": ts, "price": price, "volume": b.volume, "ref": ref})
        if off and len(off) < len(pools):
            gone = {x["pool"] for x in off}
            kept = [(i, b) for i, b in pools if i not in gone]
            thin += off
        else:
            kept, off = pools, []
        fixed = []
        for i, b in kept:
            if i in echo:
                c = b.close
                if b.open > c:   # the print was above: the high came from the open
                    b = Bar(b.ts, c, max(c, b.low), b.low, c, b.volume)
                else:            # the print was below: the low did
                    b = Bar(b.ts, c, b.high, min(c, b.high), c, b.volume)
            fixed.append(b)
        gone_px = {x["pool"]: x["price"] for x in off}
        for i, b in pools:
            printed[i] = b.close if gone_px.get(i) == b.close else None
        vol = sum(b.volume for b in fixed)
        if vol > 0:
            o = sum(b.open * b.volume for b in fixed) / vol
            c = sum(b.close * b.volume for b in fixed) / vol
        else:
            o = sum(b.open for b in fixed) / len(fixed)
            c = sum(b.close for b in fixed) / len(fixed)
        out.append(Bar(ts, o, max(b.high for b in fixed), min(b.low for b in fixed), c, vol))
        last = c
    return out, thin


def _when(s: str | None) -> int | None:
    """ISO time to unix seconds; a missing zone means UTC. None for an empty or unreadable string."""
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return int(d.timestamp())


@dataclass
class _Pace:
    """When the last ask to one host went out, shared by every Client on that host and clock."""
    last: float | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


_PACES: dict[tuple[str, object], _Pace] = {}
_PACES_LOCK = threading.Lock()


def _pace_for(host: str, clock) -> _Pace:
    """One pace per (host, clock). Every real client uses time.monotonic, so all clients on a
    host wait on one another; a test with its own fake clock gets a pace of its own."""
    with _PACES_LOCK:
        return _PACES.setdefault((host, clock), _Pace())


def _median(xs: list[float]) -> float:
    xs = sorted(xs)
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


class Client:
    total_asks = 0  # every HTTP ask any Client in this process made, retries included

    def __init__(self, key: str | None = None, *, min_interval: float | None = None,
                 max_retries: int = 4, backoff: float = 20.0, backoff_grows: bool = True,
                 opener=None, sleep=time.sleep, clock=time.monotonic):
        """`backoff` is the wait after a 429 without a Retry-After header; it grows with each
        retry (20, 40, 60 s) unless `backoff_grows` is False, when every retry waits `backoff`."""
        key = key if key is not None else os.environ.get("COINGECKO_PRO_KEY", "")
        self._key = key.strip() or None
        self.base = PRO_BASE if self._key else FREE_BASE
        # Keyless allows roughly 30 calls a minute; pro is far higher.
        self.min_interval = min_interval if min_interval is not None else (0.0 if self._key else 2.1)
        self.max_retries = max_retries
        self.backoff = backoff
        self.backoff_grows = backoff_grows
        self._open = opener or urllib.request.urlopen
        self._sleep = sleep
        self._clock = clock
        self.asks = 0  # this client's HTTP asks, retries included
        self.pace = _pace_for(urllib.parse.urlsplit(self.base).netloc, clock)

    @property
    def mode(self) -> str:
        return "pro" if self._key else "keyless"

    def __repr__(self) -> str:  # never show the key
        return f"Client(mode={self.mode!r})"

    def _get(self, path: str, params: dict | None = None, base: str | None = None) -> dict:
        query = "?" + urllib.parse.urlencode(params) if params else ""
        headers = {"Accept": "application/json;version=20230302", "User-Agent": "rulebook-grader/0.1"}
        if self._key:
            headers["x-cg-pro-api-key"] = self._key
        req = urllib.request.Request((base or self.base) + path + query, headers=headers)

        for attempt in range(self.max_retries + 1):
            with self.pace.lock:  # asks to one host go one at a time; only the pacing is locked
                if self.pace.last is not None and self.min_interval:
                    wait = self.min_interval - (self._clock() - self.pace.last)
                    if wait > 0:
                        self._sleep(wait)
                self.pace.last = self._clock()
                self.asks += 1
            with _PACES_LOCK:  # the process counter is shared by every host
                Client.total_asks += 1
            try:
                with self._open(req, timeout=30) as resp:
                    body = resp.read()
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < self.max_retries:
                    retry_after = e.headers.get("Retry-After") if e.headers else None
                    try:
                        delay = max(float(retry_after), 0.0) if retry_after else 0.0
                    except ValueError:
                        delay = 0.0
                    self._sleep(delay or (self.backoff * (attempt + 1) if self.backoff_grows else self.backoff))
                    continue
                raise CoingeckoError(e.code, path, _error_title(e)) from None
            except urllib.error.URLError as e:
                raise CoingeckoError(None, path, str(e.reason)) from None
            except OSError as e:  # a socket timeout, a reset: never a raw traceback
                raise CoingeckoError(None, path, str(e) or type(e).__name__) from None
            try:
                return json.loads(body)
            except ValueError:
                raise CoingeckoError(None, path, "the answer is not JSON") from None
        raise CoingeckoError(429, path, "rate limited")  # pragma: no cover

    # --- endpoints -------------------------------------------------------------

    def token(self, mint: str) -> dict:
        """The token's attributes as the API gives them; {} when the answer has none."""
        body = self._get(f"/networks/{NETWORK}/tokens/{_seg(mint)}")
        return ((body or {}).get("data") or {}).get("attributes") or {}

    def pools(self, mint: str, page: int = 1) -> list[Pool]:
        return parse_pools(self._get(f"/networks/{NETWORK}/tokens/{_seg(mint)}/pools", {"page": page}))

    def best_pool(self, mint: str, quote_mint: str = USDC_MINT) -> Pool:
        """Deepest pool with the token as base and the given quote."""
        cands = [p for p in self.pools(mint) if p.base_mint == mint and p.quote_mint == quote_mint]
        if not cands:
            raise CoingeckoError(None, f"/networks/{NETWORK}/tokens/{mint}/pools", "no matching pool")
        return max(cands, key=lambda p: p.reserve_usd)

    def busiest_pools(self, mint: str, quote_mint: str | None = USDC_MINT, n: int = POOLS,
                      made_by: str | None = None) -> list[Pool]:
        """The n busiest pools (24-hour volume) with the token as base and the given quote (None:
        any quote; bars are in dollars either way), leaving out any created after `made_by` (ISO
        time). A creation time the API gives as missing or as the epoch counts as old enough."""
        cands = [p for p in self.pools(mint)
                 if p.base_mint == mint and (quote_mint is None or p.quote_mint == quote_mint)]
        if made_by:
            limit = _when(made_by)
            if limit is None:
                raise ValueError(f"made_by is not a time: {made_by!r}")
            cands = [p for p in cands if (made := _when(p.created_at)) is None or made <= 0 or made <= limit]
        if not cands:
            raise CoingeckoError(None, f"/networks/{NETWORK}/tokens/{mint}/pools", "no matching pool")
        return sorted(cands, key=lambda p: -p.volume_24h)[:n]

    def ohlcv(self, pool: str, timeframe: str = "minute", aggregate: int = 1,
              before: int | None = None, limit: int = MAX_LIMIT) -> list[Bar]:
        if aggregate not in ALLOWED_AGGREGATES.get(timeframe, ()):
            raise ValueError(f"{timeframe} aggregate must be one of {sorted(ALLOWED_AGGREGATES.get(timeframe, ()))}")
        params = {"aggregate": aggregate, "limit": min(limit, MAX_LIMIT), "currency": "usd", "token": "base"}
        if before is not None:
            params["before_timestamp"] = int(before)
        return parse_bars(self._get(f"/networks/{NETWORK}/pools/{_seg(pool)}/ohlcv/{timeframe}", params))

    def bars_between(self, pool: str, start: int, end: int, timeframe: str = "minute",
                     aggregate: int = 1, max_pages: int = 200, on_page=None) -> list[Bar]:
        """All bars with start <= ts <= end, oldest first. Pages back from end.

        Confirmed live: before_timestamp is inclusive, and one call covers a bounded time
        window (REACH_BARS), so a page shorter than the limit does not mean history has ended.
        A full page steps back to its oldest bar. A short or empty page held every bar of its
        window, so the next ask steps back REACH_SAFETY of that window.
        `on_page(n)` is called after each page's ask, n counting from 1 (a caller's progress line).
        """
        if (timeframe, aggregate) not in REACH_BARS:
            raise ValueError(f"{timeframe} aggregate must be one of {sorted(ALLOWED_AGGREGATES.get(timeframe, ()))}")
        step = STEP_SECONDS[timeframe] * aggregate
        reach = max(1, int(REACH_BARS[(timeframe, aggregate)] * REACH_SAFETY)) * step
        out: dict[int, Bar] = {}
        before = end
        for n in range(1, max_pages + 1):
            if before < start:
                break
            page = self.ohlcv(pool, timeframe, aggregate, before=before)
            if on_page:
                on_page(n)
            if not page:
                before -= reach
                continue
            for b in page:
                if start <= b.ts <= end:
                    out[b.ts] = b
            if len(page) < MAX_LIMIT:
                before = min(page[0].ts - 1, before - reach)
            else:
                before = min(page[0].ts, before) - 1
        if before >= start:
            raise CoingeckoError(None, f"/networks/{NETWORK}/pools/{_seg(pool)}/ohlcv/{timeframe}",
                                 f"gave up after {max_pages} pages")
        return [out[t] for t in sorted(out)]

    def search_pools(self, query: str) -> list[dict]:
        """Tokens on this network that are the base of a pool the search finds for `query`."""
        q = str(query or "").strip()
        if not q:
            return []
        return parse_search(self._get("/search/pools", {"query": q, "network": NETWORK,
                                                         "include": "base_token"}))

    def rwas_list(self) -> list[dict]:
        """Pro only, on the main API root. Rows: {id, symbol, name, asset_type}; no addresses."""
        if not self._key:
            raise CoingeckoError(None, "/rwas/list", "needs COINGECKO_PRO_KEY (not on the keyless API)")
        return self._get("/rwas/list", base=PRO_ROOT)


def _error_title(e: urllib.error.HTTPError) -> str:
    try:
        body = json.loads(e.read() or b"{}")
    except (ValueError, OSError):
        return ""
    errs = body.get("errors") if isinstance(body, dict) else None
    if errs and isinstance(errs, list):
        return str(errs[0].get("title", ""))[:200]
    status = body.get("status") if isinstance(body, dict) else None
    if isinstance(status, dict):
        return str(status.get("error_message", ""))[:200]
    return ""
