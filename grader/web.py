"""The web page: paste two Solana transaction signatures and a rulebook, get the grade.

Standard library only (http.server), no script on any page. Run it with

    python -m grader.web            # http://localhost:8000

Routes
    GET  /                  the form, and the three sample trades
    GET  /sample/ride-A     a sample graded from recorded bars (no network)
    POST /sample/ride-A/live    the same sample on bars fetched from Coingecko now
    POST /grade             fills read on chain, bars fetched from Coingecko, the report
    GET  /health            "ok pro" or "ok keyless"

The Coingecko key (COINGECKO_PRO_KEY) and the Solana RPC URL (SOLANA_RPC_URL) are read from the
environment and never appear on a page, in an error or in a log line. Signatures and rulebooks
are not stored: the only thing kept is a cache of bars, keyed by a hash of (mint, buy, sale).
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs

from grader import solana
from grader.coingecko import Client, CoingeckoError
from grader.grade import (PAGE_CSS, Market, fetch_market, grade, load_market, render_html,
                          ride_from_source, save_market)

ROOT = Path(os.environ.get("GRADER_ROOT") or Path(__file__).resolve().parent.parent)
SAMPLES = ("ride-C", "ride-A", "ride-B")
MAX_BODY = 256 * 1024     # bytes a POST may carry
TIMEOUT = 120             # seconds a grade may take before the page gives up on it
MAX_JOBS = 4              # grades running at once, across everyone
SOURCE = "https://github.com/Chi-Square/rulebook-grader"


class Busy(Exception):
    """A grade that cannot start now: (status, message)."""


# --- grading ------------------------------------------------------------------------------

def cache_dir() -> Path:
    return Path(os.environ.get("GRADER_CACHE") or ROOT / "cache")


def cache_key(ride: dict) -> str:
    """Bars depend on the token and the two times only, so that is all the key holds."""
    raw = f"{ride['mint']}|{ride['buy']['at']}|{ride['sale']['at']}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def market_for(ride: dict, client: Client) -> Market:
    folder = cache_dir() / cache_key(ride)
    if (folder / "bars.json").exists():
        try:
            return load_market(folder)
        except (OSError, ValueError, KeyError, TypeError):
            pass   # a half-written entry: fetch again
    m = fetch_market(ride, client)
    try:
        save_market(m, folder)
    except OSError:
        pass       # a read-only disk only costs the cache
    return m


def number(form: dict, name: str) -> float | None:
    raw = form.get(name, "").strip().replace(",", "")
    if not raw:
        return None
    try:
        x = float(raw)
    except ValueError:
        raise ValueError(f"the {name} is not a number: {raw[:20]!r}") from None
    if not x > 0:
        raise ValueError(f"the {name} must be a price above zero")
    return x


def grade_form(form: dict, rpc=None, client=None) -> str:
    """The report page for one submitted form. Raises ValueError, solana.ChainError or CoingeckoError."""
    buy, sale = form.get("buy_sig", "").strip(), form.get("sale_sig", "").strip()
    if not buy or not sale:
        raise ValueError("both signatures are needed: the buy's and the sale's")
    try:
        src = json.loads(form.get("rulebook", ""))
    except ValueError as e:
        raise ValueError(f"the rulebook box is not JSON ({e.msg}, line {e.lineno} column {e.colno})") from None
    a = SimpleNamespace(buy_sig=buy, sale_sig=sale, stop=number(form, "stop"), target=number(form, "target"),
                        plan_written_at=None, id="your-trade", ticker=None,
                        wallet=form.get("wallet", "").strip() or None, tx=None, tx_record=None, bars=None)
    client = client or Client()
    ride = ride_from_source(src, a, what="the rulebook box", rpc=rpc, client=client)
    return with_back(render_html(grade(ride, market_for(ride, client))))


def sample_ride(name: str) -> dict:
    return json.loads((ROOT / "samples" / f"{name}.json").read_text())


@lru_cache(maxsize=None)
def sample_page(name: str) -> str:
    r = grade(sample_ride(name), load_market(ROOT / "tests" / "fixtures" / name))
    again = (f"<form class=again method=post action=/sample/{name}/live>"
             "<button>Grade it again on live Coingecko data</button></form>")
    return with_back(render_html(r), "A sample ride, graded from Coingecko bars recorded when it was first graded.",
                     again)


def live_sample_page(name: str, client=None) -> str:
    """The same sample, on bars fetched from Coingecko now (never the recording, never the cache)."""
    ride = sample_ride(name)
    m = fetch_market(ride, client or Client())
    try:
        save_market(m, cache_dir() / cache_key(ride))
    except OSError:
        pass
    note = (f"A sample ride, graded on bars fetched from Coingecko just now "
            f"({time.strftime('%b %-d %H:%M UTC', time.gmtime())}).")
    return with_back(render_html(grade(ride, m)), note)


TOP_CSS = ("a{color:inherit}.again{display:inline}.again button{font:inherit;font-size:12.5px;color:inherit;"
           "background:none;border:0;padding:0;text-decoration:underline;cursor:pointer}")


def with_back(page: str, note: str = "", extra: str = "") -> str:
    top = ("<p class=small><a href=/>← Grade another trade</a>"
           + (f" · <span class=muted>{html.escape(note)}</span>" if note else "")
           + (f" · {extra}" if extra else "") + "</p>")
    return page.replace("</style>", TOP_CSS + "</style>", 1).replace("<main>", "<main>" + top, 1)


def scrub(msg: str) -> str:
    """Belt and braces: no error text leaves with the key or the RPC URL in it."""
    for var in ("COINGECKO_PRO_KEY", "SOLANA_RPC_URL"):
        v = os.environ.get(var, "").strip()
        if len(v) >= 6:
            msg = msg.replace(v, "…")
    return msg


# --- pages --------------------------------------------------------------------------------

FORM_CSS = """
label{display:block;font-weight:600;margin:12px 0 4px}label .muted{font-weight:400}
input,textarea{width:100%;font:13px ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--ink);
background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:8px}
textarea{height:300px;resize:vertical}.row{display:flex;gap:16px}.row>div{flex:1}
button{margin-top:14px;font:inherit;font-weight:600;padding:9px 18px;border-radius:6px;border:1px solid var(--ink);
background:var(--ink);color:var(--card);cursor:pointer}
a{color:inherit}.samples{display:flex;flex-wrap:wrap;gap:8px 24px}
details{margin-top:10px}summary{cursor:pointer;color:var(--muted)}
"""


def page(title: str, body: str) -> str:
    return ("<!DOCTYPE html>\n<html lang=en><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width, initial-scale=1'>"
            f"<title>{html.escape(title)}</title><style>{PAGE_CSS}{FORM_CSS}</style></head>"
            f"<body><main>{body}</main></body></html>\n")


@lru_cache(maxsize=1)
def starter_rulebook() -> str:
    """A short rulebook for the box, made only of lines the bars settle on any token (and one they
    cannot, to show "not read"): an example to edit, not a requirement."""
    try:
        return (ROOT / "samples" / "starter-rulebook.json").read_text().strip()
    except OSError:
        return '{"rulebook": {"name": "My rules", "lines": []}}'


def index_page() -> str:
    e = html.escape
    samples = "".join(f"<a href=/sample/{n}>Trade {n[-1]}</a>" for n in SAMPLES)
    return page("Rulebook grader", f"""
