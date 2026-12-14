"""Grade one ride against its rulebook.

Four states only: followed ✓ · not followed ✗ · not read ? · does not apply –
Integrity first: a fill more than 2% outside its bar's range refuses the ride. A rulebook
stamped after the buy, or a plan written after the sale, is graded all the same, under a
note saying the trade was not made under those rules.

A ride with `sale: null` is open (a DCA agent's buy, held): only the buy is checked, the entry lines
are read as usual, and the lines that need a sale (stop, target, held, an exit line with no kind)
are not read while it is open.

Every verdict the grader makes is decided on Coingecko on-chain bars: the token's busiest
USDC pools on Solana, merged per bar. The grader never reads a rule's prose: each line carries
a `kind` set by hand, and a line without one is not read. A `fill` line is graded by the fill check. A `private` line carries a verdict the
author's private tool read from data the bars do not hold; it is passed through, marked so, and
counted apart as "read privately", never as the grader's own.
"""

from __future__ import annotations

import argparse
import html
import json
import math
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from grader.coingecko import POOLS, Bar, Client, CoingeckoError, merge_pools
from grader import solana

FOLLOWED, NOT_FOLLOWED, NOT_READ, NA = "followed", "not followed", "not read", "does not apply"
GLYPH = {FOLLOWED: "✓", NOT_FOLLOWED: "✗", NOT_READ: "?", NA: "–"}
PRIVATE, READ_PRIVATELY = "private", "read privately"
PRIVATE_NOTE = " (read by the author's private tool, not by these bars)"

GAP_MAX = 0.02        # a fill more than 2% outside its bar refuses the ride
PRICE_TOL = 0.0005    # rounding between a fill and its bar's print
MINUTE = 60           # 1-minute bars: the stop inside the buy's and the sale's 5-minute bars
BAR = 300             # 5-minute bars: the fills, the stop, the hour holding the buy, RSI on 5m
HOUR = 3600
DAY = 24 * HOUR       # UTC days: the daily close a stop line may name
WARM_HOURS = 250      # hourly bars before the buy: 60+ four-hour bars for RSI
WARM_M5_HOURS = 24    # 5-minute bars before the buy's hour: 288 bars for RSI on 5m
RSI_N = 14
FRAMES = {"5m": BAR, "1h": HOUR, "4h": 4 * HOUR}
BASES = ("low", "daily close")   # what a stop line reads: the lowest print while held, or each UTC day's close
OPS = {"<": lambda a, b: a < b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b, ">=": lambda a, b: a >= b}
OP_WORDS = {"<": "under", "<=": "at most", ">": "over", ">=": "at least"}

CREDIT = {"pro": "Data by Coingecko API", "keyless": "Data by Coingecko API (GeckoTerminal, keyless)"}


# --- time ---------------------------------------------------------------------------------

def ts(s: str) -> int:
    """ISO time to unix seconds. A time with no zone is read as UTC, never as the machine's clock."""
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return int(d.timestamp())


def iso(t: int) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def when(t: int) -> str:
    """Nov 9 07:45 UTC"""
    d = datetime.fromtimestamp(t, timezone.utc)
    return f"{d:%b} {d.day} {d:%H:%M} UTC"


def day(t: int) -> str:
    d = datetime.fromtimestamp(t, timezone.utc)
    return f"{d:%b} {d.day}"


def floor(t: int, width: int) -> int:
    return t - t % width


def px(x: float) -> str:
    """Two decimals from 1 up; below 1, four significant digits (JUP 0.2038, BONK 0.000001943)."""
    if x == 0 or not math.isfinite(x) or abs(x) >= 0.99995:
        return f"{x:,.2f}"
    return f"{x:.{3 - math.floor(math.log10(abs(x)))}f}"


def is_open(ride: dict) -> bool:
    """A ride with no sale yet: the position is still held."""
    return ride.get("sale") is None


# --- market data --------------------------------------------------------------------------

@dataclass
class Market:
    source: str                 # "pro" or "keyless": which Coingecko door answered
    pools: list[dict]           # {"name": "meteora MU / USDC …nYF5"}, busiest first
    m5: list[list[Bar]]         # per pool, 5-minute bars, buy's hour to the sale's bar
    h1: list[list[Bar]]         # per pool, hourly bars before the buy's hour
    m1: list[list[Bar]] | None = None   # per pool, 1-minute bars of edges(); None in an older recording


def window(ride: dict) -> tuple[int, int, int, int]:
    """(5m start, 5m end, 1h start, 1h end) of the bars a ride needs: 5-minute bars from
    WARM_M5_HOURS before the buy's hour (RSI on 5m) to the sale's bar, hourly bars before it.
    An open ride ends at the buy's own bar: nothing after the buy is read."""
    buy = ts(ride["buy"]["at"])
    end = buy if is_open(ride) else ts(ride["sale"]["at"])
    h0 = floor(buy, HOUR)
    return h0 - WARM_M5_HOURS * HOUR, floor(end, BAR), h0 - WARM_HOURS * HOUR, h0 - HOUR


def edges(ride: dict) -> list[tuple[int, int]]:
    """The minutes the stop reads instead of the two fill bars: from the buy's minute to the end
    of its 5-minute bar, and from the start of the sale's 5-minute bar to the sale's minute. One
    range when both fills sit in the same 5-minute bar."""
    buy, sale = ts(ride["buy"]["at"]), ts(ride["sale"]["at"])
    b5, s5 = floor(buy, BAR), floor(sale, BAR)
    if b5 == s5:
        return [(floor(buy, MINUTE), floor(sale, MINUTE))]
    return [(floor(buy, MINUTE), b5 + BAR - MINUTE), (s5, floor(sale, MINUTE))]


def fetch_market(ride: dict, client: Client) -> Market:
    s5, e5, s1, e1 = window(ride)
    made_by = ride["buy" if is_open(ride) else "sale"]["at"]
    try:
        pools = client.busiest_pools(ride["mint"], n=POOLS, made_by=made_by)
    except CoingeckoError as e:
        if "no matching pool" not in str(e):
            raise
        # No USDC pool: the token's pools against SOL or anything else; bars are in dollars either way.
        pools = client.busiest_pools(ride["mint"], None, n=POOLS, made_by=made_by)
    m5 = [client.bars_between(p.address, s5, e5, "minute", 5) for p in pools]
    h1 = [client.bars_between(p.address, s1, e1, "hour", 1) for p in pools]
    # An open ride has no stop to read, so no 1-minute bars.
    m1 = None if is_open(ride) else [[b for a, z in edges(ride) for b in client.bars_between(p.address, a, z, "minute", 1)]
                                     for p in pools]
    names = [{"name": f"{p.dex} {p.name} …{p.address[-4:]}"} for p in pools]
    return Market(client.mode, names, m5, h1, m1)


