"""Offline tests for the Coingecko client, using trimmed real responses in tests/fixtures."""

import io
import json
import urllib.error
from pathlib import Path

import pytest

from grader.coingecko import (
    REACH_BARS,
    FREE_BASE, PRO_BASE, PRO_ROOT, USDC_MINT, Client, CoingeckoError, parse_bars, parse_pools,
    parse_search,
)

FIX = Path(__file__).parent / "fixtures" / "geckoterminal"
MU = "MUxEsUKSMACyw5fZf68wxf5FLnZVhtU9CwH8uNNGay1"
SECRET = "test-key-do-not-leak"


def load(name):
    return json.loads((FIX / name).read_text())


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def _http_error(url, code, body=b"{}", retry_after=None):
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return urllib.error.HTTPError(url, code, "err", headers, io.BytesIO(body))


class FakeOpener:
    """Answers each request from a list of (status, payload) per URL substring."""

    def __init__(self, routes):
        self.routes = {k: list(v) for k, v in routes.items()}
        self.requests = []

    def __call__(self, req, timeout=None):
        self.requests.append(req)
        for key, answers in self.routes.items():
            if key in req.full_url:
                status, payload = answers.pop(0) if len(answers) > 1 else answers[0]
                body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                if status != 200:
                    raise _http_error(req.full_url, status, body, retry_after="0" if status == 429 else None)
                return _Resp(body)
        raise AssertionError(f"unexpected request {req.full_url}")


def client(routes, key=""):
    sleeps = []
    c = Client(key=key, opener=FakeOpener(routes), sleep=sleeps.append, min_interval=0)
    return c, c._open, sleeps


# --- parsing -----------------------------------------------------------------

def test_parse_bars_oldest_first_and_typed():
    bars = parse_bars(load("ohlcv_m1.json"))
    assert len(bars) == 30
    assert all(a.ts < b.ts for a, b in zip(bars, bars[1:]))
    b = bars[0]
    assert isinstance(b.ts, int) and isinstance(b.close, float)
    assert b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high


def test_parse_bars_keeps_gaps():
    # Minutes without trades are absent in the real response; parsing must not invent them.
    bars = parse_bars(load("ohlcv_m1.json"))
    steps = {b.ts - a.ts for a, b in zip(bars, bars[1:])}
    assert 60 in steps and any(s > 60 for s in steps)


def test_parse_pools_null_reserve_is_zero():
    pools = parse_pools(load("pools.json"))
    assert any(p.reserve_usd == 0.0 for p in pools)
    assert all(p.address.startswith("ADDR") for p in pools)


def test_best_pool_is_deepest_mu_usdc():
    c, _, _ = client({"/tokens/": [(200, load("pools.json"))]})
    p = c.best_pool(MU)
    assert (p.base_mint, p.quote_mint) == (MU, USDC_MINT)
    assert p.address == "ADDR1" and p.dex == "meteora"


def test_best_pool_none_matching():
    c, _, _ = client({"/tokens/": [(200, {"data": []})]})
    with pytest.raises(CoingeckoError, match="no matching pool"):
        c.best_pool(MU)


# --- requests ----------------------------------------------------------------

def test_keyless_mode_uses_geckoterminal_without_key_header():
    c, opener, _ = client({"/ohlcv/": [(200, load("ohlcv_d1.json"))]})
    assert c.mode == "keyless"
    c.ohlcv("ADDR1", "day", 1)
    req = opener.requests[0]
    assert req.full_url.startswith(FREE_BASE + "/networks/solana/pools/ADDR1/ohlcv/day?")
    assert "currency=usd" in req.full_url and "token=base" in req.full_url
    assert not any(k.lower() == "x-cg-pro-api-key" for k in req.headers)


def test_pro_mode_sends_key_header():
    c, opener, _ = client({"/ohlcv/": [(200, load("ohlcv_d1.json"))]}, key=SECRET)
    assert c.mode == "pro"
    c.ohlcv("ADDR1", "day", 1)
    req = opener.requests[0]
    assert req.full_url.startswith(PRO_BASE + "/networks/solana/pools/ADDR1/ohlcv/day?")
    assert req.get_header("X-cg-pro-api-key") == SECRET


def test_key_from_env(monkeypatch):
    monkeypatch.setenv("COINGECKO_PRO_KEY", SECRET)
    assert Client().mode == "pro"
    monkeypatch.setenv("COINGECKO_PRO_KEY", "  ")
    assert Client().mode == "keyless"


