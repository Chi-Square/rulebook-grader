# `grader/coingecko.py` — the Coingecko on-chain client (spec)

Status: built 2026-12-05 to 12-06 (the parts the grader uses); the package and the additions in §4
built 2026-12-07, reviewed the same day (74 offline tests green). The author's private playback
tool took a copy of this module on 12-07 and keeps its own from then on (the shared-client plan
was reversed that evening); the two files drift, and nobody re-syncs them unless the author asks.
Nothing in this repo imports from that tool.

## 1. What it is

One class, `Client`, that reaches Coingecko's on-chain API with a key or GeckoTerminal's public API
without one, and returns the same shapes either way. Two frozen dataclasses, `Bar` and `Pool`. One
pure function, `merge_pools`, that turns several pools' bars into one series per bar. Standard
library only; Python 3.11+.

| Mode | Base | Header | Pace |
|---|---|---|---|
| `COINGECKO_PRO_KEY` set | `https://pro-api.coingecko.com/api/v3/onchain` (`PRO_BASE`) | `x-cg-pro-api-key` | no wait by default |
| key set, `rwas_list()` only | `https://pro-api.coingecko.com/api/v3` (`PRO_ROOT`) | `x-cg-pro-api-key` | same |
| no key | `https://api.geckoterminal.com/api/v2` (`FREE_BASE`) | none | 2.1 s between asks |

The path tails are the same on both bases. `Client.mode` says which answered (`"pro"` or
`"keyless"`); the grader's footer reads it for the credit line.

## 2. The contract

- **Key.** `Client(key=None)` reads `COINGECKO_PRO_KEY` from the environment; `Client(key="…")` takes
  it from the caller. Whitespace-only counts as no key. The key never appears in `repr`, a log line,
  an error message or any file this repo writes. Tests assert a fake key string is absent from every
  error.
- **Errors.** `CoingeckoError(status, path, detail)`: status is the HTTP code or `None` for a network
  failure; the path is the tail only, no base, no query, no header. HTTP 429 is retried
  `max_retries` times (default 4), waiting `Retry-After` when sent, else `backoff × attempt` seconds
  (default 20), or a flat `backoff` every time with `backoff_grows=False`. Anything else raises at
  once. A body that is not JSON, a socket timeout or a reset is a `CoingeckoError` with status
  `None`, never a raw traceback. A mint or pool address is percent-quoted into the path, so it cannot
  change the path.
- **Pacing.** `min_interval` seconds between asks (2.1 keyless, 0 with a key, by default). The
  last-ask time and a lock are shared by every client on the same host and clock (`client.pace`), so
  a second client does not start a fresh pace. The lock covers only the wait, not the ask.
- **Asks.** `client.asks` counts this client's HTTP asks, `Client.total_asks` the process's;
  both count retries.
- **`token(mint)`** → the token's attributes as the API gives them (`symbol`, `name`, `decimals`, …);
  `{}` when the answer carries none.
- **`pools(mint, page=1)`** → `list[Pool]`, page 1 by default (20 pools). `Pool`: `address`, `name`,
  `dex`, `base_mint`, `quote_mint`, `reserve_usd` (0.0 when the API says null), `created_at` (ISO),
  `volume_24h` (USD).
- **`busiest_pools(mint, quote_mint=USDC, n=3, made_by=None)`** → the `n` pools with the token as base
  and the given quote, by 24-hour volume, leaving out any created after `made_by` (an ISO time, else
  `ValueError` before any ask; creation times are compared as times, not strings; a missing or epoch
  creation time counts as old enough).
- **`best_pool(mint, quote_mint=USDC)`** → the deepest matching pool by reserve.
- **`ohlcv(pool, timeframe, aggregate, before=None, limit=1000)`** → `list[Bar]`, one call. Allowed
  aggregates: minute 1/5/15, hour 1/4/12, day 1; anything else is a `ValueError` before any ask.
  `Bar`: `ts` (bar open, unix seconds UTC), `open`, `high`, `low`, `close`, `volume` (USD).