def save_market(m: Market, folder: Path) -> None:
    """Recorded bars for offline grading and tests: pool names only, never a pool address."""
    folder.mkdir(parents=True, exist_ok=True)
    rows = lambda per: [[[b.ts, b.open, b.high, b.low, b.close, b.volume] for b in bars] for bars in per]
    doc = {"source": m.source, "pools": m.pools, "m5": rows(m.m5), "h1": rows(m.h1)}
    if m.m1 is not None:
        doc["m1"] = rows(m.m1)
    (folder / "bars.json").write_text(json.dumps(doc, separators=(",", ":")) + "\n")


def load_market(folder: Path) -> Market:
    doc = json.loads((folder / "bars.json").read_text())
    bars = lambda per: [[Bar(int(r[0]), *map(float, r[1:6])) for r in rows] for rows in per]
    return Market(doc["source"], doc["pools"], bars(doc["m5"]), bars(doc["h1"]),
                  bars(doc["m1"]) if "m1" in doc else None)


# --- measures -----------------------------------------------------------------------------

def bar_at(bars: dict[int, Bar], t: int, width: int = BAR) -> Bar | None:
    return bars.get(floor(t, width))


def fill_check(ride: dict, m5: dict[int, Bar]) -> list[dict]:
    out = []
    for what in ("buy",) if is_open(ride) else ("buy", "sale"):
        f = ride[what]
        t, price = ts(f["at"]), float(f["price"])
        c = {"what": what, "at": f["at"], "price": price, "bar": None, "low": None, "high": None,
             "gap_pct": None, "inside": False, "why": "", "tx": f.get("tx")}
        if f.get("note"):
            c["note"] = f["note"]
        b = bar_at(m5, t)
        if b is None:
            c["why"] = "no pool traded in that 5-minute bar; not checked"
        else:
            c.update(bar=iso(b.ts), low=b.low, high=b.high)
            if b.low * (1 - PRICE_TOL) <= price <= b.high * (1 + PRICE_TOL):
                c.update(inside=True, gap_pct=0.0)
            elif price < b.low:
                c.update(gap_pct=round((price - b.low) / b.low * 100, 3), why="below the pools' low")
            else:
                c.update(gap_pct=round((price - b.high) / b.high * 100, 3), why="above the pools' high")
            if c["gap_pct"] and f.get("size"):
                # Dollars the gap cost on this fill's size: paying above the bar or selling below it
                # costs the trader (positive); the other two ways favour them (negative).
                edge = b.high if price > b.high else b.low
                over = (price - edge) * float(f["size"])
                c.update(size=float(f["size"]), cost_usd=round(over if what == "buy" else -over, 2))
        out.append(c)
    return out


def roll(bars: list[Bar], width: int) -> list[Bar]:
    groups: dict[int, list[Bar]] = {}
    for b in bars:
        groups.setdefault(floor(b.ts, width), []).append(b)
    return [Bar(t, g[0].open, max(b.high for b in g), min(b.low for b in g), g[-1].close,
                sum(b.volume for b in g)) for t, g in sorted(groups.items())]


def rsi(closes: list[float], n: int = RSI_N) -> float | None:
    """Wilder's RSI on the last close (TradingView's ta.rsi): first averages are plain means of
    the first n changes, then avg = (avg × (n−1) + new) / n; 100 when the average loss is 0."""
    if len(closes) <= n:
        return None
    d = [b - a for a, b in zip(closes, closes[1:])]
    up = [max(x, 0.0) for x in d]
    dn = [max(-x, 0.0) for x in d]
    ag, al = sum(up[:n]) / n, sum(dn[:n]) / n
    for k in range(n, len(d)):
        ag = (ag * (n - 1) + up[k]) / n
        al = (al * (n - 1) + dn[k]) / n
    return 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)