<h1>Did the trade follow its rules?</h1>
<p class=muted>Give a Solana buy and its sale, and the rulebook the trade was meant to follow. Each rule is
graded on Coingecko on-chain bars: followed, not followed, not read, or does not apply.</p>
<section class=card><p class=lbl>Samples</p><div class=samples>{samples}</div>
<p class="small muted">Three real trades, graded from recorded bars. Trade C's rulebook was stamped before the buy.</p></section>
<form class=card method=post action=/grade>
<h2>Grade a trade</h2>
<p class="small muted">One buy and one sale of a Solana token, paid in USDC, USDT or SOL (SOL is
counted in dollars at that minute), the sale no bigger than the buy. The token needs pools Coingecko tracks.</p>
<label for=buy_sig>Buy transaction signature</label>
<input id=buy_sig name=buy_sig required autocomplete=off spellcheck=false>
<label for=sale_sig>Sale transaction signature</label>
<input id=sale_sig name=sale_sig required autocomplete=off spellcheck=false>
<div class=row><div><label for=stop>Plan stop <span class=muted>(optional)</span></label>
<input id=stop name=stop inputmode=decimal></div>
<div><label for=target>Plan target <span class=muted>(optional)</span></label>
<input id=target name=target inputmode=decimal></div></div>
<label for=rulebook>Rulebook <span class=muted>(JSON; edit the numbers and words, or paste your own)</span></label>
<textarea id=rulebook name=rulebook spellcheck=false>{e(starter_rulebook())}</textarea>
<details><summary>What a line can check</summary><ul class=small>
<li><code>rsi</code>: RSI 14 at the buy on <code>5m</code>, <code>1h</code> or <code>4h</code>, with <code>op</code> (&lt; &lt;= &gt; &gt;=) and <code>threshold</code>.</li>
<li><code>stop</code>: never traded below <code>pct_below_entry</code>% under the buy (or a <code>price</code>; the Plan stop box wins). Add <code>"basis": "daily close"</code> to read UTC daily closes.</li>
<li><code>target</code>: sold at or above <code>pct_above_entry</code>% over the buy (or a <code>price</code>; the Plan target box wins).</li>
<li><code>held</code>: hours from buy to sale, with <code>op</code> and <code>hours</code>.</li>
<li>No <code>kind</code>: the line is shown as not read. Bars cannot settle it, and the grade says so.</li>
</ul></details>
<details><summary>Wallet</summary>
<label for=wallet>Trader's wallet <span class=muted>(optional: checks that each swap went the way its box says; never kept)</span></label>
<input id=wallet name=wallet autocomplete=off spellcheck=false></details>
<button type=submit>Grade</button>
<p class="small muted">A grade takes up to a minute. Signatures and rulebooks are not kept.</p>
</form>
<footer><b>Data by Coingecko API</b> · <a href={SOURCE}>Source</a></footer>""")


def error_page(status: int, message: str) -> str:
    return page("Cannot grade", f"<p class=small><a href=/>← Back</a></p><div class='rc-warn err'>"
                f"<b>Cannot grade this trade</b><ul><li>{html.escape(message)}</li></ul></div>")


# --- the server ---------------------------------------------------------------------------

class Grader:
    """Who is grading right now: one grade per address, MAX_JOBS in all. A grade that outlives
    TIMEOUT keeps its slot until it really ends."""

    def __init__(self, jobs: int = MAX_JOBS, timeout: float = TIMEOUT, rpc=None, client=None):
        self.pool = ThreadPoolExecutor(max_workers=jobs)
        self.slots = threading.BoundedSemaphore(jobs)
        self.lock = threading.Lock()
        self.busy: set[str] = set()
        self.timeout = timeout
        self.rpc, self.client = rpc, client

    def run(self, who: str, fn, *args) -> str:
        """fn(*args) in the pool, for `who`: the page it returns, or Busy."""
        with self.lock:
            if who in self.busy:
                raise Busy(429, "One grade at a time: wait for the last one to finish.")
            if not self.slots.acquire(blocking=False):
                raise Busy(503, "The grader is busy. Try again in a minute.")
            self.busy.add(who)

        def done(_):
            with self.lock:
                self.busy.discard(who)
            self.slots.release()

        job = self.pool.submit(fn, *args)
        job.add_done_callback(done)
        try:
            return job.result(timeout=self.timeout)
        except FutureTimeout:
            raise Busy(504, "The grade took longer than two minutes. Try again shortly: "
                            "the bars fetched so far are kept.") from None


class Handler(BaseHTTPRequestHandler):
    server_version = "rulebook-grader"
    sys_version = ""
    timeout = 30          # seconds a client may take to send its request
    grader: Grader = None  # set by serve()

    HEADERS = {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
                                          "base-uri 'none'; frame-ancestors 'none'",
               "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}

    def send(self, status: int, body: str, ctype: str = "text/html; charset=utf-8", cache: bool = False):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=300" if cache else "no-store")
        for k, v in self.HEADERS.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def client_ip(self) -> str:
        if os.environ.get("FLY_APP_NAME"):   # behind Fly's proxy: its header names the visitor
            return self.headers.get("Fly-Client-IP", "") or self.client_address[0]
        return self.client_address[0]

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            self.send(200, index_page(), cache=True)
        elif path == "/health":
            self.send(200, f"ok {Client().mode}\n", "text/plain; charset=utf-8")
        elif path.startswith("/sample/") and path[8:] in SAMPLES:
            self.send(200, sample_page(path[8:]), cache=True)
        else:
            self.send(404, error_page(404, "No such page."))

    do_HEAD = do_GET

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        live = path.startswith("/sample/") and path.endswith("/live") and path[8:-5] in SAMPLES
        if path != "/grade" and not live:
            return self.send(404, error_page(404, "No such page."))
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self.send(411, error_page(411, "The form came without a length."))
        if size < 0 or size > MAX_BODY:
            self.close_connection = True
            return self.send(413, error_page(413, "The form is too big: a rulebook up to 256 KiB."))
        try:
            raw = self.rfile.read(size).decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return self.send(400, error_page(400, "The form could not be read."))
        form = {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}
        t0 = time.monotonic()
        try:
            g = self.grader
            job = (live_sample_page, path[8:-5], g.client) if live else (grade_form, form, g.rpc, g.client)
            body = g.run(self.client_ip(), *job)
        except Busy as e:
            status, msg = e.args
            return self.send(status, error_page(status, msg))
        except (ValueError, KeyError, TypeError, solana.ChainError, CoingeckoError) as e:
            self.log_message("grade refused: %s", type(e).__name__)
            msg = f"a field is missing: {e}" if isinstance(e, KeyError) else str(e) or type(e).__name__
            return self.send(422, error_page(422, scrub(msg)))
        except Exception as e:    # noqa: BLE001  never a traceback on the page
            self.log_message("grade failed: %s", type(e).__name__)
            return self.send(500, error_page(500, "Something went wrong grading this ride."))
        self.log_message("graded in %.1fs", time.monotonic() - t0)
        self.send(200, body)

    def log_message(self, fmt, *args):
        """Method, path and status only: no address, no query."""
        sys.stderr.write(time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime()) + (fmt % args) + "\n")

    def log_request(self, code="-", size="-"):
        self.log_message("%s %s %s", self.command, self.path.split("?", 1)[0], code)


def serve(host: str | None = None, port: int | None = None) -> None:
    host = host or os.environ.get("HOST", "127.0.0.1")
    port = port or int(os.environ.get("PORT", "8000"))
    Handler.grader = Grader()
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    print(f"rulebook-grader web on http://{'localhost' if host in ('127.0.0.1', '0.0.0.0') else host}:{port} "
          f"(Coingecko {Client().mode})", file=sys.stderr)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    serve()
