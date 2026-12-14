"""Offline grading tests: ride A on bars recorded from Coingecko (tests/fixtures/ride-A).

Reference verdicts come from the author's playback tool on the same ride (built at 5m):
4h RSI 34.1 at the buy (not under 30; 34.0 here, where the short first 4h bar is left out), lowest price while held 661.70 on Nov 9 07:45 UTC,
sale 758.60 against a 756 target, held 84.4 hours, one thin print on Nov 11 06:40 UTC.

Ride B (tests/fixtures/ride-B, recorded 12-08) is the second sample: RSI 14 on 5m at the buy 41.7
(playback 40.8 on its own pool mix; both not under 30), held 70.6 hours, lowest UTC daily close
while held 609.15 on Nov 20 (Coingecko's day bar says the same) against a 585 stop, sale 664.15
against a 689.33 target, twelve lines the bars cannot settle.
"""

import copy
import json
from pathlib import Path

import pytest

from grader.coingecko import Bar, merge_pools
from grader.grade import (BAR, FOLLOWED, HOUR, NA, NOT_FOLLOWED, NOT_READ, PAGE_CSS, PRIVATE_NOTE, WARM_HOURS,
                          WARM_M5_HOURS, counts, edges, floor, grade, load_market, main, measure, render, render_html,
                          rsi, rsi_at_buy, save_market, ts, window)

ROOT = Path(__file__).resolve().parent.parent
RIDE_A = json.loads((ROOT / "samples" / "ride-A.json").read_text())
MARKET_A = load_market(Path(__file__).parent / "fixtures" / "ride-A")


@pytest.fixture
def ride():
    return copy.deepcopy(RIDE_A)


def line(r, side, n):
    return next(l for l in r["lines"] if l["side"] == side and l["n"] == n)


# --- ride A, as recorded ----------------------------------------------------------------

def test_ride_a_is_graded_with_a_note_about_late_rules():
    r = grade(RIDE_A, MARKET_A)
    assert r["status"] == "graded, rules written after the trade"
    assert any("rulebook was stamped Nov 29" in x for x in r["late"])
    assert any("plan was written Nov 11 11:15 UTC" in x for x in r["late"])
    text = render(r)
    assert "Note: The rulebook was stamped Nov 29, after the buy on Nov 7." in text
    assert "\n      The plan was written Nov 11 11:15 UTC" in text   # one reason per line
    assert "not made under these rules" in text and "⚠" not in text
    assert "ENTRY RULES · 1 followed · 1 not followed · 6 read privately · 0 not read" in text
    assert "EXIT RULES · 2 followed · 0 not followed · 0 not read · 3 does not apply" in text


def test_ride_a_stop_names_lowest_price_and_644():
    v = line(grade(RIDE_A, MARKET_A), "exit", 4)
    assert v["state"] == FOLLOWED
    assert v["low"] == pytest.approx(661.70, abs=0.01)
    assert v["low_at"] == "2026-11-09T07:45:00Z"
    assert "661.70" in v["evidence"] and "644.00" in v["evidence"]


def test_ride_a_target_met_at_the_swap_price():
    v = line(grade(RIDE_A, MARKET_A), "exit", 5)
    assert v["state"] == FOLLOWED
    assert v["evidence"] == "Sold at 758.60; the target was 756.00."


def test_ride_a_rsi_matches_playback_and_is_not_followed():
    v = line(grade(RIDE_A, MARKET_A), "entry", 2)
    assert v["state"] == NOT_FOLLOWED
    assert v["rsi"]["4h"] == pytest.approx(33.99, abs=0.01)
    assert v["rsi"]["1h"] > 30


def test_ride_a_held_84_hours():
    v = line(grade(RIDE_A, MARKET_A), "entry", 6)
    assert v["state"] == FOLLOWED and v["hours"] == pytest.approx(84.4, abs=0.05)


def test_lines_without_a_kind_are_not_read(ride):
    for l in ride["rulebook"]["lines"]:
        if l["side"] == "entry" and l["n"] in (3, 8):
            l.pop("verdict"), l.pop("evidence")
            l["kind"] = None
    r = grade(ride, MARKET_A)
    unkinded = [l for l in r["lines"] if l["kind"] is None]
    assert len(unkinded) == 2 and all(l["state"] == NOT_READ and not l["private"] for l in unkinded)
    assert all(l["evidence"] == "Not measured: bars cannot settle this line." for l in unkinded)


def test_thin_print_left_out_and_reported():
    r = grade(RIDE_A, MARKET_A)
    (t,) = r["data"]["thin_prints"]
    assert t["at"] == "2026-11-11T06:40:00Z" and t["price"] == pytest.approx(1091.50, abs=0.01)
    # the print would otherwise be the high while held
    assert max(b.high for b in merge_pools(MARKET_A.m5)[0]) < 800


def test_buy_bar_without_trades_is_not_checked_not_refused():
    r = grade(RIDE_A, MARKET_A)
    buy, sale = r["fills"]
    assert buy["bar"] is None and "not checked" in buy["why"]
    assert sale["inside"] and sale["bar"] == "2026-11-11T07:50:00Z"


def test_credit_line_names_coingecko():
    assert render(grade(RIDE_A, MARKET_A)).splitlines()[-1].startswith("Data by Coingecko API")


# --- integrity and refusal --------------------------------------------------------------

def test_on_time_rulebook_and_plan_are_graded(ride):
    ride["rulebook"]["stamped_at"] = "2026-11-01T00:00:00Z"
    ride["plan"]["written_at"] = "2026-11-07T19:00:00Z"
    r = grade(ride, MARKET_A)
    assert r["status"] == "graded" and not r["late"]
    assert "Note:" not in render(r)


def test_sale_at_split_price_is_refused_with_numbers(ride):
    ride["sale"]["price"] = 720.8247481978897   # after the trade's split, not a market price
    r = grade(ride, MARKET_A)
    assert r["status"] == "refused" and r["lines"] == []
    assert "720.82" in r["refusal"][0] and "below" in r["refusal"][0] and "756.96" in r["refusal"][0]


def test_no_stop_written_is_not_read(ride):
    ride["plan"]["stop"] = None
    v = line(grade(ride, MARKET_A), "exit", 4)
    assert v["state"] == NOT_READ and v["evidence"] == "No stop was written."


