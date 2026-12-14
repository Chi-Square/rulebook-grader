"""The web page: paste two Solana transaction signatures and a rulebook, get the grade.

Standard library only (http.server), no script on any page. A grade that takes more than a moment
is streamed: a progress page first, its steps as they happen, then the report. Run it with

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
import queue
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
from grader.grade import (EYEBROW, FOOT, PAGE_CSS, Market, fetch_market, grade, load_market, render_html,
                          ride_from_source, save_market)

ROOT = Path(os.environ.get("GRADER_ROOT") or Path(__file__).resolve().parent.parent)
SAMPLES = ("ride-C", "ride-A", "ride-B", "trade-D")
MAX_BODY = 256 * 1024     # bytes a POST may carry
TIMEOUT = 120             # seconds a grade may take before the page gives up on it
MAX_JOBS = 4              # grades running at once, across everyone
GRACE = 1.0               # seconds to wait for a grade before showing the progress page instead
SOURCE = "https://github.com/Chi-Square/rulebook-grader"


class Busy(Exception):
    """A grade that cannot start now: (status, message)."""


# --- grading ------------------------------------------------------------------------------

def cache_dir() -> Path:
    return Path(os.environ.get("GRADER_CACHE") or ROOT / "cache")


def cache_key(ride: dict) -> str:
    """Bars depend on the token and the two times only, so that is all the key holds."""
    raw = f"{ride['mint']}|{ride['buy']['at']}|{(ride.get('sale') or {}).get('at')}"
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


def quiet(step: str, pct: int) -> None:
    """Where a grade reports its steps when no one is watching."""


def grade_form(form: dict, rpc=None, client=None, say=quiet) -> str:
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
    say("Reading the buy and the sale from Solana", 15)
    ride = ride_from_source(src, a, what="the rulebook box", rpc=rpc, client=client)
    say(f"Fetching {ride.get('ticker') or 'the token'}'s price bars from Coingecko", 50)
    market = market_for(ride, client)
    say(f"Grading {len(ride['rulebook']['lines'])} rules", 90)
    return with_back(render_html(grade(ride, market)))


def build_tag() -> str:
    """A short tag that changes whenever the code or the samples change. Sample links carry it, so a
    browser never shows a page it kept from an older build: the new address has no saved copy."""
    h = hashlib.sha256()
    for f in sorted([*(ROOT / "grader").glob("*.py"), *(ROOT / "samples").glob("*.json")]):
        h.update(f.read_bytes())
    return h.hexdigest()[:8]


BUILD = build_tag()


def sample_ride(name: str) -> dict:
    return json.loads((ROOT / "samples" / f"{name}.json").read_text())


@lru_cache(maxsize=None)
def sample_page(name: str) -> str:
    r = grade(sample_ride(name), load_market(ROOT / "tests" / "fixtures" / name))
    again = (f"<form class=again method=post action=/sample/{name}/live>"
             "<button>Regrade with live data</button></form>")
    return with_back(render_html(r), "Sample trade · based on a saved Coingecko snapshot",
                     again)


def live_sample_page(name: str, client=None, say=quiet) -> str:
    """The same sample, on bars fetched from Coingecko now (never the recording, never the cache)."""
    ride = sample_ride(name)
    say(f"Fetching {ride.get('ticker') or 'the token'}'s price bars from Coingecko", 30)
    m = fetch_market(ride, client or Client())
    say("Grading the rules", 90)
    try:
        save_market(m, cache_dir() / cache_key(ride))
    except OSError:
        pass
    note = (f"Sample trade · graded on bars fetched from Coingecko just now "
            f"({time.strftime('%b %-d %H:%M UTC', time.gmtime())})")
    return with_back(render_html(grade(ride, m)), note)


TOP_CSS = (".snap{display:flex;flex-wrap:wrap;align-items:center;gap:4px 14px;margin:12px 0 0;font-size:13px;"
           "color:var(--muted)}.again{display:inline}.again button{font:inherit;font-size:13px;"
           "color:var(--accent);background:none;border:1px solid var(--accent);border-radius:6px;padding:2px 10px;"
           "cursor:pointer}.next{text-align:center;margin:22px 0 0}.next a{display:inline-block;font-weight:600;"
           "text-decoration:none;color:var(--accent-ink);background:var(--accent);border-radius:8px;padding:9px 18px}")


def with_back(page: str, note: str = "", extra: str = "") -> str:
    """Three actions, each in its own place: back (top), what the grade is based on and the
    regrade button (under the result), grade another trade (bottom)."""
    page = page.replace("</style>", TOP_CSS + "</style>", 1)
    page = page.replace("<main>", "<main><div class=back><a href=/>← Back to trades</a></div>", 1)
    if note or extra:
        i = page.find("</div>", page.find("<p class=result>"))
        if i > 0:
            page = page[:i] + f"<div class=snap><span>{html.escape(note)}</span>{extra}</div>" + page[i:]
    return page.replace("</main>", "<p class=next><a href=/>Grade another trade</a></p></main>", 1)


def scrub(msg: str) -> str:
    """Belt and braces: no error text leaves with the key or the RPC URL in it."""
    for var in ("COINGECKO_PRO_KEY", "SOLANA_RPC_URL"):
        v = os.environ.get(var, "").strip()
        if len(v) >= 6:
            msg = msg.replace(v, "…")
    return msg


# --- pages --------------------------------------------------------------------------------

FORM_CSS = """
.kinds{display:inline-flex;flex-wrap:wrap;border:1px solid var(--line);border-radius:8px;overflow:hidden;
background:var(--card)}
.kinds a{padding:6px 16px;font-weight:550;font-size:14px;color:var(--ink);text-decoration:none}
.kinds a+a{border-left:1px solid var(--line)}.kinds a:hover{background:var(--accent);color:var(--accent-ink)}
.kinds a:first-child{background:var(--ok-bg)}
.lead{font-size:14px;margin:0 0 12px}
.try{font-weight:600}
.filled{display:flex;flex-wrap:wrap;gap:4px 12px;align-items:baseline;border:1px solid var(--line);
border-left:3px solid var(--accent);border-radius:var(--radius-s);padding:7px 12px;font-size:14px;margin:0 0 12px}
.filled a{margin-left:auto;font-size:13px;color:var(--muted)}
.samples{display:flex;flex-wrap:wrap;align-items:center;gap:8px 14px;margin:0 0 14px}
.samples .small{margin:0}
main>form>.card{padding:13px 16px}
.step .sh{display:flex;align-items:center;gap:8px;margin:0 0 10px}
.sn{color:var(--muted);font-weight:500;font-size:12px;font-variant-numeric:tabular-nums}
.st{font-size:13px;font-weight:700;text-transform:uppercase;letter-spacing:.06em}
.tag{font-size:11px;font-weight:600;color:var(--muted);border:1px solid var(--line);border-radius:var(--radius-s);
padding:0 6px;margin-left:auto}
.why{font-size:13px;color:var(--muted);margin:-4px 0 10px}
label{display:flex;flex-direction:column;gap:4px;font-size:14px;font-weight:550;color:var(--ink);margin:0 0 12px}
label .hint{font-size:12px;font-weight:400;color:var(--muted)}
.side{display:inline-block;font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;
border:1px solid currentColor;border-radius:var(--radius-s);padding:0 5px;margin-right:6px;vertical-align:1px}
.side.buy{color:var(--ok)}.side.sale{color:var(--warn)}
input,textarea{width:100%;font:13px ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--ink);
background:var(--card);border:1px solid var(--line);border-radius:var(--radius-s);padding:7px 10px}
input:user-invalid{border-color:var(--err)}
textarea{height:300px;resize:vertical}.row{display:flex;flex-wrap:wrap;gap:0 16px}.row>label{flex:1;min-width:160px}
.unit{display:flex;align-items:center;border:1px solid var(--line);border-radius:var(--radius-s);background:var(--card)}
.unit input{border:0}.unit span{padding:0 10px;font-size:12px;color:var(--muted)}
:focus-visible{outline:2px solid var(--accent);outline-offset:1px}
button.primary{font:inherit;font-weight:600;padding:8px 20px;border-radius:var(--radius-s);cursor:pointer;
border:1px solid var(--accent);background:var(--accent);color:var(--accent-ink)}
.go{display:flex;flex-wrap:wrap;align-items:center;gap:8px 14px;margin:2px 0 0}.go p{margin:0}
form .go{position:sticky;bottom:0;z-index:1;background:var(--bg);border-top:1px solid var(--line);
padding:10px 0;margin:0}
details{margin-top:8px;font-size:14px}summary{cursor:pointer;color:var(--muted);font-weight:550}
summary:hover{color:var(--ink)}details ul{margin:6px 0;padding-left:18px}
details h3{font-size:13px;margin:12px 0 2px}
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