def test_bad_aggregate_rejected_before_request():
    c, opener, _ = client({})
    with pytest.raises(ValueError, match="1, 5, 15"):
        c.ohlcv("ADDR1", "minute", 7)
    assert opener.requests == []


def test_http_error_carries_api_title():
    c, _, _ = client({"/ohlcv/": [(400, load("ohlcv_bad_aggregate.json"))]})
    with pytest.raises(CoingeckoError, match="Invalid aggregate") as ei:
        c._get("/networks/solana/pools/ADDR1/ohlcv/minute", {"aggregate": 7})
    assert ei.value.status == 400


def test_429_retries_then_succeeds():
    c, opener, sleeps = client({"/ohlcv/": [(429, b"{}"), (429, b"{}"), (200, load("ohlcv_d1.json"))]})
    assert len(c.ohlcv("ADDR1", "day", 1)) == 10
    assert len(opener.requests) == 3
    assert sleeps == [20.0, 40.0]  # Retry-After: 0 falls back to backoff


def test_429_gives_up():
    c, _, _ = client({"/ohlcv/": [(429, b"{}")]})
    with pytest.raises(CoingeckoError) as ei:
        c.ohlcv("ADDR1", "day", 1)
    assert ei.value.status == 429


def test_key_never_in_errors_or_repr():
    c, _, _ = client({"/ohlcv/": [(401, b'{"status":{"error_message":"bad key"}}')]}, key=SECRET)
    with pytest.raises(CoingeckoError) as ei:
        c.ohlcv("ADDR1", "day", 1)
    text = str(ei.value) + repr(ei.value) + repr(c)
    assert SECRET not in text
    assert ei.value.__cause__ is None and ei.value.__suppress_context__


def test_rwas_list_needs_key():
    c, opener, _ = client({})
    with pytest.raises(CoingeckoError, match="COINGECKO_PRO_KEY"):
        c.rwas_list()
    assert opener.requests == []


def test_pool_creation_times_compare_as_times_not_strings():
    from grader.coingecko import _when
    assert _when("2026-11-11T07:54:26Z") == _when("2026-11-11T07:54:26+00:00") == _when("2026-11-11T07:54:26")
    assert _when("2026-11-11T07:54:27.000Z") > _when("2026-11-11T07:54:26Z")   # '.' < 'Z' as strings
    assert _when("") is None and _when("not a time") is None and _when("1970-01-01T00:00:00Z") == 0


def test_rwas_list_uses_main_api_root_not_onchain():
    row = {"id": "micron-technology", "symbol": "mu", "name": "Micron Technology", "asset_type": "stock"}
    c, opener, _ = client({"/rwas/list": [(200, [row])]}, key=SECRET)
    assert c.rwas_list() == [row]
    req = opener.requests[0]
    assert req.full_url == PRO_ROOT + "/rwas/list"
    assert "/onchain" not in req.full_url
    assert req.get_header("X-cg-pro-api-key") == SECRET


def test_throttle_spaces_calls():
    now = [100.0]
    sleeps = []
    c = Client(key="", opener=FakeOpener({"/ohlcv/": [(200, load("ohlcv_d1.json"))]}),
               sleep=lambda s: (sleeps.append(s), now.__setitem__(0, now[0] + s)),
               clock=lambda: now[0])
    assert c.min_interval == 2.1
    c.ohlcv("ADDR1", "day", 1)
    c.ohlcv("ADDR1", "day", 1)
    assert sleeps == [pytest.approx(2.1)]


# --- paging ------------------------------------------------------------------

def _page(rows):
    return {"data": {"attributes": {"ohlcv_list": rows}}}


def _row(ts, px=1.0):
    return [ts, px, px, px, px, 1.0]


class PagedOpener:
    """Serves minute bars like the live API: before_timestamp inclusive, newest first,
    each call covering at most `window` seconds back."""

    def __init__(self, timestamps, window):
        self.ts = sorted(timestamps)
        self.window = window
        self.befores = []

    def __call__(self, req, timeout=None):
        q = dict(p.split("=") for p in req.full_url.split("?", 1)[1].split("&"))
        before = int(q["before_timestamp"])
        self.befores.append(before)
        rows = [_row(t) for t in reversed(self.ts) if before - self.window < t <= before]
        return _Resp(json.dumps(_page(rows[:int(q["limit"])])).encode())


MINUTE_REACH = REACH_BARS[("minute", 1)] * 60   # the live 1-minute answer window, in seconds