- **`bars_between(pool, start, end, timeframe, aggregate, max_pages=200)`** → every bar with
  `start <= ts <= end`, oldest first, paged back from `end`. Facts checked live and relied on:
  `before_timestamp` is inclusive; one answer covers a bounded window (`REACH_BARS`, below), so a
  short page is not the end of history; a full page steps back to its oldest bar, a short or empty
  page steps back nine tenths of the window; a minute with no trade has no row. An aggregate the
  API does not have is a `ValueError` before any ask. A row that is not six numbers is a `CoingeckoError`. Past `max_pages`
  with the range still open it raises rather than returning a partial series; a range that closes on
  the last allowed page is complete.
- **`rwas_list()`** → pro only, on `PRO_ROOT`: rows of `{id, symbol, name, asset_type}`,
  `asset_type` one of stock, etf, commodity. **No contract or chain address**, so it cannot look a
  mint up; it confirms a name is in the catalogue. Keyless it raises `CoingeckoError` without asking.
- **`merge_pools(per_pool, keep=())`** → `(bars, thin)`. Per bar across pools: low = min, high = max,
  open and close volume-weighted, volume summed. Thin-print rule (`THIN = 0.10`): a pool bar whose
  open or close sits more than 10% from the bar's reference price (the median close of three or more
  pools, else the last merged close) is left out and listed in `thin`, with an echo repair on the next
  bar when the thin price was that bar's close. Bars in `keep` are never trimmed. Three choices are
  deliberate and match the author's playback tool: the thin test reads open and close only; echo
  repair sets high and low to the close; an echo is looked for only when the thin price was the close.

**Public names (12-07).** These were kept stable while the private tool imported this module; since
the 12-07 reversal that tool runs its own copy, so they are no longer a constraint, only the names
the tests here pin: the `backoff_grows` argument; `client.pace` as a public attribute
with `.last` and `.lock`; `client.asks` and `Client.total_asks`; `MAX_LIMIT` as the page size;
`REACH_BARS`, keyed by `(timeframe, aggregate)` such as `("hour", 1)`, and `REACH_SAFETY`; and
the error detail words "not JSON", "not a list of bars" and "gave up". Each is pinned by a test here.

**Answer window, measured live 12-07 (`REACH_BARS`).** How far back one answer reaches, found by
binary search on a bar just past a short page's reach, on MU pools:

| Bars | Reach | In bars |
|---|---|---|
| 1 minute | 10.7 days | 15,400 |
| 5 minutes | 13.5 days | 3,879 |
| 15 minutes | 20.4 days | 1,960 |
| 1 hour | 56.7 days | 1,360 |
| 4 hours, 12 hours, 1 day | at least 132 days: all of MU's history fit in one answer | at least 791, 264, 132 |

Before this, a short page stepped back only to its oldest bar, so a pool with gaps a little longer
than one window crawled through empty pages and could end in "gave up"; and an empty page jumped
1000 bars, more than is proven for 4h, 12h and day bars. Now a short or empty page steps back
`REACH_SAFETY` (0.9) of the window: everything in it already came back. Checked live against the
old stepping on four MU pools at 1m, 15m and 1h over 120 days: identical bars every time, and on
the two thin pools 12 asks instead of 86 and 21 instead of 93. Also seen: a dead pool whose last
trade was 129 days old returned that bar on an ask made today, so the window may hang from the
newest bar at or before `before_timestamp` rather than from the timestamp itself. The step is safe
either way, since the answer then covers at least as far back. If an answer ever reaches less far
than `REACH_BARS` says, bars could be skipped without a word: re-measure if Coingecko changes the
endpoint.

## 3. What the grader takes from it

`grade.fetch_market`: `busiest_pools(mint, made_by=sale)` → three pools that existed by the sale;
`bars_between` at 5m from 24 hours before the buy's hour (RSI on 5m, added 12-08 for ride B) to the
sale's bar, and at 1h for the 250 hours before the buy's hour (the buy's own hour is rebuilt from
the 5m bars); and at 1m inside the
two fill bars, from the buy's minute to the end of its bar and from the start of the sale's bar to the
sale's minute (`grade.edges`), for the stop. `merge_pools` keeps the two 5m fill bars untrimmed for the
fill check; the 1m bars merge with the thin-print rule. `--record` writes those bars with pool names
only (no addresses) so tests run offline; a recording without 1m bars still grades, with the fill bars
counted whole for the stop.

## 3a. Checked against the private copy on 12-07