def test_stop_under_the_low_is_not_followed(ride):
    ride["plan"]["stop"] = 670
    v = line(grade(ride, MARKET_A), "exit", 4)
    assert v["state"] == NOT_FOLLOWED and "below the plan's stop 670.00" in v["evidence"]


def test_short_ride_does_not_apply(ride):
    ride["side"] = "short"
    assert line(grade(ride, MARKET_A), "exit", 4)["state"] == NA


def test_refused_ride_still_reports_late_rulebook(ride):
    ride["sale"]["price"] = 720.8247481978897
    r = grade(ride, MARKET_A)
    assert r["status"] == "refused" and len(r["late"]) == 2
    assert "Also: The rulebook was stamped" in render(r)


def test_fill_inside_tolerance_is_shown_not_hidden(ride):
    ride["rulebook"]["stamped_at"] = "2026-11-01T00:00:00Z"
    ride["plan"]["written_at"] = "2026-11-07T19:00:00Z"
    ride["sale"]["price"] = 756.9580609678367 * 0.99     # 1% under the sale bar's low
    r = grade(ride, MARKET_A)
    assert r["status"] == "graded"
    assert "Fill check: the sale at 749.39 is 1.0% below the pools' low" in render(r)


@pytest.mark.parametrize("change, words", [
    ({"frames": ["15m", "1h"]}, "Frame 15m is not one the grader reads"),
    ({"op": "=<"}, "Op '=<' is not one of"),
    ({"op": ["<"]}, "Op ['<'] is not one of"),
    ({"threshold": "thirty"}, "Threshold is not a number"),
    ({"frames": []}, "missing frames"),
    ({"frames": "4h"}, "Frames must be a list"),
    ({"frames": [4]}, "Frames must be a list"),
])
def test_broken_rsi_line_is_not_read_not_a_crash(ride, change, words):
    l2 = next(l for l in ride["rulebook"]["lines"] if l["side"] == "entry" and l["n"] == 2)
    l2.update(change)
    v = line(grade(ride, MARKET_A), "entry", 2)
    assert v["state"] == NOT_READ and words in v["evidence"]


def test_unmeasured_kind_and_string_numbers():
    r = copy.deepcopy(RIDE_A)
    r["plan"]["stop"] = "644"                              # a string number still grades
    r["rulebook"]["lines"][0]["kind"] = "vibes"
    g = grade(r, MARKET_A)
    assert line(g, "exit", 4)["state"] == FOLLOWED
    assert "not one the grader measures" in line(g, "entry", 1)["evidence"]


def test_naive_time_is_read_as_utc():
    from grader.grade import ts
    assert ts("2026-11-07T19:31:05") == ts("2026-11-07T19:31:05Z") == ts("2026-11-07T19:31:05+00:00")


# --- pieces -----------------------------------------------------------------------------

def test_rsi_wilder_reference_values():
    assert rsi([1.0] * 15) == 100.0                     # no losses
    assert rsi(list(range(20, 0, -1))) == pytest.approx(0.0)
    assert rsi([1.0] * 14) is None                      # needs n + 1 closes


def b(ts, o, c, v=10.0):
    return Bar(ts, o, max(o, c), min(o, c), c, v)


def test_merge_weights_by_volume_and_takes_extremes():
    (m,), thin = merge_pools([[b(0, 100, 102, 30)], [b(0, 101, 98, 10)]])
    assert thin == []
    assert m.close == pytest.approx((102 * 30 + 98 * 10) / 40)
    assert (m.low, m.high, m.volume) == (98, 102, 40)


def test_merge_drops_thin_print_and_fixes_its_echo():
    pools = [
        [b(0, 100, 100), b(60, 150, 150, 1), b(120, 150, 101)],   # prints 150, then opens at it
        [b(0, 100, 100), b(60, 100, 100), b(120, 100, 101)],
        [b(0, 100, 100), b(60, 100, 100), b(120, 100, 101)],
    ]
    merged, thin = merge_pools(pools)
    assert [x["ts"] for x in thin] == [60]
    assert merged[1].high == 100
    assert merged[2].high == pytest.approx(101) and merged[2].open == pytest.approx(100 + 1 / 3)


def test_fill_bars_are_never_trimmed():
    pools = [[b(0, 100, 100)], [b(0, 100, 100)], [b(0, 150, 150)]]
    assert merge_pools(pools, keep={0})[1] == []
    assert len(merge_pools(pools)[1]) == 1


def test_cli_writes_verdicts_without_network(tmp_path, capsys):
    code = main([str(ROOT / "samples" / "ride-A.json"), "--bars", str(Path(__file__).parent / "fixtures" / "ride-A"),
                 "--out", str(tmp_path)])
    assert code == 0
    doc = json.loads((tmp_path / "ride-A-verdicts.json").read_text())
    assert doc["status"].startswith("graded") and doc["data"]["credit"].startswith("Data by Coingecko API")
    assert "ride-A" in capsys.readouterr().out
    assert (tmp_path / "ride-A-report.html").read_text().startswith("<!DOCTYPE html>")


def test_cli_says_what_is_wrong_with_a_ride_file_instead_of_a_traceback(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({**RIDE_A, "rulebook": {**RIDE_A["rulebook"], "stamped_at": "Nov 29"}}))
    code = main([str(bad), "--bars", str(Path(__file__).parent / "fixtures" / "ride-A"), "--out", str(tmp_path)])
    assert code == 1
    err = capsys.readouterr().err
    assert err.startswith("rulebook-grader: cannot read") and "ValueError" in err
    assert main([str(tmp_path / "missing.json"), "--bars", "x", "--out", str(tmp_path)]) == 1


# --- the stop at 1 minute inside the fill bars; RSI without a short first bar ------------------

import dataclasses

BUY_A, SALE_A = ts(RIDE_A["buy"]["at"]), ts(RIDE_A["sale"]["at"])


def _dip(at, low=600.0):
    return Bar(at, 700.0, 700.0, low, 700.0, 1000.0)


