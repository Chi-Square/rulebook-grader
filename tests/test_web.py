"""The web page, offline: transactions from test_solana's synthetic ride A, bars from the recorded
fixtures (through the cache), a fake Coingecko client that fails if asked for bars."""

import json
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from grader import web
from grader.grade import load_market
from grader.solana import ChainError
from test_solana import BUY_T, MU, SALE_T, SIG_BUY, SIG_SALE, buy_tx, sale_tx

ROOT = Path(__file__).resolve().parent.parent
FIX_A = Path(__file__).parent / "fixtures" / "ride-A"
RIDE_A = json.loads((ROOT / "samples" / "ride-A.json").read_text())


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeRpc:
    def __init__(self, fail=None):
        self.fail = fail

    def transaction(self, sig):
        if self.fail:
            raise ChainError(self.fail)
        return {SIG_BUY: buy_tx, SIG_SALE: sale_tx}[sig]()


class FakeClient:
    mode = "pro"

    def token(self, mint):
        return {"symbol": "MU"}


@pytest.fixture
def cache(tmp_path, monkeypatch):
    """Ride A's recorded bars, already in the cache under its key."""
    monkeypatch.setenv("GRADER_CACHE", str(tmp_path / "cache"))
    ride = {"mint": MU, "buy": {"at": iso(BUY_T)}, "sale": {"at": iso(SALE_T)}}
    folder = tmp_path / "cache" / web.cache_key(ride)
    folder.mkdir(parents=True)
    shutil.copy(FIX_A / "bars.json", folder / "bars.json")
    return folder


@pytest.fixture
def server(monkeypatch):
    def start(rpc=None, **kw):
        monkeypatch.setattr(web.Handler, "grader", web.Grader(rpc=rpc or FakeRpc(), client=FakeClient(), **kw))
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        threading.Thread(target=httpd.serve_forever, args=(0.05,), daemon=True).start()
        started.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"
    started = []
    yield start
    for h in started:
        h.shutdown()
        h.server_close()


def get(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, r.read().decode(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), dict(e.headers)


def post(url, fields=None, data=None):
    data = data if data is not None else urllib.parse.urlencode(fields).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data), timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def form(**kw):
    f = {"buy_sig": SIG_BUY, "sale_sig": SIG_SALE, "rulebook": json.dumps({"rulebook": RIDE_A["rulebook"]}),
         "stop": "644", "target": ""}
    f.update(kw)
    return f


# --- pages --------------------------------------------------------------------------------

def test_index_has_the_form_the_samples_and_no_script(server):
    status, body, headers = get(server() + "/")
    assert status == 200
    assert "<form" in body and "name=buy_sig" in body and "name=rulebook" in body
    assert "/sample/ride-A" in body and "/sample/ride-B" in body and "/sample/ride-C" in body
    assert f"/sample/ride-A?v={web.BUILD}" in body and len(web.BUILD) == 8   # a new build, a new address
    assert body.index("/sample/ride-C") < body.index("/sample/ride-A")   # the clean ride comes first
    assert "<code>fill</code>" in body and "<code>private</code>" in body   # every public line kind is listed
    assert "pct_below_entry" in body and RIDE_A["rulebook"]["name"] not in body   # the box starts from the starter rulebook
    assert "<script" not in body
    assert "default-src 'none'" in headers["Content-Security-Policy"]


def test_try_fills_a_live_pair_only_when_one_is_set(server, monkeypatch):
    monkeypatch.delenv("TRY_BUY_SIG", raising=False)
    monkeypatch.delenv("TRY_SALE_SIG", raising=False)
    url = server()
    assert "/try" not in get(url + "/")[1]
    assert get(url + "/try")[0] == 404
    monkeypatch.setenv("TRY_BUY_SIG", SIG_BUY)
    monkeypatch.setenv("TRY_SALE_SIG", "not a signature")
    assert get(url + "/try")[0] == 404                      # a bad pair is never offered
    monkeypatch.setenv("TRY_SALE_SIG", SIG_SALE)
    assert "href=/try>Try a live trade" in get(url + "/")[1]
    status, body, headers = get(url + "/try")
    assert status == 200 and f"value={SIG_BUY}" in body and f"value={SIG_SALE}" in body
    assert "Example loaded" in body and headers["Cache-Control"] == "no-store"
    assert "value=" not in get(url + "/")[1].split("name=rulebook")[0]   # the plain form stays empty