def test_bars_between_pages_through_full_short_and_empty_pages():
    # A busy stretch (full pages), a stretch with no trade longer than one answer's reach,
    # then thin trading (short pages): every bar comes back, none twice.
    busy = list(range(40 * 86400, 40 * 86400 + 3000 * 60, 60))
    thin = list(range(0, 20 * 86400, 3 * 3600))
    ts = thin + busy
    op = PagedOpener(ts, window=MINUTE_REACH)
    c = Client(key="", opener=op, sleep=lambda s: None, min_interval=0)
    bars = c.bars_between("ADDR1", 0, busy[-1])
    assert [b.ts for b in bars] == ts
    assert op.befores[0] == busy[-1]  # first call asks for the end bar itself (inclusive)


def test_a_thin_pool_pages_by_the_answer_window_not_by_its_oldest_bar():
    # One trade every 12 days, a gap just longer than one 1-minute answer reaches. Stepping
    # back to the oldest bar lands one minute below it, then crawls through empty pages; the
    # window step finds the next trade in about one ask.
    ts = list(range(0, 300 * 86400, 12 * 86400))
    op = PagedOpener(ts, window=MINUTE_REACH)
    c = Client(key="", opener=op, sleep=lambda s: None, min_interval=0)
    bars = c.bars_between("ADDR1", 0, ts[-1], max_pages=60)
    assert [b.ts for b in bars] == ts
    assert len(op.befores) <= 2 * len(ts)


def test_bars_between_refuses_a_bar_size_the_api_does_not_have():
    c = Client(key="", opener=lambda *a, **k: pytest.fail("asked"), sleep=lambda s: None, min_interval=0)
    with pytest.raises(ValueError, match="aggregate must be one of"):
        c.bars_between("ADDR1", 0, 60, "minute", 2)


def test_bars_between_clips_to_range():
    op = PagedOpener(range(0, 6000, 60), window=10**9)
    c = Client(key="", opener=op, sleep=lambda s: None, min_interval=0)
    bars = c.bars_between("ADDR1", 600, 1200)
    assert [b.ts for b in bars] == list(range(600, 1260, 60))


def test_bars_between_gives_up_on_runaway():
    op = PagedOpener([], window=60)
    c = Client(key="", opener=op, sleep=lambda s: None, min_interval=0)
    with pytest.raises(CoingeckoError, match="gave up"):
        c.bars_between("ADDR1", 0, 10**9, max_pages=5)


# --- tolerance, as the private playback client has it (docs/coingecko-client.md §2) -----------

def test_parse_pools_skips_a_row_it_cannot_use_and_keeps_the_rest():
    good = load("pools.json")["data"][0]
    payload = {"data": [
        {"type": "pool", "attributes": {"name": "no id, no address"}},   # nothing to call it by: skipped
        {"id": "solana_y", "type": "pool"},                              # no attributes block: the id names it
        "not even a dict",
        good,
    ]}
    pools = parse_pools(payload)
    assert [p.address for p in pools] == ["y", good["attributes"]["address"]]
    assert pools[0].dex == "" and pools[0].base_mint == "" and pools[0].reserve_usd == 0.0


def test_parse_pools_falls_back_to_the_row_id_for_the_address():
    row = {"id": "solana_ADDR9", "attributes": {"name": "p", "reserve_in_usd": "bad"}, "relationships": {}}
    (p,) = parse_pools({"data": [row]})
    assert p.address == "ADDR9" and p.reserve_usd == 0.0


def test_bars_answer_that_is_not_a_list_is_a_coingecko_error():
    for payload in ({}, {"data": None}, {"data": {"attributes": {"ohlcv_list": "nope"}}}):
        with pytest.raises(CoingeckoError, match="not a list of bars"):
            parse_bars(payload)


# --- search (docs/coingecko-client.md §4 P2) ------------------------------------------------