def top(title: str, sub: str) -> str:
    return (f"<div class=top><p class=eyebrow>{EYEBROW}</p><h1>{title}</h1>"
            f"<p class=sub>{sub}</p></div>")


def live_pair() -> tuple[str, str] | None:
    """A real buy and sale the page offers to fill in (TRY_BUY_SIG, TRY_SALE_SIG), so a visitor
    without trades of their own can grade one live. Kept out of the repo: set where the site runs."""
    try:
        pair = tuple(solana.check_signature(os.environ.get(v, "")) for v in ("TRY_BUY_SIG", "TRY_SALE_SIG"))
    except solana.ChainError:
        return None
    return pair


def starter_count() -> int:
    try:
        return len(json.loads(starter_rulebook())["rulebook"]["lines"])
    except (ValueError, KeyError, TypeError):
        return 0


def index_page(fill: tuple[str, str] | None = None) -> str:
    """The form; `fill` puts a buy and a sale signature in its boxes."""
    e = html.escape
    samples = "".join(f"<a href=/sample/{n}?v={BUILD}>Trade {n[-1]}</a>" for n in SAMPLES)
    try_it = "<a class=try href=/try>Try a live trade →</a>" if live_pair() else ""
    buy_v, sale_v = (f" value={e(fill[0])}", f" value={e(fill[1])}") if fill else ("", "")
    filled = ("<p class=filled><span><b>Example loaded:</b> the author's own Jupiter Perps SOL long, two real "
              "Solana transactions. Press <b>Grade trade →</b> to read it live.</span>"
              "<a href=/>Clear example</a></p>") if fill else ""
    n = starter_count()
    return page("Rulebook grader", top("Did the trade follow its rules?",
                "Give a Solana trade and the rulebook it was meant to follow. Each rule is graded on "
                "Coingecko on-chain bars: followed, not followed, not read, or does not apply.") + f"""
<div class=samples><nav class=kinds aria-label="Sample trades">{samples}</nav>
<p class="small muted">Four real trades, graded from recorded bars. Start with trade C: its rulebook was written before the buy.</p>
{try_it}</div>
<form method=post action=/grade>
<section class="card step"><div class=sh><span class=sn>1</span><span class=st>The trade</span></div>
<p class=lead>Paste the buy and the sale. Works for a Solana swap, or a Jupiter Perps long on SOL, ETH or BTC.</p>
{filled}<label for=buy_sig><span><span class="side buy">Buy</span>Buy transaction</span>
<input id=buy_sig name=buy_sig required minlength=80 maxlength=90 autocomplete=off spellcheck=false{buy_v}>
<span class=hint>A signature, 87 or 88 letters and digits. Perps: the transaction that opened the position.</span></label>
<label for=sale_sig><span><span class="side sale">Sale</span>Sale transaction</span>
<input id=sale_sig name=sale_sig required minlength=80 maxlength=90 autocomplete=off spellcheck=false{sale_v}>
<span class=hint>Perps: the one that closed it, by hand, stop-loss or take-profit.</span></label>
<details id=trades><summary>Help and supported trades</summary>
<h3>Where to find a signature</h3>
<ul class=small>
<li><b>Phantom or Solflare:</b> open Activity, tap the trade, then <i>View on Solscan</i>. The signature
is the long code after <code>/tx/</code> in the address bar.</li>
<li><b>Jupiter:</b> open your trade history (perps: the position's history), and press the link
beside the trade; it opens Solscan on the transaction.</li>
<li><b>Solscan:</b> search your wallet address, find the trade under Transactions, and copy its signature.</li>
<li>The buy goes in the first box, the sale in the second.</li>
</ul>
<h3>Which trades can be graded</h3>
<ul class=small>
<li><b>Swap:</b> one buy and one later sale of the same Solana token, the sale no bigger than the buy,
each paid in USDC, USDT or SOL, from any swap app. A route through SOL counts as one swap.
The token needs pools Coingecko tracks.</li>
<li>A fee or profit split taken inside the same transaction (it is left out of the price).</li>
<li><b>Jupiter Perps long</b> on SOL, ETH or BTC: the transaction that opened it and the one that
closed it. Priced at the oracle price Jupiter logged.</li></ul>
<h3>Refused, never guessed</h3><ul class=small>
<li>A route through another token, for example token → JUP → USDC. In Jupiter, turn on
<i>Direct route only</i> (or route through SOL) and the swap can be read.</li>
<li>Two different tokens swapped in one transaction.</li>
<li>A token paid for with another token (bought with JUP or BONK, say): it has no dollar price here.</li>
<li>A failed transaction, a buy and a sale of different tokens, a sale before its buy, or a sale larger than its buy.</li>
<li>A fill more than 2% outside the pools' 5-minute bar on Coingecko.</li>
<li>A Jupiter Perps short, or a perps order request that a keeper had not yet filled
(give the transaction that filled it).</li><li>Anything else that is not a swap: other perps apps, lending, liquidity deposits, transfers.</li></ul></details>
<details><summary>Check the trader's wallet</summary>
<label for=wallet>Wallet address <span class=hint>Optional. Checks that each swap went the way its box says; never kept.</span>
<input id=wallet name=wallet autocomplete=off spellcheck=false></label></details></section>
<section class="card step"><div class=sh><span class=sn>2</span><span class=st>The plan</span>
<span class=tag>optional</span></div>
<p class=why>Needed only to grade the plan's own stop and target.</p>
<div class=row><label for=stop>Stop price
<span class=unit><input id=stop name=stop inputmode=decimal><span>USD</span></span></label>
<label for=target>Target price
<span class=unit><input id=target name=target inputmode=decimal><span>USD</span></span></label></div></section>
<section class="card step"><div class=sh><span class=sn>3</span><span class=st>The rulebook</span>
<span class=tag>JSON</span></div>
<label for=rulebook>Starter rulebook{f" · {n} rules" if n else ""}
<span class=hint>An example to edit: change the numbers and words, or paste your own.</span>
<textarea id=rulebook name=rulebook spellcheck=false>{e(starter_rulebook())}</textarea></label>
<details><summary>What a line can check</summary><ul class=small>
<li><code>rsi</code>: RSI 14 at the buy on <code>5m</code>, <code>1h</code> or <code>4h</code>, with <code>op</code> (&lt; &lt;= &gt; &gt;=) and <code>threshold</code>.</li>
<li><code>stop</code>: never traded below <code>pct_below_entry</code>% under the buy (or a <code>price</code>; the plan's stop wins). Add <code>"basis": "daily close"</code> to read UTC daily closes.</li>
<li><code>target</code>: sold at or above <code>pct_above_entry</code>% over the buy (or a <code>price</code>; the plan's target wins).</li>
<li><code>held</code>: hours from buy to sale, with <code>op</code> and <code>hours</code>.</li>
<li><code>fill</code>: the buy (an entry line) or the sale (an exit line) sat within 2% of the pools' 5-minute bar. The same check refuses the whole grade past 2%.</li>
<li><code>private</code>: a <code>verdict</code> and <code>evidence</code> read by your own tool, passed through and counted as read privately.</li>
<li>No <code>kind</code>: the line is shown as not read. Bars cannot settle it, and the grade says so.</li>
</ul></details></section>
<div class=go><button type=submit class=primary>Grade trade →</button>
<p class="small muted">Up to a minute. Signatures and rulebooks are not kept.</p></div>
</form>
<footer><b>Data by Coingecko API</b> · <a href={SOURCE}>Source</a></footer>{FOOT}""")