def test_samples_grade_offline(server):
    url = server()
    status, body, _ = get(url + "/sample/ride-A")
    assert status == 200 and "MU · Ride book · lot 3 (sample)" in body and "← Back to trades" in body and ">Grade another trade</a>" in body
    status, body, _ = get(url + "/sample/ride-B")
    assert status == 200 and "1 followed · 1 not followed · 10 other" in body and "12 not read" in body
    assert "action=/sample/ride-B/live" in body
    status, body, _ = get(url + "/sample/ride-C")
    assert status == 200 and "NVDA · Ride book · lot 3 (sample)" in body and "after the buy" not in body
    status, body, _ = get(url + "/sample/trade-D")
    assert status == 200 and "<h1>TSLA · DCA</h1>" in body and "the trade is open" in body
    assert get(url + "/sample/ride-Z")[0] == 404
    assert get(url + "/sample/../samples/ride-A")[0] == 404


def test_health_names_the_mode_never_the_key(server, monkeypatch):
    monkeypatch.delenv("COINGECKO_PRO_KEY", raising=False)
    assert get(server() + "/health")[1] == "ok keyless\n"
    monkeypatch.setenv("COINGECKO_PRO_KEY", "test-key-abc123")
    status, body, _ = get(server() + "/health")
    assert body == "ok pro\n" and "abc123" not in body


def test_a_sample_regrades_on_live_bars(server, tmp_path, monkeypatch):
    monkeypatch.setenv("GRADER_CACHE", str(tmp_path / "cache"))
    calls = []
    monkeypatch.setattr(web, "fetch_market", lambda ride, client: calls.append(ride["id"]) or load_market(FIX_A))
    url = server()
    status, body = post(url + "/sample/ride-A/live", data=b"")
    assert status == 200 and "bars fetched from Coingecko just now" in body and "MU · Ride book · lot 3 (sample)" in body
    post(url + "/sample/ride-A/live", data=b"")
    assert calls == ["ride-A", "ride-A"]                  # live every time, never the cache
    assert post(url + "/sample/ride-Z/live", data=b"")[0] == 404
    assert get(url + "/sample/ride-A/live")[0] == 404     # only a button press starts a fetch


# --- grading ------------------------------------------------------------------------------

def test_grade_reads_the_chain_and_the_cached_bars(server, cache):
    status, body = post(server() + "/grade", form())
    assert status == 200, body
    assert "<h1>MU · " in body and "693.21" in body and "758.60" in body
    assert "← Back to trades" in body and ">Grade another trade</a>" in body
    assert SIG_BUY not in body and SIG_SALE not in body       # only the tails
    assert f"…{SIG_BUY[-8:]}" in body


def test_grade_fetches_once_then_uses_the_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("GRADER_CACHE", str(tmp_path / "cache"))
    calls = []
    monkeypatch.setattr(web, "fetch_market", lambda ride, client: calls.append(1) or load_market(FIX_A))
    for _ in range(2):
        assert "<h1>MU · " in web.grade_form(form(), rpc=FakeRpc(), client=FakeClient())
    assert len(calls) == 1
    (entry,) = (tmp_path / "cache").iterdir()
    assert SIG_BUY not in entry.name and len(entry.name) == 32
    assert SIG_BUY[-8:] not in (entry / "bars.json").read_text()


def test_grade_refusals_are_plain_pages(server, cache):
    url = server()
    status, body = post(url + "/grade", form(rulebook="{not json"))
    assert status == 422 and "the rulebook box is not JSON" in body
    status, body = post(url + "/grade", form(rulebook='{"name": "no lines"}'))
    assert status == 422 and "holds no rulebook" in body
    status, body = post(url + "/grade", form(buy_sig="hello"))
    assert status == 422 and "not a transaction signature" in body
    status, body = post(url + "/grade", form(stop="cheap"))
    assert status == 422 and "the stop is not a number" in body
    status, body = post(url + "/grade", form(sale_sig=""))
    assert status == 422 and "both signatures are needed" in body
    assert post(url + "/nope", form())[0] == 404