SEARCH = {
    "data": [
        {"id": "solana_POOLB", "attributes": {"address": "POOLB", "name": "MU / USDC", "reserve_in_usd": "900"},
         "relationships": {"base_token": {"data": {"id": f"solana_{MU}"}},
                           "quote_token": {"data": {"id": f"solana_{USDC_MINT}"}},
                           "dex": {"data": {"id": "orca"}}}},
        {"id": "solana_POOLA", "attributes": {"address": "POOLA", "name": "MU / USDC", "reserve_in_usd": "5000"},
         "relationships": {"base_token": {"data": {"id": f"solana_{MU}"}},
                           "quote_token": {"data": {"id": f"solana_{USDC_MINT}"}},
                           "dex": {"data": {"id": "meteora"}}}},
        {"id": "solana_POOLQ", "attributes": {"address": "POOLQ", "name": "USDC / QUOTEONLY", "reserve_in_usd": None},
         "relationships": {"base_token": {"data": {"id": f"solana_{USDC_MINT}"}},
                           "quote_token": {"data": {"id": "solana_QUOTEONLY"}},
                           "dex": {"data": {"id": "raydium"}}}},
        {"id": "eth_POOLE", "attributes": {"address": "POOLE", "name": "MU / USDC"},
         "relationships": {"base_token": {"data": {"id": f"solana_{MU}"}}}},
    ],
    "included": [
        {"id": f"solana_{MU}", "type": "token", "attributes": {"address": MU, "symbol": "MUx", "name": "Micron"}},
        {"id": "solana_QUOTEONLY", "type": "token", "attributes": {"address": "QUOTEONLY", "symbol": "Q", "name": "Q"}},
    ],
}


def test_search_lists_base_tokens_with_their_pools_by_reserve():
    (tok,) = parse_search(SEARCH)
    assert (tok["mint"], tok["symbol"]) == (MU, "MUx")
    assert [p["pool"] for p in tok["pools"]] == ["POOLA", "POOLB"]       # most money first; eth pool left out
    assert tok["pools"][0] == {"pool": "POOLA", "name": "MU / USDC", "dex": "meteora", "reserve_usd": 5000.0}


def test_search_leaves_out_a_token_only_on_the_quote_side():
    assert "QUOTEONLY" not in {t["mint"] for t in parse_search(SEARCH)}


def test_search_pools_asks_the_search_path_with_the_network():
    c, opener, _ = client({"/search/pools": [(200, SEARCH)]})
    assert c.search_pools("  MU ")[0]["mint"] == MU
    url = opener.requests[0].full_url
    assert url.startswith(FREE_BASE + "/search/pools?") and "query=MU&" in url
    assert "network=solana" in url and "include=base_token" in url


def test_search_of_an_empty_answer_is_empty():
    assert parse_search({}) == [] and parse_search({"data": None, "included": None}) == []


# --- shared pace, asks, page callback (§4 P3-P5) --------------------------------------------

def _clocked(key=""):
    """Two clients on one fake clock, so they share a pace like real clients on time.monotonic."""
    now = [1000.0]
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        now[0] += s

    def clock():
        return now[0]

    def make(k=key, **kw):
        return Client(key=k, opener=FakeOpener({"/ohlcv/": [(200, load("ohlcv_d1.json"))]}),
                      sleep=sleep, clock=clock, **kw)
    return make, sleeps


def test_two_clients_on_one_host_wait_on_one_pace():
    make, sleeps = _clocked()
    a, b = make(), make()
    a.ohlcv("ADDR1", "day", 1)
    b.ohlcv("ADDR1", "day", 1)          # a new client does not start a fresh pace
    assert sleeps == [pytest.approx(2.1)]
    assert a.pace is b.pace


def test_pro_and_keyless_do_not_wait_on_each_other():
    make, sleeps = _clocked()
    free, pro = make(""), make(SECRET, min_interval=5.0)
    free.ohlcv("ADDR1", "day", 1)
    pro.ohlcv("ADDR1", "day", 1)
    assert sleeps == [] and free.pace is not pro.pace


def test_a_429_retry_counts_as_an_ask():
    before = Client.total_asks
    c, _, _ = client({"/ohlcv/": [(429, b"{}"), (200, load("ohlcv_d1.json"))]})
    c.ohlcv("ADDR1", "day", 1)
    assert c.asks == 2 and Client.total_asks - before == 2


def test_on_page_is_called_once_per_ask_counting_from_one():
    w = 1000 * 60
    op = PagedOpener(range(0, 3 * w, 60), window=w)
    c = Client(key="", opener=op, sleep=lambda s: None, min_interval=0)
    seen = []
    c.bars_between("ADDR1", 0, 3 * w - 60, on_page=seen.append)
    assert seen == list(range(1, len(op.befores) + 1)) and len(seen) >= 3


# --- review 12-07 and the second user's asks ---------------------------------------------------