def error_page(status: int, message: str) -> str:
    return page("Cannot grade", "<p class=back><a href=/>← Back</a></p>"
                + top("Cannot grade this trade", "Check the signatures and the rulebook, then try again. "
                      "<a href=/#trades>Which trades can be graded</a>")
                + f"<div class='rc-warn err'><b>What went wrong</b><ul><li>{html.escape(message)}</li></ul></div>"
                + FOOT)


WAIT_CSS = """
.wait .bar{height:6px;border-radius:3px;background:var(--line);overflow:hidden;margin:14px 0 12px}
.wait .bar i{display:block;height:100%;width:4%;background:var(--brand);transition:width .8s ease-out;
background-image:linear-gradient(90deg,transparent,rgba(255,255,255,.35),transparent);background-size:200px 100%;
background-repeat:no-repeat;animation:shine 1.4s linear infinite}
@keyframes shine{from{background-position:-200px 0}to{background-position:calc(100% + 200px) 0}}
.wait ol{list-style:none;margin:0;padding:0;font-size:14px}
.wait li{padding:4px 0;color:var(--muted)}.wait li::before{content:"✓";color:var(--ok);margin-right:8px}
.wait li:last-child{color:var(--ink);font-weight:550}
.wait li:last-child::before{content:"";display:inline-block;width:8px;height:8px;border-radius:50%;
background:var(--amber);margin:0 10px 1px 2px;animation:pulse 1s ease-in-out infinite alternate}
@keyframes pulse{from{opacity:.25}to{opacity:1}}
@media (prefers-reduced-motion:reduce){.wait .bar i,.wait li:last-child::before{animation:none}}
"""