def test_error_pages_never_carry_the_key_or_the_rpc_url(server, cache, monkeypatch):
    monkeypatch.setenv("COINGECKO_PRO_KEY", "test-key-abc123")
    monkeypatch.setenv("SOLANA_RPC_URL", "https://rpc.example/?api-key=zzz999")
    url = server(rpc=FakeRpc(fail="leak test-key-abc123 via https://rpc.example/?api-key=zzz999"))
    status, body = post(url + "/grade", form())
    assert status == 422
    assert "abc123" not in body and "zzz999" not in body and "rpc.example" not in body


def test_a_big_form_is_refused(server):
    status, body = post(server() + "/grade", data=b"x" * (web.MAX_BODY + 1))
    assert status == 413 and "too big" in body


def test_an_unexpected_error_shows_no_traceback(server, cache, monkeypatch):
    monkeypatch.setattr(web, "grade", lambda ride, market: 1 / 0)
    status, body = post(server() + "/grade", form())
    assert status == 500 and "Something went wrong" in body and "ZeroDivision" not in body


def test_a_slow_grade_streams_its_progress_then_the_report(server, cache, monkeypatch):
    real = web.grade_form

    def slow(form, rpc=None, client=None, say=web.quiet):
        time.sleep(0.3)
        return real(form, rpc, client, say)
    monkeypatch.setattr(web, "GRACE", 0.05)
    monkeypatch.setattr(web, "grade_form", slow)
    status, body = post(server() + "/grade", form())
    assert status == 200 and "<script" not in body
    assert body.index("Grading your trade…") < body.index("Reading the buy and the sale from Solana")
    assert " rules<style>" in body and "price bars from Coingecko<style>" in body
    assert "main.wait{display:none}" in body and "<h1>MU · " in body and "← Back to trades" in body and ">Grade another trade</a>" in body
    assert body.rstrip().endswith("</html>")


def test_a_slow_refusal_is_shown_after_the_progress(server, cache, monkeypatch):
    def slow(form, rpc=None, client=None, say=web.quiet):
        say("Reading the buy and the sale from Solana", 15)
        time.sleep(0.3)
        raise ChainError("the buy transaction was not found")
    monkeypatch.setattr(web, "GRACE", 0.05)
    monkeypatch.setattr(web, "grade_form", slow)
    status, body = post(server() + "/grade", form())
    assert status == 200 and "Cannot grade this trade" in body and "the buy transaction was not found" in body


# --- limits -------------------------------------------------------------------------------

def blocked(monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr(web, "grade_form", lambda: gate.wait(5) and "done")
    return gate


def test_one_grade_at_a_time_per_address(monkeypatch):
    gate = blocked(monkeypatch)
    g = web.Grader(jobs=4)
    t = threading.Thread(target=g.run, args=("1.2.3.4", web.grade_form))
    t.start()
    while "1.2.3.4" not in g.busy:
        pass
    with pytest.raises(web.Busy) as e:
        g.run("1.2.3.4", web.grade_form)
    assert e.value.args[0] == 429
    gate.set()
    t.join()
    assert g.run("1.2.3.4", web.grade_form) == "done"


def test_a_full_grader_says_busy(monkeypatch):
    gate = blocked(monkeypatch)
    g = web.Grader(jobs=1, timeout=0.05)
    with pytest.raises(web.Busy) as e:
        g.run("a", web.grade_form)
    assert e.value.args[0] == 504                         # gave up waiting, still running
    with pytest.raises(web.Busy) as e:
        g.run("b", web.grade_form)
    assert e.value.args[0] == 503                         # its slot is held until it ends
    gate.set()
    g.pool.shutdown(wait=True)
    assert g.busy == set()


def test_dockerfile_ships_every_samples_bars():
    """A sample whose recorded bars are left out of the image is a 502 on the live page."""
    from grader.web import SAMPLES
    docker = (ROOT / "Dockerfile").read_text()
    missing = [n for n in SAMPLES if f"COPY tests/fixtures/{n}/ tests/fixtures/{n}/" not in docker]
    assert not missing, f"Dockerfile does not copy the bars of: {', '.join(missing)}"