def test_flat_backoff_waits_the_same_every_retry():
    sleeps = []
    op = FakeOpener({"/tokens/": [(429, b"{}"), (429, b"{}"), (200, load("token.json"))]})
    c = Client(key=SECRET, opener=op, sleep=sleeps.append, min_interval=0, max_retries=2,
               backoff=10.0, backoff_grows=False)
    c.token(MU)
    assert sleeps == [10.0, 10.0]


def test_growing_backoff_is_the_default():
    sleeps = []
    op = FakeOpener({"/tokens/": [(429, b"{}"), (429, b"{}"), (200, load("token.json"))]})
    Client(key="", opener=op, sleep=sleeps.append, min_interval=0, backoff=20.0).token(MU)
    assert sleeps == [20.0, 40.0]


def test_retry_after_still_wins_over_backoff():
    sleeps = []
    op = FakeOpener({"/tokens/": [(429, b"{}"), (200, load("token.json"))]})   # the fake sends Retry-After: 0
    Client(key="", opener=op, sleep=sleeps.append, min_interval=0, backoff=10.0, backoff_grows=False).token(MU)
    assert sleeps == [10.0]   # Retry-After 0 means "no wait asked": the backoff stands in


def test_a_range_finished_on_the_last_allowed_page_is_complete_not_given_up():
    w = 1000 * 60
    op = PagedOpener(range(0, 3 * w, 60), window=w)      # exactly three full pages
    c = Client(key="", opener=op, sleep=lambda s: None, min_interval=0)
    bars = c.bars_between("ADDR1", 0, 3 * w - 60, max_pages=3)
    assert len(bars) == 3000 and len(op.befores) == 3


def test_an_answer_that_is_not_json_is_a_coingecko_error():
    c, _, _ = client({"/tokens/": [(200, b"<html>busy</html>")]})
    with pytest.raises(CoingeckoError, match="not JSON"):
        c.token(MU)


def test_a_socket_timeout_is_a_coingecko_error_without_the_key():
    def opener(req, timeout=None):
        raise TimeoutError("timed out")
    c = Client(key=SECRET, opener=opener, sleep=lambda s: None, min_interval=0)
    with pytest.raises(CoingeckoError, match="timed out") as e:
        c.token(MU)
    assert SECRET not in str(e.value) and e.value.status is None


def test_token_with_no_attributes_is_an_empty_dict():
    for body in ({}, {"data": None}, {"data": {"attributes": None}}):
        c, _, _ = client({"/tokens/": [(200, body)]})
        assert c.token(MU) == {}


def test_busiest_pools_refuses_a_made_by_that_is_not_a_time():
    c, opener, _ = client({"/tokens/": [(200, load("pools.json"))]})
    with pytest.raises(ValueError, match="made_by"):
        c.busiest_pools(MU, made_by="yesterday")


def test_a_bar_row_that_is_not_six_numbers_is_a_coingecko_error():
    for rows in ([[1700000000, None, 1, 1, 1, 1]], [[1700000000, 1, 1]], ["x"]):
        with pytest.raises(CoingeckoError, match="six numbers"):
            parse_bars({"data": {"attributes": {"ohlcv_list": rows}}})


def test_an_empty_search_asks_nothing():
    c, opener, _ = client({})
    assert c.search_pools("   ") == [] and opener.requests == []


def test_path_segments_are_quoted():
    c, opener, _ = client({"/tokens/": [(200, {"data": []})]})
    c.pools("abc?x=1/../y")
    url = opener.requests[0].full_url
    assert "/tokens/abc%3Fx%3D1%2F..%2Fy/pools?page=1" in url


def test_max_limit_is_the_page_size_asked_for():
    # The private tool reads MAX_LIMIT as its page size; keep the name and its use.
    from grader import coingecko
    urls = []

    def op(req, timeout=None):
        urls.append(req.full_url)
        return _Resp(json.dumps(_page([_row(540)])).encode())

    Client(key="", opener=op, sleep=lambda s: None, min_interval=0).ohlcv("ADDR1", "minute", 1, before=540)
    assert coingecko.MAX_LIMIT == 1000
    assert f"limit={coingecko.MAX_LIMIT}" in urls[0]


def test_reach_constants_keep_their_names_and_keys():
    # The private tool imports both by name and keys REACH_BARS by (timeframe, aggregate).
    from grader import coingecko
    assert set(coingecko.REACH_BARS) == {(tf, a) for tf, aggs in coingecko.ALLOWED_AGGREGATES.items() for a in aggs}
    assert all(isinstance(v, int) and v > 0 for v in coingecko.REACH_BARS.values())
    assert 0 < coingecko.REACH_SAFETY < 1