def rsi_at_buy(frame: str, buy: int, h1: list[Bar], m5: list[Bar]) -> float | None:
    """RSI 14 on `frame` as known at the buy: hourly history before the buy's hour, then the
    hour holding the buy rebuilt from 5-minute bars up to the buy's own bar, nothing after.
    A wider bar that would start before the WARM_HOURS window is left out, not rolled short.
    On 5m: the 5-minute bars of the WARM_M5_HOURS before the buy's hour, up to the buy's own bar."""
    if frame not in FRAMES:
        return None
    cut, h0 = floor(buy, BAR), floor(buy, HOUR)
    w = FRAMES[frame]
    if w == BAR:
        return rsi([b.close for b in m5 if h0 - WARM_M5_HOURS * HOUR <= b.ts <= cut])
    hours = [b for b in h1 if b.ts < h0] + roll([b for b in m5 if h0 <= b.ts <= cut], HOUR)
    first = -(-(h0 - WARM_HOURS * HOUR) // w) * w   # the first whole `frame` bar of the window
    bars = hours if w == HOUR else roll([b for b in hours if b.ts >= first], w)
    return rsi([b.close for b in bars])


OPEN_NOTE = "Not read: the trade is open, so there is no sale to read this line against."


def verdict(state: str, evidence: str, **numbers) -> dict:
    return {"state": state, "evidence": evidence, **numbers}


NEEDS = {"stop": (), "target": (), "held": ("op", "hours"), "rsi": ("op", "threshold", "frames"), "fill": ()}
PCT = {"stop": "pct_below_entry", "target": "pct_above_entry"}   # a level set from the buy, for any token


def _number(x) -> float | None:
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


def _bad_line(line: dict) -> str | None:
    """Why a hand-set line cannot be measured: a missing field, an unknown op or frame, a number
    that is not one. A line is never allowed to crash the grade; it is not read instead."""
    kind = line.get("kind")
    missing = [f for f in NEEDS.get(kind, ()) if line.get(f) in (None, "", [])]
    if missing:
        return f"Line is missing {', '.join(missing)}."
    if "op" in NEEDS.get(kind, ()) and not (isinstance(line["op"], str) and line["op"] in OPS):
        return f"Op {line['op']!r} is not one of {', '.join(OPS)}."
    if kind == "held" and _number(line["hours"]) is None:
        return "Hours is not a number."
    if kind in PCT and line.get(PCT[kind]) is not None and not (_number(line[PCT[kind]]) or 0) > 0:
        return f"{PCT[kind]} must be a number over 0."
    if kind == "stop" and line.get("pct_below_entry") is not None and _number(line["pct_below_entry"]) >= 100:
        return "pct_below_entry must be under 100: a stop at or below zero can never be hit."
    if kind == "stop" and line.get("basis", "low") not in BASES:
        return f"Basis {line['basis']!r} is not one of {', '.join(BASES)}."
    if kind == "rsi":
        if _number(line["threshold"]) is None:
            return "Threshold is not a number."
        frames = line["frames"]
        if not isinstance(frames, list) or not all(isinstance(f, str) for f in frames):
            return f"Frames must be a list of names from {', '.join(FRAMES)}."
        odd = [f for f in frames if f not in FRAMES]
        if odd:
            return f"Frame {', '.join(odd)} is not one the grader reads ({', '.join(FRAMES)})."
    return None


def private(line: dict, ride: dict) -> dict:
    """A line the author's private tool settled from data the bars do not hold: its verdict is
    carried as given, never checked here. A missing or odd verdict is not read, as any bad kind."""
    given, ev = line.get("verdict"), line.get("evidence")
    if line.get("cleared"):
        return verdict(NOT_READ, f"Not read: {line['cleared']}", private=True)
    if given not in GLYPH:
        return verdict(NOT_READ, f"Not read: a private line needs a verdict, one of {', '.join(GLYPH)}.",
                       private=True)
    if not (isinstance(ev, str) and ev.strip()):
        return verdict(NOT_READ, "Not read: a private line needs its evidence.", private=True)
    if ride.get("side", "long") != "long":
        return verdict(NA, "Only long rides are graded.", private=True)
    return verdict(given, ev.strip() + PRIVATE_NOTE, private=True)


def level(line: dict, plan: dict, kind: str, entry: float) -> tuple[float | None, str, str]:
    """A stop or target: the plan's, else the line's price, else the line's percent from the buy.
    Returns (price, whose, how it was set: said after the evidence when it came from a percent)."""
    if plan.get(kind) is not None:
        return _number(plan[kind]), "plan's", ""
    if line.get("price") is not None:
        return _number(line["price"]), "line's", ""
    pct = _number(line.get(PCT[kind]))
    if pct is None:
        return None, "", ""
    where = "below" if kind == "stop" else "above"
    price = entry * (1 - pct / 100) if kind == "stop" else entry * (1 + pct / 100)
    return price, "line's", f" The line's {kind} is {pct:g}% {where} the buy at {px(entry)}."


def measure(line: dict, ride: dict, mk: dict) -> dict:
    v = _measure(line, ride, mk)
    if line.get("kind") in PCT and v["state"] in (FOLLOWED, NOT_FOLLOWED):
        _, _, how = level(line, ride.get("plan") or {}, line["kind"], float(ride["buy"]["price"]))
        v["evidence"] += how
    return v


def _measure(line: dict, ride: dict, mk: dict) -> dict:
    kind = line.get("kind")
    plan = ride.get("plan") or {}
    if is_open(ride) and (kind in ("stop", "target", "held") or (kind in (None, "fill") and line.get("side") == "exit")):
        return verdict(NOT_READ, OPEN_NOTE)
    buy = ts(ride["buy"]["at"])
    sale = None if is_open(ride) else ts(ride["sale"]["at"])
    if kind is None:
        return verdict(NOT_READ, "Not measured: bars cannot settle this line.")
    if kind == PRIVATE:
        return private(line, ride)
    if kind not in NEEDS:
        return verdict(NOT_READ, f"Kind '{kind}' is not one the grader measures.")
    bad = _bad_line(line)
    if bad:
        return verdict(NOT_READ, f"Not measured: {bad}")
    if ride.get("side", "long") != "long":
        return verdict(NA, "Only long rides are graded.")

    if kind == "stop":
        stop, whose, _ = level(line, plan, "stop", float(ride["buy"]["price"]))
        if stop is None:
            return verdict(NOT_READ, "No stop was written.")
        if line.get("basis", "low") == "daily close":
            # The UTC days whose close fell while the trade was held: the buy's day through the last
            # whole day before the sale. A day's close is its last 5-minute print.
            d0, dz = floor(buy, DAY), floor(sale, DAY)
            days = roll([b for b in mk["m5_list"] if d0 <= b.ts < dz], DAY)
            if not days:
                return verdict(NOT_READ, "No UTC day closed while the trade was held.", stop=float(stop))
            low = min(days, key=lambda b: b.close)
            nums = {"close": low.close, "close_on": iso(low.ts)[:10], "stop": float(stop)}
            if low.close < stop:
                return verdict(NOT_FOLLOWED, f"Closed {day(low.ts)} (UTC) at {px(low.close)}, below the {whose} stop "
                                       f"{px(stop)}; the trade was held until {when(sale)}.", **nums)
            return verdict(FOLLOWED, f"Lowest daily close while held {px(low.close)} on {day(low.ts)} (UTC); "
                                   f"the {whose} stop was {px(stop)}. {len(days)} day{'s' if len(days) != 1 else ''} closed "
                                   "while held, each read from its last 5-minute print.", **nums)
        b5, s5 = floor(buy, BAR), floor(sale, BAR)
        if mk.get("m1_list") is None:   # an older recording: the two fill bars count whole
            held = [b for b in mk["m5_list"] if b5 <= b.ts <= s5]
        else:                           # the fill bars at 1 minute, from the buy to the sale
            held = [b for b in mk["m5_list"] if b5 < b.ts < s5] + \
                   [b for b in mk["m1_list"] if floor(buy, MINUTE) <= b.ts <= floor(sale, MINUTE)]
        if not held:
            return verdict(NOT_READ, "No pool traded while the trade was held.")
        low = min(held, key=lambda b: b.low)
        nums = {"low": low.low, "low_at": iso(low.ts), "stop": float(stop)}
        if low.low < stop:
            return verdict(NOT_FOLLOWED, f"Traded at {px(low.low)} on {when(low.ts)}, below the {whose} stop {px(stop)}; "
                                   f"the trade was held until {when(sale)}.", **nums)
        return verdict(FOLLOWED, f"Lowest price while held {px(low.low)} on {when(low.ts)}; "
                               f"the {whose} stop was {px(stop)}.", **nums)

    if kind == "target":
        target, _, _ = level(line, plan, "target", float(ride["buy"]["price"]))
        if target is None:
            return verdict(NOT_READ, "No target was written.")
        tol = (_number(line.get("tolerance_pct")) or 0) / 100
        sold = float(ride["sale"]["price"])
        nums = {"sold": sold, "target": float(target)}
        state = FOLLOWED if sold >= target * (1 - tol) else NOT_FOLLOWED
        return verdict(state, f"Sold at {px(sold)}; the target was {px(target)}.", **nums)

    if kind == "held":
        hours = (sale - buy) / HOUR
        op, bound = line.get("op", "<="), float(line["hours"])
        state = FOLLOWED if OPS[op](hours, bound) else NOT_FOLLOWED
        return verdict(state, f"Held {hours:.1f} hours ({hours / 24:.1f} days); the line asks "
                              f"{OP_WORDS[op]} {bound:g} hours.", hours=round(hours, 2))

    if kind == "fill":
        # The fill check that runs before any line is this line's grade: the buy for an entry line,
        # the sale for an exit line. A fill past the limit has already refused the whole grade.
        f = mk["fills"]["sale" if line.get("side") == "exit" else "buy"]   # an open trade has the buy only
        if f["bar"] is None:
            return verdict(NOT_READ, f"No pool traded in the {f['what']}'s 5-minute bar, so its fill was not checked.")
        span = f"the pools' 5-minute bar ({px(f['low'])}–{px(f['high'])}, {when(ts(f['bar']))})"
        nums = {"gap_pct": f["gap_pct"], "low": f["low"], "high": f["high"]}
        if f["inside"]:
            return verdict(FOLLOWED, f"The {f['what']} at {px(f['price'])} sits inside {span}.", **nums)
        return verdict(FOLLOWED, f"The {f['what']} at {px(f['price'])} is {abs(f['gap_pct']):.1f}% "
                                 f"{f['why'].split()[0]} {span}; within the {GAP_MAX * 100:g}% allowed.", **nums)

    if kind == "rsi":
        op, th = line["op"], float(line["threshold"])
        got = {f: rsi_at_buy(f, buy, mk["h1_list"], mk["m5_list"]) for f in line["frames"]}
        read = {f: v for f, v in got.items() if v is not None}
        nums = {"rsi": {f: round(v, 1) for f, v in read.items()}, "op": op, "threshold": th}
        if not read:
            return verdict(NOT_READ, "Too few bars before the buy to read RSI 14.", **nums)
        said = " and ".join(f"on {f} was {v:.1f}" for f, v in read.items())
        ev = f"RSI {RSI_N} {said} at the buy; the line asks {OP_WORDS[op]} {th:g}."
        if any(OPS[op](v, th) for v in read.values()):
            return verdict(FOLLOWED, ev, **nums)
        if len(read) < len(got):
            return verdict(NOT_READ, ev + " A named frame could not be read.", **nums)
        return verdict(NOT_FOLLOWED, ev, **nums)

    return verdict(NOT_READ, f"Kind '{kind}' is not one the grader measures.")  # pragma: no cover


# --- the grade ----------------------------------------------------------------------------

def integrity(ride: dict) -> list[str]:
    """Reasons the ride cannot be graded against this rulebook: a book or plan written late."""
    why = []
    buy = ts(ride["buy"]["at"])
    stamped = (ride.get("rulebook") or {}).get("stamped_at")
    if stamped and ts(stamped) > buy:
        why.append(f"The rulebook was stamped {day(ts(stamped))}, after the buy on {day(buy)}.")
    written = (ride.get("plan") or {}).get("written_at")
    if is_open(ride):   # no sale yet: a plan cannot be late for it
        return why
    sale = ts(ride["sale"]["at"])
    if written and ts(written) > sale:
        why.append(f"The plan was written {when(ts(written))}, after the sale at {when(sale)}.")
    return why


def grade(ride: dict, market: Market) -> dict:
    open_ = is_open(ride)
    m5_list, thin5 = merge_pools(market.m5, keep={floor(ts(ride[w]["at"]), BAR)
                                                  for w in (("buy",) if open_ else ("buy", "sale"))})
    h1_list, thin1 = merge_pools(market.h1)
    m1_list, thin_m1 = merge_pools(market.m1) if market.m1 is not None else (None, [])
    mk = {"m5_list": m5_list, "h1_list": h1_list, "m1_list": m1_list}
    buy = float(ride["buy"]["price"])
    change = None if open_ else round((float(ride["sale"]["price"]) / buy - 1) * 100, 2)
    res = {
        "id": ride["id"], "ticker": ride["ticker"], "mint": ride["mint"], "venue": ride.get("venue"),
        "buy": ride["buy"], "sale": ride.get("sale"), "change_pct": change,
        "rulebook": {k: ride["rulebook"].get(k) for k in ("name", "stamped_at")},
        "plan": ride.get("plan"),
        "data": {"credit": CREDIT[market.source], "pools": [p["name"] for p in market.pools],
                 "bars": (["1m"] if market.m1 is not None else []) + ["5m", "1h"], "thin_prints": [
                     {"at": iso(x["ts"]), "pool": market.pools[x["pool"]]["name"], "price": round(x["price"], 2),
                      "volume_usd": round(x["volume"], 2), "others": round(x["ref"], 2)} for x in thin_m1 + thin5 + thin1]},
    }
    fills = fill_check(ride, {b.ts: b for b in m5_list})
    res["fills"] = fills
    mk["fills"] = {f["what"]: f for f in fills}
    res["late"] = late = integrity(ride)   # integrity first: reported even when the fills refuse the ride
    bad = [f for f in fills if f["gap_pct"] is not None and abs(f["gap_pct"]) > GAP_MAX * 100]
    if bad:
        res["status"] = "refused"
        res["refusal"] = [f"The {f['what']} at {px(f['price'])} is {abs(f['gap_pct']):.1f}% {f['why'].split()[0]} "
                          f"its 5-minute bar ({px(f['low'])}–{px(f['high'])}, {when(ts(f['bar']))}). "
                          f"A fill is never moved onto the bar." for f in bad]
        res["lines"] = []
        return res
    res["status"] = ("open" if open_ else "graded") + (", rules written after the trade" if late else "")
    res["lines"] = [{"n": l["n"], "side": l["side"], "words": l["words"], "kind": l.get("kind"),
                     "private": False, **measure(l, ride, mk)} for l in ride["rulebook"]["lines"]]
    return res


# --- output -------------------------------------------------------------------------------

def shown(l: dict) -> str:
    """The word a line is counted and badged under: a private followed / not followed is
    "read privately", never the grader's own; a private not read or does not apply stays as it is."""
    return READ_PRIVATELY if l.get("private") and l["state"] in (FOLLOWED, NOT_FOLLOWED) else l["state"]


def counts(lines: list[dict]) -> str:
    n = {s: sum(shown(l) == s for l in lines) for s in (FOLLOWED, NOT_FOLLOWED, READ_PRIVATELY, NOT_READ, NA)}
    return " · ".join(f"{k} {s}" for s, k in n.items() if k or s in (FOLLOWED, NOT_FOLLOWED, NOT_READ))


def render(r: dict) -> str:
    out = [header(r)]
    stamped = r["rulebook"].get("stamped_at")
    out.append(f"Rulebook: {r['rulebook']['name']}" + (f" · stamped {day(ts(stamped))}" if stamped else ""))
    out.append("")
    if r["status"] == "refused":
        out.append("⚠ Cannot be graded: a fill does not match Coingecko's bars.")
        out += [f"  {x}" for x in r["refusal"]]
        out += [f"  Also: {x}" for x in r["late"]]
    else:
        if r["late"]:
            out += [("Note: " if i == 0 else "      ") + x for i, x in enumerate(r["late"])]
            out.append("      The trade was not made under these rules; the grade shows how it measures against them.")
            out.append("")
        for side in ("entry", "exit"):
            lines = [l for l in r["lines"] if l["side"] == side]
            if not lines:
                continue
            out.append(f"{side.upper()} RULES · {counts(lines)}")
            for l in lines:
                words = l["words"] if len(l["words"]) <= 60 else l["words"][:59].rstrip() + "…"
                out.append(f"  {GLYPH[l['state']]} {l['n']}  {words}")
                out.append(f"       {l['evidence']}")
            out.append("")
    out += data_notes(r)
    out.append(footer(r))
    return "\n".join(out)


def header(r: dict) -> str:
    b, s = r["buy"], r["sale"]
    bought = f"{r['ticker']} · {r['id']} · bought {when(ts(b['at']))} at {px(b['price'])} · "
    if s is None:
        return bought + "open"
    return bought + f"sold {when(ts(s['at']))} at {px(s['price'])} · {r['change_pct']:+.1f}%"


def cost_words(f: dict) -> str:
    """The fill's gap in dollars, when the chain gave its size; nothing otherwise.
    cost_usd keeps the sign (positive costs the trader); the words say which edge it is measured from."""
    c = f.get("cost_usd")
    if c is None:
        return ""
    n = f["size"]
    tokens = f"{n:,.2f}".rstrip("0").rstrip(".") if n >= 1 else f"{n:.4g}"
    if abs(c) < 0.005:
        return f" On {tokens} tokens that is under a cent."
    edge = "more than the highest" if f["price"] > f["high"] else "less than the lowest"
    return f" On {tokens} tokens that is about ${abs(c):,.2f} {edge} market price."


def data_notes(r: dict) -> list[str]:
    """The fill check and thin prints, one sentence each, for the terminal and the page."""
    out = []
    for f in r["fills"]:
        if f.get("tx") and f["inside"]:
            out.append(f"Fill check: the {f['what']} at {px(f['price'])}, read on chain from transaction {f['tx']}, "
                       f"sits inside the pools' 5-minute bar ({px(f['low'])}–{px(f['high'])}, {when(ts(f['bar']))}).")
        if f.get("note") and r["status"] != "refused":
            out.append(f"The {f['what']}'s price: {f['note']}")
        if f["inside"]:
            continue
        if f["gap_pct"] is None:
            out.append(f"Fill check: the {f['what']}"
                       + (f" (transaction {f['tx']})" if f.get("tx") else "") + f" — {f['why']}.")
        elif r["status"] != "refused":
            out.append(f"Fill check: the {f['what']} at {px(f['price'])}"
                       + (f", read on chain from transaction {f['tx']}," if f.get("tx") else "")
                       + f" is {abs(f['gap_pct']):.1f}% {f['why']} "
                       f"({px(f['low'])}–{px(f['high'])}); within the {GAP_MAX * 100:g}% allowed."
                       + cost_words(f))
    for x in r["data"]["thin_prints"]:
        out.append(f"Thin print left out: {day(ts(x['at']))} {x['at'][11:16]} UTC, {x['pool']} printed "
                   f"{px(x['price'])} on ${x['volume_usd']:,.0f} while the other pools sat at {px(x['others'])}.")
    return out


def data_checks(r: dict) -> list[dict]:
    """The same checks as data_notes, cut for the page: a badge, one short line with its key figures,
    and the long words kept for a Details fold. Every fill gets a row, so 'verified' is counted too."""
    e = html.escape
    out = []
    for f in r["fills"]:
        what = f["what"].capitalize()
        more = []
        if f.get("tx"):
            more.append(f"Read on chain from transaction {f['tx']}.")
        if f.get("note") and r["status"] != "refused":
            more.append(f["note"])
        if f["gap_pct"] is None and not f["inside"]:
            out.append({"kind": "not checked", "line": f"{what} · {e(f['why'].split(';')[0])}", "more": more})
            continue
        rng = f"{px(f['low'])}–{px(f['high'])}"
        if f["inside"]:
            out.append({"kind": "verified", "line": f"{what} <b>{px(f['price'])}</b> inside the pools' 5-minute "
                        f"bar {rng} · {e(when(ts(f['bar'])))}", "more": more})
        elif r["status"] != "refused":       # a fill past the limit is in the refusal box already
            side = f["why"].split()[0]
            line = (f"{what} <b>{px(f['price'])}</b> · <b>{abs(f['gap_pct']):.1f}% {side}</b> the pools' "
                    f"{'low' if side == 'below' else 'high'} ({rng})")
            if f.get("cost_usd") is not None and abs(f["cost_usd"]) >= 0.005:
                line += f" · <b>${abs(f['cost_usd']):,.2f}</b> on this size"
            out.append({"kind": f"within {GAP_MAX * 100:g}%", "line": line,
                        "more": [cost_words(f).strip()] * bool(cost_words(f)) + more})
    for x in r["data"]["thin_prints"]:
        out.append({"kind": "anomaly excluded",
                    "line": f"Thin print left out · {e(day(ts(x['at'])))} {x['at'][11:16]} UTC · {e(x['pool'])}",
                    "more": [f"Printed {px(x['price'])} on ${x['volume_usd']:,.0f} while the other pools sat at "
                             f"{px(x['others'])}."]})
    return out


def footer(r: dict) -> str:
    frames = r["data"]["bars"]
    return (f"{r['data']['credit']} · {len(r['data']['pools'])} Solana pools merged · "
            f"{', '.join(frames[:-1])} and {frames[-1]} bars")


# The look of the author's playback pages (the lab's colour block, its header, cards and rule
# badges), restated here so this repo stands alone. Light and dark set the same names; word colours
# read at 4.5:1 or better on their card. Bright --brand and --amber are for dots and borders only.
PAGE_CSS = """
:root{--bg:#f0f2f4;--card:#ffffff;--ink:#000000;--muted:#6b7280;--line:#bdbdbd;--brand:#6AA84F;--amber:#E69138;
--accent:#447f2e;--accent-ink:#ffffff;--ok:#447f2e;--up:#447f2e;--down:#e11d48;--err:#be123c;--warn:#a15c00;
--ok-bg:#f3f8f1;--warn-bg:#fdf6ef;--err-bg:#fdedf0;--radius-s:4px}
@media (prefers-color-scheme:dark){:root{--bg:#1e293b;--card:#0f172a;--ink:#e2e8f0;--muted:#94a3b8;--line:#334155;
--brand:#7bc25e;--amber:#f0a456;--accent:#7bc25e;--accent-ink:#0f172a;--ok:#7bc25e;--up:#7bc25e;--down:#fb7185;
--err:#fb7185;--warn:#f0a456;--ok-bg:#1c2c30;--warn-bg:#2a282f;--err-bg:#2b2235}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
main{max-width:900px;margin:0 auto;padding:16px}
a{color:var(--accent)}
h1{font-size:22px;margin:0}h2{font-size:16px;margin:0 0 6px}h2 .muted{font-weight:400}
p{margin:6px 0}.muted{color:var(--muted)}.small{font-size:13px}
.top{margin:8px 0 14px}.back{display:flex;flex-wrap:wrap;gap:2px 14px;margin:0 0 6px;font-size:13px}
.eyebrow{font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);margin:0 0 2px}
.sub{margin:2px 0 0;font-size:13px;color:var(--muted)}
.status{display:flex;flex-wrap:wrap;align-items:center;gap:4px 14px;font-size:14px;font-weight:550;margin:10px 0 0}
.status .dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--brand);margin-right:6px}
.status .dot.amber{background:var(--amber)}.status .dot.red{background:var(--down)}
.status .sep{color:var(--muted);font-weight:400}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin:0 0 14px;
min-width:0;overflow-wrap:break-word}
.trade{display:flex;flex-wrap:wrap;gap:8px 28px}
.lbl{font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);margin:0 0 2px}
.trade b{font-variant-numeric:tabular-nums}.where{flex-basis:100%;font-size:14px;border-top:1px solid var(--line);padding-top:8px}
.mono{font:13px ui-monospace,SFMono-Regular,Menlo,monospace}.up{color:var(--up)}.down{color:var(--down)}
.rc-warn{border:1px solid var(--warn);background:var(--warn-bg);border-radius:10px;padding:8px 14px;margin:0 0 14px;
font-size:14px}
.rc-warn b{color:var(--warn)}.rc-warn ul{margin:6px 0 2px;padding-left:18px;color:var(--muted)}
.rc-warn summary{cursor:pointer;list-style:none}.rc-warn summary::-webkit-details-marker{display:none}
.rc-warn .more{color:var(--accent);white-space:nowrap}
.rc-warn.err{border-color:var(--err);background:var(--err-bg)}.rc-warn.err b{color:var(--err)}
.verdict{font-size:30px;font-weight:700;line-height:1.2;margin:10px 0 0;padding-left:12px;border-left:5px solid var(--brand)}
.verdict.amber{border-color:var(--amber)}.verdict.red{border-color:var(--down)}
.result{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 22px;margin:12px 0 0;font-variant-numeric:tabular-nums}
.result .big{font-size:22px}
.attn{border-left:4px solid var(--down)}.attn p{margin:4px 0}.attn .rc-r{color:var(--muted);font-size:14px;margin-bottom:10px}
.td .trade{margin-top:8px;padding-top:8px;border-top:1px solid var(--line);color:var(--ink);font-size:14px}
.rc-list summary{cursor:pointer;list-style:none}.rc-list summary::-webkit-details-marker{display:none}
.rc-list summary::after{content:"▾";color:var(--muted);font-size:12px}.rc-list details[open] summary::after{content:"▴"}
.rc-list{list-style:none;padding:0;margin:4px 0 0}
.rc-list li{padding:9px 0 8px;border-top:1px solid var(--line)}
.rc-top{display:flex;align-items:baseline;gap:8px}
.rc-n{color:var(--muted);font-size:13px;font-variant-numeric:tabular-nums;min-width:1.4em}
.rc-t{flex:1;min-width:0;font-weight:600;overflow-wrap:anywhere}
.rc-s{font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.06em;white-space:nowrap;color:var(--muted);
border:1px solid currentColor;border-radius:var(--radius-s);padding:0 6px}
.rc-not-followed .rc-s{color:var(--down)}
.rc-body{margin:4px 0 0 calc(1.4em + 8px);display:grid;gap:3px;font-size:14px;overflow-wrap:anywhere;min-width:0}
.rc-r{font-variant-numeric:tabular-nums}.rc-cc{font-size:13px;color:var(--muted)}
.dc{border-left:3px solid var(--line);padding:2px 0 2px 14px;margin:4px 0 16px;font-size:13px;color:var(--muted)}
.dc>summary{cursor:pointer;list-style:none;display:flex;flex-wrap:wrap;align-items:center;gap:4px 10px}
.dc>summary::-webkit-details-marker{display:none}
.dc>summary .lbl{margin:0}.dc>summary .more{color:var(--accent);margin-left:auto}
.dc[open]>summary .more::after{content:"Hide details ▴"}.dc:not([open])>summary .more::after{content:"Show details ▾"}
.dc-row{display:flex;flex-wrap:wrap;align-items:baseline;gap:2px 10px;padding:7px 0;border-top:1px solid var(--line)}
.dc-row:first-of-type{margin-top:8px}.dc-row>span:not(.dc-b){flex:1;min-width:0;overflow-wrap:anywhere}
.dc-row b{color:var(--ink);font-weight:600;font-variant-numeric:tabular-nums}
.dc-b{font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.06em;white-space:nowrap;
border:1px solid currentColor;border-radius:var(--radius-s);padding:0 6px;min-width:9.5em;text-align:center}
.dc-verified{color:var(--ok)}
.dc-row details{flex-basis:100%;margin:2px 0 0 calc(9.5em + 24px)}
.dc-row details summary{cursor:pointer;font-size:12px}.dc-row details p{margin:3px 0;font-size:12px}
footer{margin:18px 0 0;padding-top:10px;border-top:1px solid var(--line);color:var(--muted);font-size:13px}
footer b{color:var(--ink);font-weight:600}
.foot{margin:14px 0 4px;text-align:center;color:var(--muted);font-size:13px}
"""

EYEBROW = "Rulebook grader · Coingecko on-chain data"
FOOT = "<p class=foot>Figures, not advice.</p>"

STATE_CLASS = {FOLLOWED: "rc-followed", NOT_FOLLOWED: "rc-not-followed", NOT_READ: "rc-not-read", NA: "rc-na",
               READ_PRIVATELY: "rc-private"}


def where(r: dict) -> str:
    """Where the trade was made and where its price was checked, as page HTML."""
    e = html.escape
    m = r["mint"]
    out = [f"<b>{e(r.get('venue') or 'Solana')}</b> · {e(r['ticker'])} token "
           f"<span class=mono>{e(m[:4])}…{e(m[-4:])}</span>"]
    txs = [f"{f['what']} <span class=mono>{e(f['tx'])}</span>" for f in r["fills"] if f.get("tx")]
    if txs:
        out.append("read from transactions " + ", ".join(txs))
    dexes = list(dict.fromkeys(p.split()[0] for p in r["data"]["pools"]))
    if dexes:
        n = len(r["data"]["pools"])
        out.append(f"price checked on {n} Coingecko pool{'s' * (n != 1)} on {e(', '.join(dexes))}")
    return "<br>".join(out)


def heading(r: dict) -> str:
    """The page's name for a trade: its ticker and its rulebook's name (TSLA · DCA); the id when unnamed."""
    return f"{r['ticker']} · {(r['rulebook'].get('name') or '').strip() or r['id']}"


def tally(lines: list[dict]) -> tuple[int, int, int]:
    """Followed, not followed and every other line, by the word each line is shown under."""
    f = sum(shown(l) == FOLLOWED for l in lines)
    nf = sum(shown(l) == NOT_FOLLOWED for l in lines)
    return f, nf, len(lines) - f - nf


def others(lines: list[dict]) -> str:
    n = {s: sum(shown(l) == s for l in lines) for s in (READ_PRIVATELY, NOT_READ, NA)}
    return ", ".join(f"{k} {s}" for s, k in n.items() if k)


def render_html(r: dict) -> str:
    """One self-contained page of the grade: no script, no chart, no outside file, no address.
    The answer first (how many measured rules were followed, the trade's result, a late-rules
    banner), then the rules that were not followed, then every rule with its evidence folded."""
    e = html.escape
    b, s = r["buy"], r["sale"]
    rb = r["rulebook"]
    lines = r["lines"]
    f, nf, other = tally(lines)
    if r["status"] == "refused":
        verdict, tone, sub = "Not graded", "red", "A fill does not match the market."
    else:
        tone = "" if not nf else "amber" if f else "red"
        verdict = f"{f} of {f + nf} rules followed" if f + nf else "No rule could be measured"
        sub = "Measured on Coingecko price bars."
        if other:
            sub += f" {other} other line{'s' * (other != 1)}: {others(lines)}."
    if s is None:
        result = (f"<span>Bought <b>{e(px(b['price']))}</b></span><span>Sold <b>not yet</b></span>"
                  "<span class=muted>the trade is open</span>")
    else:
        move = "up" if r["change_pct"] >= 0 else "down"
        result = (f"<span><b class='big {move}'>{r['change_pct']:+.1f}%</b> return</span>"
                  f"<span>Bought <b>{e(px(b['price']))}</b></span><span>Sold <b>{e(px(s['price']))}</b></span>")
    body = [f"<div class=top><h1>{e(heading(r))}</h1>"
            f"<p class='verdict {tone}'>{e(verdict)}</p><p class=sub>{e(sub)}</p>"
            f"<p class=result>{result}</p></div>"]
    if r["status"] == "refused":
        body.append("<div class='rc-warn err'><b>⚠ Cannot be graded: a fill does not match Coingecko's bars.</b><ul>"
                    + "".join(f"<li>{e(x)}</li>" for x in r["refusal"])
                    + "".join(f"<li>Also: {e(x)}</li>" for x in r["late"]) + "</ul></div>")
    elif r["late"]:
        body.append("<details class=rc-warn><summary><b>Retrospective grade.</b> These rules were written after "
                    "the trade, so the grade does not show the trade followed a plan it already had. "
                    "<span class=more>Timing details ▾</span></summary><ul>"
                    + "".join(f"<li>{e(x)}</li>" for x in r["late"]) + "</ul></details>")
    broken = [l for l in lines if shown(l) == NOT_FOLLOWED]
    if broken:
        body.append(f"<section class='card attn'><h2>Needs attention <span class=muted>· {len(broken)} "
                    f"rule{'s' * (len(broken) != 1)} not followed</span></h2>"
                    + "".join(f"<p><b>{l['side'].capitalize()} rule {l['n']}.</b> {e(l['words'])}</p>"
                              f"<p class=rc-r>{e(l['evidence'])}</p>" for l in broken) + "</section>")
    for side in ("entry", "exit"):
        lines = [l for l in r["lines"] if l["side"] == side]
        if not lines:
            continue
        f, nf, other = tally(lines)
        body.append(f"<section class=card><h2>{side.capitalize()} rules "
                    f"<span class=muted>· {f} followed · {nf} not followed"
                    + (f" · {other} other" if other else "") + "</span></h2><ul class=rc-list>")
        for l in lines:
            settled = l["state"] in (FOLLOWED, NOT_FOLLOWED) and not l.get("private")
            body.append(f"<li class={STATE_CLASS[shown(l)]}><details><summary class=rc-top>"
                        f"<span class=rc-n>{l['n']}</span><span class=rc-t>{e(l['words'])}</span>"
                        f"<span class=rc-s>{GLYPH[l['state']]} {e(shown(l))}</span></summary>"
                        f"<div class=rc-body><div class={'rc-r' if settled else 'rc-cc'}>{e(l['evidence'])}</div>"
                        "</div></details></li>")
        body.append("</ul></section>")
    sold = ("<div><p class=lbl>Sold</p><b>not yet</b> · the trade is open</div>" if s is None else
            f"<div><p class=lbl>Sold</p><b>{e(px(s['price']))}</b> · {e(when(ts(s['at'])))}</div>")
    body.append("<details class='dc td'><summary><span class=lbl>Trade details</span>"
                "<span>times, venue, token, pools</span><span class=more></span></summary><div class=trade>"
                f"<div><p class=lbl>Bought</p><b>{e(px(b['price']))}</b> · {e(when(ts(b['at'])))}</div>{sold}"
                + (f"<div><p class=lbl>Rulebook</p>stamped {e(day(ts(rb['stamped_at'])))}</div>"
                   if rb.get("stamped_at") else "")
                + f"<div class=where><p class=lbl>Where</p>{where(r)}</div></div></details>")
    checks = data_checks(r)
    if checks:
        kinds = {}
        for c in checks:
            kinds[c["kind"]] = kinds.get(c["kind"], 0) + 1
        body.append("<details class=dc><summary><span class=lbl>Data checks</span>"
                    + "".join(f"<span>{n} {e(k)}</span>" for k, n in kinds.items())
                    + "<span class=more></span></summary>"
                    + "".join(f"<div class=dc-row><span class='dc-b dc-{c['kind'].split()[0]}'>{e(c['kind'])}</span>"
                              f"<span>{c['line']}</span>"
                              + (f"<details><summary>Details</summary>{''.join(f'<p>{e(x)}</p>' for x in c['more'])}"
                                 "</details>" if c["more"] else "")
                              + "</div>" for c in checks)
                    + "</details>")
    body.append(f"<footer><b>{e(r['data']['credit'])}</b> · {e(footer(r).split(' · ', 1)[1])}<br>"
                f"Pools: {e(', '.join(r['data']['pools']))}</footer>{FOOT}")
    return ("<!DOCTYPE html>\n<html lang=en><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width, initial-scale=1'>"
            f"<title>{e(heading(r))} · rulebook grade</title><style>{PAGE_CSS}</style></head>"
            f"<body><main>{''.join(body)}</main></body></html>\n")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["from-tx"]:
        return main_from_tx(argv[1:])
    ap = argparse.ArgumentParser(prog="python -m grader", description="Grade one trade against its rulebook.")
    ap.add_argument("ride", type=Path, help="a ride file, e.g. samples/ride-A.json")
    ap.add_argument("--bars", type=Path, help="grade from recorded bars in this folder (no network)")
    ap.add_argument("--record", type=Path, help="save the fetched bars to this folder")
    ap.add_argument("--out", type=Path, default=Path("out"), help="where <id>-verdicts.json and <id>-report.html go")
    a = ap.parse_args(argv)

    try:
        ride = json.loads(a.ride.read_text())
    except (OSError, ValueError) as e:
        print(f"rulebook-grader: cannot read {a.ride}: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return run(ride, a, what=str(a.ride))


def run(ride: dict, a, what: str) -> int:
    """Grade a ride (fetched or recorded bars), print it, write verdicts.json and the report."""
    try:
        market = load_market(a.bars) if a.bars else fetch_market(ride, Client())
        if a.record:
            save_market(market, a.record)
        r = grade(ride, market)
    except CoingeckoError as e:
        print(f"rulebook-grader: {e}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError) as e:  # a ride file that is not one
        print(f"rulebook-grader: cannot read {what}: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print(render(r))
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / f"{r['id']}-verdicts.json").write_text(json.dumps(r, indent=2, ensure_ascii=False) + "\n")
    (a.out / f"{r['id']}-report.html").write_text(render_html(r))
    print(f"Wrote {a.out / (r['id'] + '-verdicts.json')} and {a.out / (r['id'] + '-report.html')}", file=sys.stderr)
    return 0


def ride_from_tx(a) -> dict:
    """The ride for `from-tx`: fills from the chain, rulebook and plan from --rulebook and flags."""
    return ride_from_source(json.loads(a.rulebook.read_text()), a, what=str(a.rulebook))


def ride_from_source(src, a, what: str = "the rulebook", rpc=None, client=None) -> dict:
    """The ride for two signatures: `src` is a parsed rulebook, or a ride file holding one; `a` holds
    buy_sig, sale_sig, stop, target, plan_written_at, id, ticker, wallet, tx, tx_record and bars.
    `rpc` and `client` default to the live Solana RPC and Coingecko."""
    rulebook = src.get("rulebook", src) if isinstance(src, dict) else None
    if not isinstance(rulebook, dict) or not isinstance(rulebook.get("lines"), list):
        raise ValueError(f"{what} holds no rulebook (a list of lines, or a ride file with one)")
    plan = dict(src.get("plan") or {"stop": None, "target": None, "words": None, "written_at": None})
    for k in ("stop", "target"):
        if getattr(a, k) is not None:
            plan[k] = getattr(a, k)
    if a.plan_written_at:
        plan["written_at"] = a.plan_written_at
    if not a.tx and rpc is None:
        rpc = solana.Rpc()
    # SOL is priced from Coingecko at the swap's minute; offline, from the prices recorded with the txs.
    usd = solana.Prices(client=None if a.tx and client is None else (client or Client),
                        known=solana.load_prices(a.tx) if a.tx else None)
    swaps = []
    for side, sig in (("buy", a.buy_sig), ("sale", a.sale_sig)):
        solana.check_signature(sig)
        tx = solana.load_tx(a.tx, side) if a.tx else rpc.transaction(sig)
        swaps.append(solana.read_swap(tx, side, sig, wallet=a.wallet, usd=usd))
        if a.tx_record:
            solana.save_tx(a.tx_record, side, tx, solana.QUOTES + (swaps[-1].mint,))
    if a.tx_record:
        solana.save_prices(a.tx_record, usd.known)
    mint = swaps[0].mint
    same_ride = "buy" in src and "sale" in src and all(
        abs(ts(src[k]["at"]) - ts(sw.at)) <= 120 for k, sw in zip(("buy", "sale"), swaps))
    if not same_ride:   # a private verdict was read for one ride; it says nothing about this one
        rulebook = {**rulebook, "lines": [
            {**l, "cleared": "its private verdict was given for another ride; the author's tool has not read this one."}
            if l.get("kind") == PRIVATE else l for l in rulebook["lines"]]}
    ticker = a.ticker or swaps[0].name or (src.get("ticker") if src.get("mint") == mint else None)
    if not ticker and not a.bars:
        try:
            ticker = (client or Client()).token(mint).get("symbol")
        except CoingeckoError:
            ticker = None
    return solana.ride_from_swaps(*swaps, rulebook=rulebook, plan=plan, id=a.id, ticker=ticker)


def main_from_tx(argv) -> int:
    ap = argparse.ArgumentParser(prog="rulebook-grader from-tx",
                                 description="Grade a trade read from two Solana transaction signatures.")
    ap.add_argument("buy_sig", help="the buy swap's transaction signature")
    ap.add_argument("sale_sig", help="the sale swap's transaction signature")
    ap.add_argument("--rulebook", type=Path, required=True,
                    help="a rulebook JSON, or a ride file whose rulebook (and plan) to use")
    ap.add_argument("--stop", type=float, help="the plan's stop price")
    ap.add_argument("--target", type=float, help="the plan's take-profit price")
    ap.add_argument("--plan-written-at", help="when the plan was written (ISO time)")
    ap.add_argument("--id", default="trade", help="the trade's name in the output files")
    ap.add_argument("--ticker", help="the token's ticker (default: Coingecko's symbol for the mint)")
    ap.add_argument("--wallet", help="the trader's wallet, to check each swap's direction; never written anywhere")
    ap.add_argument("--tx", type=Path, help="read the two transactions from this folder (buy.json, sale.json)")
    ap.add_argument("--tx-record", type=Path, help="save the two transactions here, owners renamed")
    ap.add_argument("--write", type=Path, help="also save the ride built from the chain to this file")
    ap.add_argument("--bars", type=Path, help="grade from recorded bars in this folder (no network)")
    ap.add_argument("--record", type=Path, help="save the fetched bars to this folder")
    ap.add_argument("--out", type=Path, default=Path("out"), help="where <id>-verdicts.json and <id>-report.html go")
    a = ap.parse_args(argv)
    try:
        ride = ride_from_tx(a)
    except (solana.ChainError, CoingeckoError) as e:
        print(f"rulebook-grader: {e}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"rulebook-grader: cannot build the trade: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    if a.write:
        a.write.parent.mkdir(parents=True, exist_ok=True)
        a.write.write_text(json.dumps(ride, indent=2, ensure_ascii=False) + "\n")
    return run(ride, a, what="the ride read from chain")