def _with(market, m5=(), m1=None):
    """MARKET_A with extra 5-minute bars in every pool and, if given, these 1-minute bars in every pool."""
    m5_pools = [sorted(p + list(m5), key=lambda b: b.ts) for p in market.m5]
    return dataclasses.replace(market, m5=m5_pools,
                               m1=market.m1 if m1 is None else [list(m1) for _ in market.pools])


def stop_state(ride, market):
    return line(grade(ride, market), "exit", 4)


def test_ride_a_recording_has_the_edge_minutes():
    assert MARKET_A.m1 is not None and any(MARKET_A.m1)
    assert grade(RIDE_A, MARKET_A)["data"]["bars"] == ["1m", "5m", "1h"]


def test_a_dip_before_the_buy_inside_its_5_minute_bar_keeps_the_stop_followed(ride):
    b5 = floor(BUY_A, BAR)
    assert BUY_A - b5 >= 60                    # ride A bought a minute into its bar
    market = _with(MARKET_A, m5=[_dip(b5)], m1=[_dip(b5)])
    assert stop_state(ride, market)["state"] == FOLLOWED


def test_a_dip_after_the_buy_inside_its_5_minute_bar_breaks_the_stop(ride):
    market = _with(MARKET_A, m5=[_dip(floor(BUY_A, BAR))], m1=[_dip(floor(BUY_A, 60) + 60)])
    v = stop_state(ride, market)
    assert v["state"] == NOT_FOLLOWED and "600.00" in v["evidence"]


def test_a_dip_after_the_sale_inside_its_5_minute_bar_keeps_the_stop_followed(ride):
    ride["sale"]["at"] = "2026-11-11T07:52:10Z"   # same 5-minute bar, two minutes earlier
    after = ts("2026-11-11T07:53:00Z")
    market = _with(MARKET_A, m1=[*MARKET_A.m1[0], _dip(after)])
    assert stop_state(ride, market)["state"] == FOLLOWED


def test_an_older_recording_without_minutes_counts_the_fill_bars_whole(ride):
    market = dataclasses.replace(_with(MARKET_A, m5=[_dip(floor(BUY_A, BAR))]), m1=None)
    assert stop_state(ride, market)["state"] == NOT_FOLLOWED
    assert grade(ride, market)["data"]["bars"] == ["5m", "1h"]


def test_edges_are_one_range_when_both_fills_share_a_5_minute_bar(ride):
    ride["sale"]["at"] = "2026-11-07T19:33:40Z"
    assert edges(ride) == [(ts("2026-11-07T19:31:00Z"), ts("2026-11-07T19:33:00Z"))]
    assert edges(RIDE_A) == [(ts("2026-11-07T19:31:00Z"), ts("2026-11-07T19:34:00Z")),
                             (ts("2026-11-11T07:50:00Z"), ts("2026-11-11T07:54:00Z"))]


def test_recording_keeps_the_minutes(tmp_path):
    save_market(MARKET_A, tmp_path)
    assert load_market(tmp_path).m1 == MARKET_A.m1