def wait_head(title: str) -> str:
    """The top of a streamed grade: the page so far, a bar and an empty step list (the steps follow)."""
    return ("<!DOCTYPE html>\n<html lang=en><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width, initial-scale=1'>"
            f"<title>Rulebook grader</title><style>{PAGE_CSS}{FORM_CSS}{WAIT_CSS}</style></head>"
            "<body><main class=wait>" + top(f"{html.escape(title)}…", "Up to a minute. Keep this page open.")
            + "<section class=card><div class=bar><i></i></div><ol>"
            + " " * 1024)   # past the first kilobyte, so every browser starts drawing now


def wait_step(step: str, pct: int) -> str:
    # the style rides inside the <li>, so the step running now stays the list's last child
    return f"<li>{html.escape(step)}<style>.wait .bar i{{width:{max(4, min(pct, 100))}%}}</style></li>"


def wait_tail(page: str) -> str:
    """The finished page, put after the progress: its own style and its <main>, the progress hidden."""
    css = page.split("<style>", 1)[1].split("</style>", 1)[0]
    main = page.split("<main>", 1)[1].rsplit("</main>", 1)[0]
    return (f"</ol></section></main><style>{css}main.wait{{display:none}}</style>"
            f"<main>{main}</main></body></html>\n")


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

    def run(self, who: str, fn, *args, **kw) -> str:
        """fn(*args) in the pool, for `who`: the page it returns, or Busy."""
        return self.wait(self.start(who, fn, *args, **kw))

    def start(self, who: str, fn, *args, **kw):
        """fn(*args) started in the pool for `who`, as a future; Busy if it cannot start now."""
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

        job = self.pool.submit(fn, *args, **kw)
        job.add_done_callback(done)
        return job

    def wait(self, job, timeout: float | None = None) -> str:
        try:
            return job.result(timeout=self.timeout if timeout is None else timeout)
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
        self.send_header("Cache-Control", "no-cache" if cache else "no-store")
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
        elif path == "/try" and live_pair():
            self.send(200, index_page(live_pair()))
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
        g, steps = self.grader, queue.Queue()
        fn, *args = (live_sample_page, path[8:-5], g.client) if live else (grade_form, form, g.rpc, g.client)
        try:
            job = g.start(self.client_ip(), fn, *args, say=lambda step, pct: steps.put((step, pct)))
        except Busy as e:
            status, msg = e.args
            return self.send(status, error_page(status, msg))
        try:
            job.result(timeout=GRACE)
        except FutureTimeout:
            return self.stream(job, steps, t0, "Grading the sample again" if live else "Grading your trade")
        except Exception:         # noqa: BLE001  outcome() reads it
            pass
        self.send(*self.outcome(job, t0))

    def outcome(self, job, t0: float) -> tuple[int, str]:
        """The finished grade as (status, page): the report, or a plain page saying why not."""
        try:
            body = self.grader.wait(job, timeout=0)
        except Busy as e:
            status, msg = e.args
            return status, error_page(status, msg)
        except (ValueError, KeyError, TypeError, solana.ChainError, CoingeckoError) as e:
            self.log_message("grade refused: %s", type(e).__name__)
            msg = f"a field is missing: {e}" if isinstance(e, KeyError) else str(e) or type(e).__name__
            return 422, error_page(422, scrub(msg))
        except Exception as e:    # noqa: BLE001  never a traceback on the page
            self.log_message("grade failed: %s", type(e).__name__)
            return 500, error_page(500, "Something went wrong grading this trade.")
        self.log_message("graded in %.1fs", time.monotonic() - t0)
        return 200, body

    def stream(self, job, steps: queue.Queue, t0: float, title: str) -> None:
        """A slow grade: the progress page now, each step as it starts, then the report (or why not)
        in the same response. The status is 200 by then; the page says what happened."""
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        for k, v in self.HEADERS.items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(wait_head(title).encode())
            self.wfile.flush()
            while True:
                try:
                    step, pct = steps.get(timeout=0.25)
                    self.wfile.write(wait_step(step, pct).encode())
                    self.wfile.flush()
                    continue
                except queue.Empty:
                    pass
                if job.done():
                    break
                if time.monotonic() - t0 > self.grader.timeout:
                    break
            if job.done():
                status, body = self.outcome(job, t0)
            else:
                status, body = 504, error_page(504, "The grade took longer than two minutes. Try again "
                                                    "shortly: the bars fetched so far are kept.")
            self.wfile.write(wait_tail(body).encode())
            self.wfile.flush()
        except OSError:
            pass                  # the reader left; the grade finishes and frees its slot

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