Reviewed 12-07 after the additions (nine findings, seven fixed the same day: `made_by` that is not a
time, unhashable or non-list rule fields, ride-file errors in `main`, the process ask counter under
its own lock, bar rows checked, empty search, path quoting; the private tool's session asked for the
flat 429 wait, the last-page fix, the non-JSON and timeout words and the tolerant `token`, all in).
Two findings were the owner's call and were decided the same day. The stop test ran on whole
5-minute bars, so the fill bars' lows before the buy and after the sale counted, and a thin print
in a fill bar was never trimmed: it now reads those two bars at 1 minute, from the buy's minute to
the sale's minute, with thin prints trimmed (six more asks a ride, two per pool). The 4h RSI's first
rolled bar could hold only 1 to 3 hours, since the warm-up starts 250 hours before the buy's hour
and not on a 4-hour boundary: a 4h bar that would start before that window is now left out. Ride A
keeps every verdict; its 4h RSI reads 34.0, not 34.1. The private tool still does both the old way.

The private tool's client and merge were read line by line against this module on 12-07 (its last
change to them was 12-05, the day this copy was made). Findings:

- `merge_pools` and the private `thin_prints` + `merge` agree on every rule: reference price,
  thin test on open and close, echo detection and repair, volume-weighted open and close, `keep`.
  No drift.
- Pool choosing agrees: base and quote filter, 24-hour volume order, pools created after the hold
  left out, a missing creation time kept.
- **Ported 12-07:** the private parser tolerates a pool row with no attributes, no address or no
  relationships (skips it, uses the row id as the address when the attribute is missing, reads a
  bad number as 0.0) and says in words when `ohlcv_list` is not a list. This copy raised `KeyError`.
  Now the same; tests added.
- **Better here, kept:** the private candle loop stops on an empty page and on a page shorter than
  1000 rows; both lose bars when the answer's window is bounded. `bars_between` steps on. The
  private tool gets this when it adopts the module.
- **Not ported, on purpose:** the private `_addr` check (a Solana-address regex on every mint and
  pool before an ask). It guards a web form; here the mint comes from the sample file, and the
  test fixtures use short placeholder addresses because the repo's leak test forbids any
  real-looking address but the sample's mint and USDC. The private adapters keep their check.
- Already specced as additions, below: `search_pools`, process-wide pacing, the asks counter, the
  page callback.

## 4. Additions made for a second user (specced and built 12-07; that user has since taken its own copy)

None changes a verdict; the grader's tests stay green through all of them.

- **P1 – a package.** `pyproject.toml`: name `rulebook-grader`, package `grader`,
  `requires-python >= 3.11`, no dependencies, `pytest` under a `test` extra. `pip install -e .`
  works and `python -m grader samples/ride-A.json` still runs without it.
- **P2 – `search_pools(query)`.** An empty query returns `[]` without an ask. `/search/pools?query=…&network=solana&include=base_token` →
  `[{mint, symbol, name, pools: [{pool, name, dex, reserve_usd}]}]`, pools by reserve, most first. A
  token only on the quote side of its pools is not listed. The grader does not call it.
- **P3 – process-wide pacing.** Last-ask time and a lock shared per (host, clock), so two clients on
  the same host share one pace and a pro and a keyless client never wait on each other. A test with
  its own fake clock gets its own pace and never inherits another test's.
- **P4 – `asks`.** `client.asks` and `Client.total_asks`, every HTTP ask, retries included.
- **P5 – `on_page`.** `bars_between(..., on_page=None)` calls it with the page number after each ask.
  `parse_search` is public too, for a caller with its own body.
- **P6 – nothing new:** `backoff` already lets a caller set the 429 wait; `Retry-After` still wins.

Tests for each: P1 a fresh venv installs with `pip install -e ".[test]"`, imports `grader` from
outside the folder, runs `rulebook-grader` and `python -m grader`, and passes the suite (by hand,
12-07; the README's Setup will say it); P2 a recorded body parses and the quote-side token is absent; P3 two clients wait on one pace
and two bases do not; P4 a 429 retry counts two asks; P5 called with 1, 2, 3 …

## 5. Not in this module

RSI and the other measures (`grade.py` has its own, locked by reference values), the rulebook
format, any key but Coingecko's, any chain but Solana (`NETWORK = "solana"` is a constant, not a
parameter, until a second chain is wanted), any address but the sample's mint and USDC in a tracked
file.