def test_4h_rsi_leaves_out_a_4h_bar_that_starts_before_the_window():
    h0 = floor(BUY_A, HOUR)
    start = h0 - WARM_HOURS * HOUR
    assert start % (4 * HOUR) != 0             # ride A's window starts mid-4h-bar
    h1 = [b for b in MARKET_A.h1[0] if b.ts >= start]
    m5 = MARKET_A.m5[0]
    base = rsi_at_buy("4h", BUY_A, h1, m5)
    # Wild prices in the hours before the first whole 4h bar change nothing.
    cut = -(-start // (4 * HOUR)) * (4 * HOUR)
    wild = [dataclasses.replace(b, close=b.close * 3) if b.ts < cut else b for b in h1]
    assert rsi_at_buy("4h", BUY_A, wild, m5) == base
    assert rsi_at_buy("1h", BUY_A, wild, m5) != rsi_at_buy("1h", BUY_A, h1, m5)   # 1h still reads them


def test_credit_line_names_the_bar_sizes_used():
    assert render(grade(RIDE_A, MARKET_A)).splitlines()[-1].endswith("1m, 5m and 1h bars")


# --- the HTML report ------------------------------------------------------------------------------

def test_report_page_carries_the_grade_the_credit_and_every_line():
    r = grade(RIDE_A, MARKET_A)
    page = render_html(r)
    assert "Data by Coingecko API" in page and "<script" not in page
    assert "1 followed · 1 not followed · 6 other" in page and "2 followed · 0 not followed · 3 other" in page
    assert "3 of 4 rules followed" in page and "9 other lines: 6 read privately, 3 does not apply." in page
    assert "Needs attention" in page and "<b>Entry rule 2.</b>" in page and "Trade details" in page
    assert page.count("<li class=") == len(r["lines"])            # every rule
    assert "Data checks" in page and "Thin print left out" in page and "anomaly excluded" in page
    assert "Lowest price while held 661.70" in page and "Retrospective grade." in page
    assert "http" not in page                                      # nothing fetched from outside


def test_report_page_escapes_what_the_trader_wrote(ride):
    ride["rulebook"]["lines"][0]["words"] = "<script>alert(1)</script> & more"
    page = render_html(grade(ride, MARKET_A))
    assert "<script>" not in page and "&lt;script&gt;alert(1)&lt;/script&gt; &amp; more" in page


def test_report_page_shows_a_refusal(ride):
    ride["sale"]["price"] = 720.82
    page = render_html(grade(ride, MARKET_A))
    assert "Cannot be graded" in page and "<h2>" not in page


def test_the_four_words_are_the_only_states_and_old_words_are_gone():
    r = grade(RIDE_A, MARKET_A)
    assert {l["state"] for l in r["lines"]} <= {"followed", "not followed", "not read", "does not apply"}
    out = (render(r) + render_html(r) + json.dumps(r)).lower()
    for old in ("passed", "failed", "unknown", "not applicable"):
        assert old not in out, old


# --- lines read privately -------------------------------------------------------------------------

def _private(ride, n, **given):
    l = next(x for x in ride["rulebook"]["lines"] if x["side"] == "entry" and x["n"] == n)
    for k in ("verdict", "evidence"):
        l.pop(k, None)
    l.update(kind="private", **given)
    return ride


@pytest.mark.parametrize("given", ["followed", "not followed", "not read", "does not apply"])
def test_a_private_line_carries_each_verdict_as_given(ride, given):
    v = line(grade(_private(ride, 4, verdict=given, evidence="Read elsewhere."), MARKET_A), "entry", 4)
    assert v["state"] == given and v["private"] is True
    assert v["evidence"] == "Read elsewhere. (read by the author's private tool, not by these bars)"


@pytest.mark.parametrize("given", [{}, {"verdict": "passed"}, {"verdict": None}, {"verdict": "followed"},
                                   {"verdict": "followed", "evidence": "  "}])
def test_a_private_line_without_a_verdict_or_evidence_is_not_read(ride, given):
    v = line(grade(_private(ride, 4, **given), MARKET_A), "entry", 4)
    assert v["state"] == NOT_READ and v["private"] is True and v["evidence"].startswith("Not read: a private line")


def test_private_lines_count_apart_never_inside_followed(ride):
    _private(ride, 3, verdict="not read", evidence="Read elsewhere.")   # a private not read counts as not read
    lines = [l for l in grade(ride, MARKET_A)["lines"] if l["side"] == "entry"]
    assert counts(lines) == "1 followed · 1 not followed · 5 read privately · 1 not read"


def test_counts_name_read_privately_only_when_a_line_is(ride):
    for l in ride["rulebook"]["lines"]:
        if l.get("kind") == "private":
            l["kind"] = None
    r = grade(ride, MARKET_A)
    assert "read privately" not in render(r) + render_html(r)
    assert all(l["private"] is False for l in r["lines"])


RIDE_A_PRIVATE = {   # (side, n): (verdict, start of evidence), as the author's private tool gave them
    ("entry", 1): (FOLLOWED, "Weekly swings up at the buy (highs 1,036.13 → 1,108.72, lows 737.88 → 902.60)"),
    ("entry", 3): (FOLLOWED, "Entry zone confluence resolved from the trader's own chart marks."),
    ("entry", 4): (NOT_FOLLOWED, "Plan target 756.00 vs buy 693.21 is +9.1%; the line asks at least 10%."),
    ("entry", 5): (FOLLOWED, "First buy at 20–30% of planned size, resolved from the trader's own plan."),
    ("entry", 7): (FOLLOWED, "No earlier losing trade on MU in the trader's history."),
    ("entry", 8): (FOLLOWED, "Resolved from the trader's own journal at the buy."),
    # A trade is sold whole: the venue allows no partial exit, so layer, trim and trail lines do not apply.
    ("exit", 1): (NA, "A trade is sold whole; it cannot be exited in parts. All 1.7837 left in one sale at 758.60."),
    ("exit", 2): (NA, "A trade is sold whole; there is no trim."),
    ("exit", 3): (NA, "A trade is sold whole; nothing is left to trail."),
}


def test_ride_a_every_line_the_bars_cannot_settle_is_read_privately():
    r = grade(RIDE_A, MARKET_A)
    for (side, n), (state, ev) in RIDE_A_PRIVATE.items():
        l = line(r, side, n)
        assert (l["state"], l["private"]) == (state, True), (side, n)
        assert l["evidence"].startswith(ev) and l["evidence"].endswith(PRIVATE_NOTE), (side, n)
    measured = [l for l in r["lines"] if (l["side"], l["n"]) not in RIDE_A_PRIVATE]
    assert {(l["side"], l["n"]) for l in measured} == {("entry", 2), ("entry", 6), ("exit", 4), ("exit", 5)}
    assert not any(l["private"] for l in measured) and NOT_READ not in {l["state"] for l in r["lines"]}


def test_ride_a_private_lines_are_badged_grey():
    r = grade(RIDE_A, MARKET_A)
    page = render_html(r)
    assert page.count("<li class=rc-private>") == 6       # a private "does not apply" keeps its own badge
    assert page.count("✓ read privately</span>") == 5 and page.count("✗ read privately</span>") == 1
    assert ".rc-private" not in PAGE_CSS                 # grey like not read: never given the green
    assert "  ✓ 7  No new ride" in render(r)


def test_no_private_line_sits_on_a_line_the_bars_can_measure():
    for l in RIDE_A["rulebook"]["lines"]:
        assert not (l.get("kind") == "private" and any(k in l for k in ("op", "threshold", "frames", "hours", "price")))


# --- ride B: RSI on 5m, the daily-close stop, lines the bars cannot settle -----------------------

RIDE_B = json.loads((ROOT / "samples" / "ride-B.json").read_text())
MARKET_B = load_market(Path(__file__).parent / "fixtures" / "ride-B")
RIDE_B_MEASURED = {("entry", 6), ("entry", 10), ("exit", 1), ("exit", 2)}


@pytest.fixture
def ride_b():
    return copy.deepcopy(RIDE_B)


def _mk(market):
    m5, _ = merge_pools(market.m5)
    h1, _ = merge_pools(market.h1)
    return {"m5_list": m5, "h1_list": h1, "m1_list": None}


def test_ride_b_is_graded_with_a_note_about_late_rules_and_a_late_plan():
    r = grade(RIDE_B, MARKET_B)
    assert r["status"] == "graded, rules written after the trade"
    assert any("rulebook was stamped Nov 24, after the buy on Nov 20" in x for x in r["late"])
    assert any("plan was written Nov 23 15:41 UTC, after the sale at Nov 23 14:48 UTC" in x for x in r["late"])
    text = render(r)
    assert "ENTRY RULES · 1 followed · 1 not followed · 10 not read" in text
    assert "EXIT RULES · 1 followed · 1 not followed · 2 not read" in text
    assert "read privately" not in text and "ride-B" in text


def test_ride_b_rsi_on_5m_is_not_under_30():
    v = line(grade(RIDE_B, MARKET_B), "entry", 6)
    assert v["state"] == NOT_FOLLOWED
    assert v["rsi"] == {"5m": pytest.approx(41.7, abs=0.05)}
    assert v["evidence"] == "RSI 14 on 5m was 41.7 at the buy; the line asks under 30."


def test_ride_b_held_70_hours():
    v = line(grade(RIDE_B, MARKET_B), "entry", 10)
    assert v["state"] == FOLLOWED and v["hours"] == pytest.approx(70.6, abs=0.05)


def test_ride_b_stop_reads_daily_closes_not_the_low(ride_b):
    v = line(grade(RIDE_B, MARKET_B), "exit", 1)
    assert v["state"] == FOLLOWED
    assert v["close"] == pytest.approx(609.15, abs=0.01) and v["close_on"] == "2026-11-20"
    assert v["evidence"].startswith("Lowest daily close while held 609.15 on Nov 20 (UTC); the plan's stop was 585.00. "
                                    "3 days closed while held")
    # The lowest print while held sits under the stop: on the low basis the same line would read not followed.
    next(l for l in ride_b["rulebook"]["lines"] if l["side"] == "exit" and l["n"] == 1).pop("basis")
    low = line(grade(ride_b, MARKET_B), "exit", 1)
    assert low["state"] == NOT_FOLLOWED and low["low"] < 585 and low["low_at"].startswith("2026-11-21")


def test_ride_b_target_at_ten_percent_is_not_met():
    v = line(grade(RIDE_B, MARKET_B), "exit", 2)
    assert v["state"] == NOT_FOLLOWED
    assert v["evidence"] == "Sold at 664.15; the target was 689.33."


def test_ride_b_lines_the_bars_cannot_settle_are_not_read_not_private():
    r = grade(RIDE_B, MARKET_B)
    for l in r["lines"]:
        if (l["side"], l["n"]) in RIDE_B_MEASURED:
            assert l["state"] in (FOLLOWED, NOT_FOLLOWED), (l["side"], l["n"])
        else:
            assert (l["state"], l["kind"], l["private"]) == (NOT_READ, None, False), (l["side"], l["n"])
            assert l["evidence"] == "Not measured: bars cannot settle this line."
    assert len(r["lines"]) == 16 and not any(l.get("kind") == "private" for l in RIDE_B["rulebook"]["lines"])


def test_ride_b_sale_is_checked_at_the_swap_price_never_the_split_price(ride_b):
    r = grade(RIDE_B, MARKET_B)
    buy, sale = r["fills"]
    assert buy["inside"] and not sale["inside"] and 0 < abs(sale["gap_pct"]) < 2
    assert any(x.startswith("Fill check: the sale at 664.15 is") and "within the 2% allowed" in x for x in render(r).splitlines())
    ride_b["sale"]["price"] = 640.8886932483113   # what reached the trader after the split: 4% under the bar
    split = grade(ride_b, MARKET_B)
    assert split["status"] == "refused" and "640.89" in split["refusal"][0] and "below" in split["refusal"][0]


def test_a_daily_close_under_the_stop_is_not_followed(ride_b):
    ride_b["plan"]["stop"] = 610
    v = line(grade(ride_b, MARKET_B), "exit", 1)
    assert v["state"] == NOT_FOLLOWED
    assert v["evidence"] == ("Closed Nov 20 (UTC) at 609.15, below the plan's stop 610.00; "
                             "the trade was held until Nov 23 14:48 UTC.")


def test_only_days_that_closed_while_held_count(ride_b):
    exit1 = next(l for l in ride_b["rulebook"]["lines"] if l["side"] == "exit" and l["n"] == 1)
    mk = _mk(MARKET_B)
    ride_b["sale"]["at"] = "2026-11-21T00:30:00Z"        # one UTC day closed while held: Nov 20
    v = measure(exit1, ride_b, mk)
    assert v["state"] == FOLLOWED and "1 day closed while held" in v["evidence"]
    ride_b["sale"]["at"] = "2026-11-20T23:30:00Z"        # sold before the buy's day closed
    v = measure(exit1, ride_b, mk)
    assert v["state"] == NOT_READ and v["evidence"] == "No UTC day closed while the trade was held."
    ride_b["plan"]["stop"] = None                          # the line's own number when the plan has none
    ride_b["sale"]["at"] = RIDE_B["sale"]["at"]
    assert measure({**exit1, "price": 595.33}, ride_b, mk)["evidence"].split(";")[1].startswith(" the line's stop was 595.33")


def test_a_stop_with_an_unknown_basis_is_not_read(ride_b):
    next(l for l in ride_b["rulebook"]["lines"] if l["side"] == "exit" and l["n"] == 1)["basis"] = "weekly close"
    v = line(grade(ride_b, MARKET_B), "exit", 1)
    assert v["state"] == NOT_READ and v["evidence"] == "Not measured: Basis 'weekly close' is not one of low, daily close."


def test_the_5m_window_starts_a_day_before_the_buys_hour():
    s5, e5, s1, e1 = window(RIDE_B)
    h0 = floor(ts(RIDE_B["buy"]["at"]), HOUR)
    assert (s5, e5, s1, e1) == (h0 - WARM_M5_HOURS * HOUR, floor(ts(RIDE_B["sale"]["at"]), BAR),
                                h0 - WARM_HOURS * HOUR, h0 - HOUR)
    assert min(b.ts for p in MARKET_B.m5 for b in p) == s5


def test_5m_rsi_on_a_recording_without_the_warm_up_is_not_read(ride):
    # Ride A's 5-minute bars start at the buy's hour: too few for RSI 14 on 5m.
    next(l for l in ride["rulebook"]["lines"] if l["side"] == "entry" and l["n"] == 2)["frames"] = ["5m"]
    v = line(grade(ride, MARKET_A), "entry", 2)
    assert v["state"] == NOT_READ and v["evidence"] == "Too few bars before the buy to read RSI 14."


def test_5m_rsi_reads_nothing_after_the_buys_bar_and_nothing_before_its_day():
    buy, mk = ts(RIDE_B["buy"]["at"]), _mk(MARKET_B)
    base = rsi_at_buy("5m", buy, mk["h1_list"], mk["m5_list"])
    assert base == pytest.approx(41.7, abs=0.05)
    cut, start = floor(buy, BAR), floor(buy, HOUR) - WARM_M5_HOURS * HOUR
    outside = [dataclasses.replace(b, close=b.close * 3) if b.ts > cut else b for b in mk["m5_list"]]
    outside += [Bar(start - 300 * k, 1.0, 1.0, 1.0, 1.0, 1.0) for k in range(1, 20)]
    assert rsi_at_buy("5m", buy, mk["h1_list"], outside) == base
    inside = [dataclasses.replace(b, close=b.close * 3) if b.ts == cut else b for b in mk["m5_list"]]
    assert rsi_at_buy("5m", buy, mk["h1_list"], inside) != base


def test_cli_grades_ride_b_offline(tmp_path, capsys):
    code = main([str(ROOT / "samples" / "ride-B.json"), "--bars", str(Path(__file__).parent / "fixtures" / "ride-B"),
                 "--out", str(tmp_path)])
    assert code == 0 and "EXIT RULES · 1 followed · 1 not followed · 2 not read" in capsys.readouterr().out
    doc = json.loads((tmp_path / "ride-B-verdicts.json").read_text())
    assert doc["data"]["bars"] == ["1m", "5m", "1h"] and len(doc["data"]["pools"]) == 3
    assert "plan&#x27;s stop was 585.00" in (tmp_path / "ride-B-report.html").read_text()   # escaped, as the page is


# --- ride C: rulebook stamped before the trade, no plan, the line's own daily-close stop ---------

RIDE_C = json.loads((ROOT / "samples" / "ride-C.json").read_text())
MARKET_C = load_market(Path(__file__).parent / "fixtures" / "ride-C")


def test_ride_c_rulebook_predates_the_trade_so_there_is_no_late_note():
    from grader.grade import integrity
    assert integrity(RIDE_C) == []
    r = grade(RIDE_C, MARKET_C)
    assert r["late"] == [] and r["status"] == "graded"
    text = render(r)
    assert "ENTRY RULES · 1 followed · 1 not followed · 1 read privately · 5 not read" in text
    assert "EXIT RULES · 0 followed · 1 not followed · 1 not read · 3 does not apply" in text
    for n in (1, 2, 3):   # a ride is sold whole: no layers, trims or remainder
        v = line(r, "exit", n)
        assert v["state"] == NA and v["private"] and v["evidence"].startswith("A trade is sold whole")


def test_ride_c_fills_sit_inside_their_bars():
    r = grade(RIDE_C, MARKET_C)
    assert [(f["what"], f["inside"], f["gap_pct"]) for f in r["fills"]] == [("buy", True, 0.0), ("sale", True, 0.0)]


def test_ride_c_rsi_matches_the_playback():
    v = line(grade(RIDE_C, MARKET_C), "entry", 2)
    assert v["state"] == NOT_FOLLOWED and v["rsi"] == {"4h": 48.4, "1h": 64.2}


def test_ride_c_stop_is_the_lines_own_5_percent_on_daily_closes():
    v = line(grade(RIDE_C, MARKET_C), "exit", 4)
    assert v["state"] == NOT_FOLLOWED
    assert v["close_on"] == "2026-12-08" and round(v["close"], 2) == 130.35 and v["stop"] == 133.16
    assert "line's stop 133.16" in v["evidence"]


def test_ride_c_held_three_days():
    v = line(grade(RIDE_C, MARKET_C), "entry", 6)
    assert v["state"] == FOLLOWED and v["hours"] == pytest.approx(71.34, abs=0.01)


def test_prices_under_one_keep_four_significant_digits():
    """A cheap token's fills must not print as 0.00 (seen live on BONK and JUP, 2026-12-10)."""
    from grader.grade import px
    assert px(758.6) == "758.60"
    assert px(1234.5) == "1,234.50"
    assert px(1.0) == "1.00"
    assert px(0.20381) == "0.2038"
    assert px(0.0000019425) == "0.000001943"
    assert px(0) == "0.00"


# --- the starter rulebook: levels set as a percent from the buy, for any token ---------------

STARTER = json.loads((ROOT / "samples" / "starter-rulebook.json").read_text())["rulebook"]


def _starter_on_c(**plan):
    r = copy.deepcopy(RIDE_C)
    r["rulebook"] = copy.deepcopy(STARTER)
    r["plan"] = {"stop": None, "target": None, "words": None, "written_at": None, **plan}
    return r


def test_the_starter_rulebook_grades_ride_c_on_bars_alone():
    g = grade(_starter_on_c(), MARKET_C)
    states = {(l["side"], l["n"]): l["state"] for l in g["lines"]}
    assert states == {("entry", 1): NOT_FOLLOWED, ("entry", 2): NOT_READ,
                      ("exit", 1): NOT_FOLLOWED, ("exit", 2): NOT_FOLLOWED, ("exit", 3): FOLLOWED}


def test_a_stop_set_as_a_percent_below_the_buy():
    v = line(grade(_starter_on_c(), MARKET_C), "exit", 1)
    assert v["stop"] == pytest.approx(RIDE_C["buy"]["price"] * 0.95)
    assert v["evidence"].endswith("The line's stop is 5% below the buy at 140.16.")


def test_a_target_set_as_a_percent_above_the_buy():
    v = line(grade(_starter_on_c(), MARKET_C), "exit", 2)
    assert v["target"] == pytest.approx(RIDE_C["buy"]["price"] * 1.10)
    assert "the target was 154.18. The line's target is 10% above the buy at 140.16." in v["evidence"]


def test_the_plan_box_wins_over_the_lines_percent():
    v = line(grade(_starter_on_c(stop=100), MARKET_C), "exit", 1)
    assert v["state"] == FOLLOWED and v["stop"] == 100 and "plan's stop" in v["evidence"]
    assert "%" not in v["evidence"]


def test_a_percent_that_is_not_a_positive_number_is_not_read():
    for bad in ("five", 0, -5):
        r = _starter_on_c()
        next(l for l in r["rulebook"]["lines"] if l["side"] == "exit" and l["n"] == 1)["pct_below_entry"] = bad
        v = line(grade(r, MARKET_C), "exit", 1)
        assert v["state"] == NOT_READ and "pct_below_entry must be a number over 0" in v["evidence"]


def test_a_stop_percent_of_100_or_more_is_not_read():
    r = _starter_on_c(stop=None)
    r["rulebook"]["lines"][2]["pct_below_entry"] = 150
    v = line(grade(r, MARKET_C), "exit", 1)
    assert v["state"] == NOT_READ and "under 100" in v["evidence"]


def test_prices_that_are_not_numbers_still_print():
    from grader.grade import px
    assert px(float("nan")) == "nan" and px(float("inf")) == "inf" and px(0.99995) == "1.00"


def test_a_token_with_no_usdc_pool_is_graded_on_its_other_pools():
    """Paid in SOL, and only SOL pools: bars come in dollars, so any quote will do."""
    from grader.coingecko import CoingeckoError, Pool
    from grader.grade import fetch_market
    asked = []

    class Fake:
        mode = "fake"

        def busiest_pools(self, mint, quote_mint="usdc", n=3, made_by=None):
            asked.append(quote_mint)
            if quote_mint is not None:
                raise CoingeckoError(None, "/pools", "no matching pool")
            return [Pool("solpoolq", "TOKEN / SOL", "dex", mint, "sol", 1e6, "2021-01-01")]

        def bars_between(self, pool, start, end, timeframe="minute", aggregate=1):
            return []

    m = fetch_market(RIDE_C, Fake())
    assert asked == ["usdc", None] and m.pools == [{"name": "dex TOKEN / SOL …oolq"}]


# --- open trades (sale: null): a DCA agent's buy, graded while it is held --------------------

def _open(stamped="2026-11-01T00:00:00Z"):
    """Ride A's buy as an open trade under a rulebook stamped before it. Its buy's 5-minute bar is
    empty in the recording, as the main TSLAx pool's was at 22:00 UTC on Dec 4."""
    r = copy.deepcopy(RIDE_A)
    r["sale"] = None
    r["plan"] = {"stop": None, "target": None, "words": None, "written_at": None}
    r["rulebook"]["stamped_at"] = stamped
    return r


def test_open_trade_is_graded_open_and_checks_the_buy_only():
    r = grade(_open(), MARKET_A)
    assert r["status"] == "open" and r["late"] == []
    assert r["sale"] is None and r["change_pct"] is None
    (buy,) = r["fills"]
    assert buy["what"] == "buy"


def test_open_trade_with_an_empty_buy_bar_is_not_checked_not_refused():
    r = grade(_open(), MARKET_A)
    (buy,) = r["fills"]
    assert buy["bar"] is None and buy["inside"] is False and "not checked" in buy["why"]
    assert r["status"] == "open" and r["lines"]
    assert any("Fill check: the buy — no pool traded" in x for x in render(r).splitlines())


def test_open_trade_with_a_buy_far_off_its_bar_is_refused():
    r = _open()
    r["buy"] = {"at": RIDE_A["sale"]["at"], "price": 900.0}   # the sale's bar has trades; 900 is far above it
    g = grade(r, MARKET_A)
    assert g["status"] == "refused" and len(g["refusal"]) == 1 and g["refusal"][0].startswith("The buy at 900.00")


def test_open_trade_reads_entry_lines_and_leaves_sale_lines_not_read():
    closed, opened = grade(_open() | {"sale": RIDE_A["sale"]}, MARKET_A), grade(_open(), MARKET_A)
    assert line(opened, "entry", 2) == line(closed, "entry", 2)          # RSI at the buy: the same either way
    for side, n in (("entry", 6), ("exit", 4), ("exit", 5)):              # held, stop, target need a sale
        assert line(opened, side, n)["state"] == NOT_READ and "the trade is open" in line(opened, side, n)["evidence"]
    assert line(opened, "exit", 1)["state"] == line(closed, "exit", 1)["state"]   # a private line passes through


def test_open_trade_exit_line_without_a_kind_says_the_trade_is_open():
    r = _open()
    r["rulebook"]["lines"].append({"n": 6, "side": "exit", "kind": None, "words": "Zero sales."})
    assert "the trade is open" in line(grade(r, MARKET_A), "exit", 6)["evidence"]


def test_open_trade_late_rulebook_is_still_noted_and_a_plan_is_never_late():
    r = _open(stamped="2026-11-29T15:59:53Z")
    r["plan"]["written_at"] = "2026-12-01T00:00:00Z"
    g = grade(r, MARKET_A)
    assert g["status"] == "open, rules written after the trade"
    assert len(g["late"]) == 1 and "rulebook was stamped" in g["late"][0]


def test_open_trade_terminal_and_page_say_open_not_sold():
    r = grade(_open(), MARKET_A)
    assert render(r).splitlines()[0].endswith("at 693.21 · open")
    page = render_html(r)
    assert "the trade is open" in page and "Change" not in page


def test_open_trade_window_ends_at_the_buy_and_fetches_no_minutes():
    from grader.coingecko import Pool
    from grader.grade import fetch_market
    asked = {}

    class Fake:
        mode = "keyless"

        def busiest_pools(self, mint, quote_mint="usdc", n=3, made_by=None):
            asked["made_by"] = made_by
            return [Pool("poolq", "TOKEN / USDC", "dex", mint, "usdc", 1e6, "2021-01-01")]

        def bars_between(self, pool, start, end, timeframe="minute", aggregate=1):
            asked.setdefault("frames", set()).add((timeframe, aggregate, end))
            return []

    r = _open()
    _, e5, _, _ = window(r)
    assert e5 == floor(BUY_A, BAR)
    m = fetch_market(r, Fake())
    assert asked["made_by"] == r["buy"]["at"] and m.m1 is None
    assert ("minute", 1) not in {(t, a) for t, a, _ in asked["frames"]}
    assert grade(r, m)["data"]["bars"] == ["5m", "1h"]


def test_web_cache_key_takes_an_open_trade():
    from grader.web import cache_key
    assert cache_key(_open()) != cache_key(_open() | {"sale": RIDE_A["sale"]})


# --- trade D: a DCA agent's open buy of TSLA, priced on TSLAx ---------------------------------

TRADE_D = json.loads((ROOT / "samples" / "trade-D.json").read_text())
MARKET_D = load_market(Path(__file__).parent / "fixtures" / "trade-D")


def test_trade_d_is_open_under_a_book_written_before_the_buy():
    from grader.grade import integrity
    assert integrity(TRADE_D) == []
    r = grade(TRADE_D, MARKET_D)
    assert r["status"] == "open" and r["late"] == []
    text = render(r)
    assert text.splitlines()[0] == "TSLA · trade-D · bought Dec 11 13:59 UTC at 347.87 · open"
    assert "ENTRY RULES · 2 followed · 0 not followed · 2 read privately · 0 not read · 1 does not apply" in text
    assert "EXIT RULES · 0 followed · 0 not followed · 1 not read" in text


def test_trade_d_buy_sits_within_two_percent_of_its_bar():
    (buy,) = grade(TRADE_D, MARKET_D)["fills"]
    assert buy["what"] == "buy" and buy["bar"] is not None and 0 < buy["gap_pct"] < 2


def test_trade_d_rsi_4h_is_under_70():
    v = line(grade(TRADE_D, MARKET_D), "entry", 4)
    assert v["state"] == FOLLOWED and v["rsi"] == {"4h": 31.2}


def test_trade_d_exit_line_is_not_read_while_open():
    v = line(grade(TRADE_D, MARKET_D), "exit", 1)
    assert v["state"] == NOT_READ and "the trade is open" in v["evidence"]


def test_trade_d_fill_line_is_graded_by_the_fill_check():
    v = line(grade(TRADE_D, MARKET_D), "entry", 5)
    assert v["state"] == FOLLOWED and 0 < v["gap_pct"] < 2
    assert v["evidence"].startswith("The buy at 347.87 is 0.4% above the pools' 5-minute bar (346.01–346.49, Dec 11 13:55 UTC)")


def test_fill_line_inside_its_bar_and_on_an_empty_bar():
    closed = copy.deepcopy(RIDE_C)
    closed["rulebook"]["lines"] += [{"n": 9, "side": "entry", "kind": "fill", "words": "Buy at the market."},
                                    {"n": 9, "side": "exit", "kind": "fill", "words": "Sell at the market."}]
    r = grade(closed, MARKET_C)
    assert line(r, "entry", 9)["state"] == FOLLOWED and "sits inside" in line(r, "entry", 9)["evidence"]
    assert line(r, "exit", 9)["evidence"].startswith("The sale at")
    opened = _open()
    opened["rulebook"]["lines"] += [{"n": 9, "side": "entry", "kind": "fill", "words": "Buy at the market."},
                                    {"n": 9, "side": "exit", "kind": "fill", "words": "Sell at the market."}]
    r = grade(opened, MARKET_A)   # ride A's buy bar is empty in the recording
    assert line(r, "entry", 9)["state"] == NOT_READ and "was not checked" in line(r, "entry", 9)["evidence"]
    assert line(r, "exit", 9)["state"] == NOT_READ and "the trade is open" in line(r, "exit", 9)["evidence"]


def test_fill_line_with_an_odd_side_on_an_open_trade_reads_the_buy_and_never_crashes():
    r = _open()
    r["rulebook"]["lines"].append({"n": 9, "side": "Entry", "kind": "fill", "words": "Buy at the market."})
    g = grade(r, MARKET_A)
    (v,) = [l for l in g["lines"] if l["n"] == 9 and l["kind"] == "fill"]
    assert v["state"] == NOT_READ and "was not checked" in v["evidence"]   # ride A's buy bar is empty


# --- the fill's gap in dollars ------------------------------------------------------------

def _late_proof(ride):
    ride["rulebook"]["stamped_at"] = "2026-11-01T00:00:00Z"
    ride["plan"]["written_at"] = "2026-11-07T19:00:00Z"
    return ride


def test_gap_costs_dollars_when_the_fill_has_a_size(ride):
    low = 756.9580609678367
    _late_proof(ride)["sale"].update(price=low * 0.99, size=10)      # sold 10 tokens 1% under the bar's low
    r = grade(ride, MARKET_A)
    sale = next(f for f in r["fills"] if f["what"] == "sale")
    assert sale["cost_usd"] == pytest.approx(low * 0.01 * 10, abs=0.01)
    assert "On 10 tokens that is about $75.70 less than the lowest market price." in render(r)
    assert "less than the lowest market price" in render_html(r)


def test_gap_in_the_traders_favour_is_said_so(ride):
    _late_proof(ride)["sale"].update(price=ride["sale"]["price"] * 1.01, size=10)   # sold above the bar
    r = grade(ride, MARKET_A)
    sale = next(f for f in r["fills"] if f["what"] == "sale")
    if sale["gap_pct"]:                                               # only when the price left the bar
        assert sale["cost_usd"] < 0 and "more than the highest market price" in render(r)


def test_no_size_no_dollars(ride):
    _late_proof(ride)["sale"]["price"] = 756.9580609678367 * 0.99
    r = grade(ride, MARKET_A)
    assert all("cost_usd" not in f for f in r["fills"])
    assert "tokens that is" not in render(r)


def test_data_checks_fold_shows_counts_key_figures_and_escapes_notes(ride):
    _late_proof(ride)["sale"].update(price=756.9580609678367 * 0.99, size=10, note="<i>x</i>")
    page = render_html(grade(ride, MARKET_A))
    assert "<details class=dc>" in page and "<details class=dc open" not in page      # quiet by default
    assert "1 within 2%" in page and "<b>1.0% below</b>" in page and "<b>$75.70</b>" in page
    assert "&lt;i&gt;x&lt;/i&gt;" in page and "<i>x</i>" not in page


def test_report_says_where_the_trade_was_made_and_where_it_was_priced():
    page = render_html(grade(RIDE_A, MARKET_A))
    assert "<p class=lbl>Where</p><b>Ride Markets ride on Solana: bought through Jupiter, sold by Ride&#x27;s program</b> · MU token" in page
    assert "price checked on 3 Coingecko pools on meteora, zerofi, raydium-clmm" in page
    d = json.loads((ROOT / "samples" / "trade-D.json").read_text())
    page = render_html(grade(d, load_market(ROOT / "tests" / "fixtures" / "trade-D")))
    assert "<b>Baglab DCA bot, paper trade:" in page and "not sent to Solana" in page and "<h1>TSLA · DCA</h1>" in page


def test_report_names_the_transactions_of_a_chain_trade(ride):
    ride.update(venue="Jupiter Perps long on Solana")
    ride["buy"]["tx"], ride["sale"]["tx"] = "abcd…wxyz", "efgh…stuv"
    page = render_html(grade(ride, MARKET_A))
    assert "<b>Jupiter Perps long on Solana</b>" in page
    assert "read from transactions buy <span class=mono>abcd…wxyz</span>, sale <span class=mono>efgh…stuv</span>" in page
