"""Offline tests for rides read from the chain (grader/solana.py and `rulebook-grader from-tx`).

Transactions here are built by hand in the shape getTransaction (jsonParsed) answered on
2026-12-08, owners already renamed as redact() renames them. Signatures are made at run time
from fixed bytes, so no real signature, and no wallet it would lead to, is in the repo.
"""

import copy
import io
import json
import urllib.error
from pathlib import Path

import pytest

from grader import solana
from grader.coingecko import USDC_MINT
from grader.grade import FOLLOWED, grade, load_market, main
from grader.solana import ChainError, Rpc, check_signature, read_swap, redact, ride_from_swaps

ROOT = Path(__file__).resolve().parent.parent
FIX_A = Path(__file__).parent / "fixtures" / "ride-A"
RIDE_A = json.loads((ROOT / "samples" / "ride-A.json").read_text())
MU = RIDE_A["mint"]
OTHER = "token1"


def b58(raw: bytes) -> str:
    n = int.from_bytes(raw, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = solana.B58[r] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\0"))) + out


SIG_BUY = b58(bytes(range(1, 65)))
SIG_SALE = b58(bytes(range(65, 129)))


def tx(block_time, moves, payer="payer", err=None):
    """moves: [(owner, mint, before, after, decimals)] in base units."""
    pre, post = [], []
    for i, (owner, mint, before, after, dec) in enumerate(moves):
        if before is not None:
            pre.append({"accountIndex": i, "mint": mint, "owner": owner,
                        "uiTokenAmount": {"amount": str(before), "decimals": dec}})
        if after is not None:
            post.append({"accountIndex": i, "mint": mint, "owner": owner,
                         "uiTokenAmount": {"amount": str(after), "decimals": dec}})
    return {"blockTime": block_time, "meta": {"err": err, "preTokenBalances": pre, "postTokenBalances": post},
            "transaction": {"message": {"accountKeys": [{"pubkey": payer, "signer": True}]}}}


# Ride A's fills: 1.7837 MU bought at 693.2112, sold at 758.6019; MU has 8 decimals, USDC 6.
BUY_T, SALE_T = 1794079865, 1794383666          # 2026-11-07T19:31:05Z, 2026-11-11T07:54:26Z
SIZE = 178_370_000
BUY_USDC = round(1.7837 * 693.211237948089 * 1e6)
SALE_USDC = round(1.7837 * 758.6018605829768 * 1e6)
SPLIT = round(1.7837 * (758.6018605829768 - 720.82) * 1e6)


def buy_tx():
    return tx(BUY_T, [
        ("walletq", MU, None, SIZE, 8),                           # account opened by the buy
        ("walletq", USDC_MINT, 5_000_000_000, 5_000_000_000 - BUY_USDC, 6),
        ("pool", MU, 900_000_000_000, 900_000_000_000 - SIZE, 8),
        ("pool", USDC_MINT, 7_000_000_000_000, 7_000_000_000_000 + BUY_USDC, 6),
    ], payer="relayq")


def sale_tx():
    """The pool pays the swap's own price; the trader passes a profit split on in the same transaction."""
    return tx(SALE_T, [
        ("walletq", MU, SIZE, 0, 8),
        ("walletq", USDC_MINT, 1_000_000, 1_000_000 + SALE_USDC - SPLIT, 6),
        ("pool", MU, 1_000_000_000, 1_000_000_000 + SIZE, 8),
        ("pool", USDC_MINT, 9_000_000_000_000, 9_000_000_000_000 - SALE_USDC, 6),
        ("splitq", USDC_MINT, 0, SPLIT, 6),
    ], payer="walletq")


# --- signatures ---------------------------------------------------------------------------

def test_a_signature_is_64_bytes_of_base58():
    assert check_signature(SIG_BUY) == SIG_BUY
    with pytest.raises(ChainError, match="not a transaction signature"):
        check_signature(MU)                                       # 32 bytes: an address
    with pytest.raises(ChainError, match="not a transaction signature"):
        check_signature(SIG_BUY[:-1] + "0")                       # 0 is not base58
    with pytest.raises(ChainError):
        check_signature("")


def test_a_ride_keeps_only_the_signature_tail():
    assert solana.short(SIG_BUY) == "…" + SIG_BUY[-8:]


# --- one swap -----------------------------------------------------------------------------

def test_buy_price_is_read_from_the_counterparty():
    s = read_swap(buy_tx(), "buy", SIG_BUY)
    assert s.mint == MU and s.at == "2026-11-07T19:31:05Z"
    assert s.size == pytest.approx(1.7837)
    assert s.price == pytest.approx(693.211237948089, rel=1e-6)
    assert s.tx == "…" + SIG_BUY[-8:]


def test_sale_price_ignores_a_split_paid_in_the_same_transaction():
    s = read_swap(sale_tx(), "sale", SIG_SALE)
    assert s.price == pytest.approx(758.6018605829768, rel=1e-6)
    assert s.trader_price == pytest.approx(720.82, rel=1e-6)      # the fee payer is the trader here
    note = solana.fill(s)["note"]
    assert "720.82 is what reached the trader's wallet" in note


def test_the_fee_payer_need_not_be_the_trader():
    s = read_swap(buy_tx(), "buy", SIG_BUY)                       # paid by a relayer that moved nothing
    assert s.trader_price is None and "note" not in solana.fill(s)


def test_a_pool_paid_into_another_owner_is_read_without_the_fee():
    """Seen live 2026-12-08 (BONK): the pool's token and USDC vaults had different owners, and an
    app took a USDC fee to a third account in the same transaction. The fee stays out of the price."""
    t = tx(BUY_T, [
        ("buyerq", MU, 0, SIZE, 8), ("buyerq", USDC_MINT, BUY_USDC + 444, 0, 6),
        ("sellerq", MU, SIZE, 0, 8), ("proceedsq", USDC_MINT, 0, BUY_USDC, 6), ("feeq", USDC_MINT, 0, 444, 6),
    ], payer="buyerq")
    s = read_swap(t, "buy", SIG_BUY)
    assert s.basis == "pool"
    assert s.price == pytest.approx(BUY_USDC / 1e6 / 1.7837)
    assert s.trader_price == pytest.approx((BUY_USDC + 444) / 1e6 / 1.7837)
    assert "Read from the pool's side" in solana.fill(s)["note"]


def test_with_no_one_else_paid_the_trader_side_is_read():
    """The money went somewhere no token balance shows (native SOL to a program, say): the
    trader's own side is all there is, fees included."""
    t = tx(BUY_T, [("buyerq", MU, 0, SIZE, 8), ("buyerq", USDC_MINT, BUY_USDC + 444, 0, 6),
                   ("sellerq", MU, SIZE, 0, 8)], payer="buyerq")
    s = read_swap(t, "buy", SIG_BUY)
    assert s.basis == "trader"
    assert s.price == pytest.approx((BUY_USDC + 444) / 1e6 / 1.7837)
    assert "Read from the trader's side" in solana.fill(s)["note"]


def test_a_known_wallet_catches_a_sale_given_as_a_buy():
    with pytest.raises(ChainError, match="this is a sale"):
        read_swap(sale_tx(), "buy", SIG_SALE)                     # the fee payer is the trader
    with pytest.raises(ChainError, match="this is a buy"):
        read_swap(buy_tx(), "sale", SIG_BUY, wallet="walletq")


def test_a_failed_transaction_is_refused():
    t = buy_tx()
    t["meta"]["err"] = {"InstructionError": [2, "Custom"]}
    with pytest.raises(ChainError, match="failed on chain"):
        read_swap(t, "buy", SIG_BUY)


def test_a_transfer_with_no_usdc_is_refused():
    t = tx(BUY_T, [("a", MU, SIZE, 0, 8), ("b", MU, 0, SIZE, 8)])
    with pytest.raises(ChainError, match="not paid in USDC, USDT or SOL"):
        read_swap(t, "buy", SIG_BUY)


def test_a_route_through_another_token_is_refused():
    t = tx(BUY_T, [
        ("walletq", MU, 0, SIZE, 8), ("walletq", USDC_MINT, BUY_USDC, 0, 6),
        ("pool1", USDC_MINT, 0, BUY_USDC, 6), ("pool1", OTHER, 10**9, 0, 9),
        ("pool2", OTHER, 0, 10**9, 9), ("pool2", MU, SIZE, 0, 8),
    ])
    with pytest.raises(ChainError, match="a route through another token"):
        read_swap(t, "buy", SIG_BUY)


SOL = solana.SOL_MINT
SOL_AT = {"SOL 2026-11-07T19:31:00Z": 160.0}       # dollars a SOL at the buy's minute


def sol_buy():
    """Ride A's buy paid in SOL: 1236.4 dollars is 7.72757 SOL at 160. The trader's wrapped SOL
    was opened and closed in the transaction, so only the pool's side shows it."""
    lamports = round(BUY_USDC / 1e6 / 160.0 * 1e9)
    return tx(BUY_T, [("walletq", MU, 0, SIZE, 8), ("poolq", MU, SIZE, 0, 8),
                      ("poolq", SOL, 10**12, 10**12 + lamports, 9)], payer="walletq")


def test_a_buy_paid_in_sol_is_priced_in_dollars_at_its_minute():
    s = read_swap(sol_buy(), "buy", SIG_BUY, usd=solana.Prices(known=SOL_AT))
    assert s.price == pytest.approx(693.211237948089, rel=1e-6)
    assert s.paid == {"SOL": pytest.approx(BUY_USDC / 1e6 / 160)} and s.rates == {"SOL": 160.0}
    assert "SOL at 160.00 a SOL" in solana.fill(s)["note"]


def test_a_sol_price_is_read_once_from_the_deepest_sol_pool():
    from grader.coingecko import Bar, Pool
    calls = []

    class Fake:
        def best_pool(self, mint, quote):
            calls.append((mint, quote))
            return Pool("solpool", "SOL / USDC", "dex", mint, quote, 1e9, "2021-01-01")

        def ohlcv(self, pool, tf, agg, before, limit):
            assert (pool, tf, agg, limit) == ("solpool", "minute", 1, 1)
            return [Bar(before, 159, 161, 159, 160, 1)]

    usd = solana.Prices(client=Fake)
    assert usd(SOL, "2026-11-07T19:31:05Z") == 160.0 and usd(SOL, "2026-11-07T19:31:59Z") == 160.0
    assert usd(SOL, "2026-11-07T19:32:00Z") == 160.0
    assert calls == [(SOL, USDC_MINT)] and usd.known["SOL 2026-11-07T19:31:00Z"] == 160.0   # one pool ask


def test_a_minute_with_no_sol_bar_is_refused_not_guessed():
    from grader.coingecko import Bar, Pool

    class Fake:
        def best_pool(self, mint, quote):
            return Pool("solpool", "SOL / USDC", "dex", mint, quote, 1e9, "2021-01-01")

        def ohlcv(self, pool, tf, agg, before, limit):
            return [Bar(before - 240, 150, 151, 149, 150, 1)]     # the last bar is four minutes old

    with pytest.raises(ChainError, match="no SOL/USDC 1-minute bar at 2026-11-07T19:31:00Z"):
        solana.Prices(client=Fake)(SOL, "2026-11-07T19:31:05Z")


def test_sol_itself_is_a_ride_in_sol_priced_in_dollars():
    """Buy SOL with USDC, sell it back: SOL is the token here, not what the token was paid in."""
    t = tx(BUY_T, [("walletq", SOL, 0, 10**9, 9), ("walletq", USDC_MINT, 160_000_000, 0, 6),
                   ("poolq", SOL, 10**12, 10**12 - 10**9, 9), ("poolq", USDC_MINT, 0, 160_000_000, 6)])
    s = read_swap(t, "buy", SIG_BUY)
    assert s.mint == SOL and s.price == pytest.approx(160.0) and s.size == 1.0 and s.rates is None


def test_a_stray_wrapped_sol_move_never_asks_for_a_sol_price():
    """A USDC trade through a pool that keeps its vaults under different owners, with some account's
    wrapped SOL moving too (rent, a fee): the USDC leg is the pool's, and SOL is never priced."""
    t = tx(BUY_T, [
        ("buyerq", MU, 0, SIZE, 8), ("buyerq", USDC_MINT, BUY_USDC, 0, 6), ("buyerq", SOL, 5000, 0, 9),
        ("sellerq", MU, SIZE, 0, 8), ("proceedsq", USDC_MINT, 0, BUY_USDC, 6), ("rentq", SOL, 0, 5000, 9),
    ], payer="buyerq")
    s = read_swap(t, "buy", SIG_BUY)                               # no SOL price at hand
    assert s.basis == "pool" and s.price == pytest.approx(693.211237948089, rel=1e-6)
    assert s.trader_price is None and s.rates is None


def test_sol_with_no_price_at_hand_is_refused():
    with pytest.raises(ChainError, match="no SOL price is recorded"):
        read_swap(sol_buy(), "buy", SIG_BUY)


def test_a_token_paid_for_with_another_token_is_refused():
    t = tx(BUY_T, [("walletq", MU, 0, SIZE, 8), ("walletq", OTHER, 10**9, 0, 9),
                   ("poolq", MU, SIZE, 0, 8), ("poolq", OTHER, 0, 10**9, 9)])
    with pytest.raises(ChainError, match="not paid in USDC, USDT or SOL"):
        read_swap(t, "buy", SIG_BUY)


def test_usdc_alone_is_refused():
    t = tx(BUY_T, [("a", USDC_MINT, 5, 0, 6), ("b", USDC_MINT, 0, 5, 6)])
    with pytest.raises(ChainError, match="no token other than USDC"):
        read_swap(t, "buy", SIG_BUY)


# --- a ride -------------------------------------------------------------------------------

def swaps():
    return read_swap(buy_tx(), "buy", SIG_BUY), read_swap(sale_tx(), "sale", SIG_SALE)


def test_signatures_given_in_the_wrong_order_are_refused():
    b, s = swaps()
    s.side, b.side = "buy", "sale"
    with pytest.raises(ChainError, match="is not before the sale"):
        ride_from_swaps(s, b, rulebook=RIDE_A["rulebook"])


def test_two_tokens_are_refused():
    b, s = swaps()
    s.mint = USDC_MINT
    with pytest.raises(ChainError, match="trade different tokens"):
        ride_from_swaps(b, s, rulebook=RIDE_A["rulebook"])


def test_a_ride_from_the_chain_grades_like_ride_a():
    b, s = swaps()
    ride = ride_from_swaps(b, s, rulebook=copy.deepcopy(RIDE_A["rulebook"]), plan=dict(RIDE_A["plan"]),
                           id="ride-A", ticker="MU")
    market = load_market(FIX_A)
    chain, typed = grade(ride, market), grade(copy.deepcopy(RIDE_A), market)
    assert chain["status"] == typed["status"]
    assert [(l["side"], l["n"], l["state"]) for l in chain["lines"]] == \
           [(l["side"], l["n"], l["state"]) for l in typed["lines"]]
    buy, sale = chain["fills"]
    assert buy["tx"] and buy["gap_pct"] is None      # no pool traded in the buy's bar, as with the typed ride
    assert sale["tx"] and sale["inside"]


def test_no_wallet_or_whole_signature_reaches_the_ride():
    b, s = swaps()
    text = json.dumps(ride_from_swaps(b, s, rulebook=RIDE_A["rulebook"]))
    for word in ("walletq", "relayq", "splitq", SIG_BUY, SIG_SALE):
        assert word not in text


# --- recordings ---------------------------------------------------------------------------

def test_redact_renames_owners_and_drops_the_rest():
    t = sale_tx()
    t["transaction"]["signatures"] = [SIG_SALE]
    t["meta"]["logMessages"] = ["Program x invoke [1]"]
    r = redact(t, (USDC_MINT, MU))
    text = json.dumps(r)
    assert SIG_SALE not in text and "logMessages" not in text
    assert {b["owner"] for b in r["meta"]["postTokenBalances"]} == {"payer", "owner1", "owner2"}
    assert read_swap(r, "sale", SIG_SALE).price == read_swap(sale_tx(), "sale", SIG_SALE).price
    assert redact(tx(BUY_T, [("a", "Xyz", 0, 1, 0)]), (USDC_MINT,))["meta"]["postTokenBalances"][0]["mint"] == "token1"


# --- RPC ----------------------------------------------------------------------------------

class Answer(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def opener(*answers):
    seen = []

    def open_(req, timeout=None):
        seen.append(json.loads(req.data))
        a = answers[len(seen) - 1]
        if isinstance(a, Exception):
            raise a
        return Answer(json.dumps(a).encode())
    open_.seen = seen
    return open_


def test_rpc_asks_for_a_finalized_parsed_transaction():
    op = opener({"jsonrpc": "2.0", "id": 1, "result": buy_tx()})
    assert Rpc("http://rpc.invalid", opener=op).transaction(SIG_BUY)["blockTime"] == BUY_T
    method, params = op.seen[0]["method"], op.seen[0]["params"]
    assert method == "getTransaction" and params[0] == SIG_BUY
    assert params[1] == {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1, "commitment": "finalized"}


def test_rpc_waits_out_a_json_rate_limit():
    waits = []
    op = opener({"error": {"code": 429, "message": "Too many requests for a specific RPC call"}},
                {"result": buy_tx()})
    assert Rpc("http://rpc.invalid", opener=op, sleep=waits.append).transaction(SIG_BUY)
    assert waits == [5.0]


def test_rpc_says_when_it_stays_rate_limited_and_never_shows_its_url():
    url = "https://rpc.invalid/?api-key=secret"
    op = opener(*[urllib.error.HTTPError(url, 429, "busy", {}, None)] * 3)
    with pytest.raises(ChainError, match="rate limiting") as e:
        Rpc(url, max_retries=2, opener=op, sleep=lambda s: None).transaction(SIG_BUY)
    assert "secret" not in str(e.value) and "secret" not in repr(Rpc(url))


def test_rpc_says_a_missing_transaction_is_missing():
    with pytest.raises(ChainError, match="not found"):
        Rpc("http://rpc.invalid", opener=opener({"result": None})).transaction(SIG_BUY)


# --- the command --------------------------------------------------------------------------

def test_from_tx_grades_offline_and_writes_the_ride(tmp_path, capsys):
    txdir = tmp_path / "tx"
    solana.save_tx(txdir, "buy", buy_tx(), (USDC_MINT, MU))
    solana.save_tx(txdir, "sale", sale_tx(), (USDC_MINT, MU))
    code = main(["from-tx", SIG_BUY, SIG_SALE, "--rulebook", str(ROOT / "samples" / "ride-A.json"),
                 "--id", "ride-A", "--tx", str(txdir), "--bars", str(FIX_A), "--out", str(tmp_path),
                 "--write", str(tmp_path / "ride.json")])
    out = capsys.readouterr().out
    assert code == 0
    assert out.startswith("MU · ride-A · bought Nov 7 19:31 UTC at 693.21")
    assert f"the buy (transaction …{SIG_BUY[-8:]}) — no pool traded" in out
    assert f"the sale at 758.60, read on chain from transaction …{SIG_SALE[-8:]}, sits inside" in out
    ride = json.loads((tmp_path / "ride.json").read_text())
    assert ride["source"] == "chain" and ride["plan"]["stop"] == 644
    assert (tmp_path / "ride-A-report.html").exists()


def test_from_tx_flags_set_the_plan(tmp_path):
    txdir = tmp_path / "tx"
    solana.save_tx(txdir, "buy", buy_tx(), (USDC_MINT, MU))
    solana.save_tx(txdir, "sale", sale_tx(), (USDC_MINT, MU))
    main(["from-tx", SIG_BUY, SIG_SALE, "--rulebook", str(ROOT / "samples" / "ride-A.json"), "--tx", str(txdir),
          "--bars", str(FIX_A), "--out", str(tmp_path), "--stop", "600", "--target", "700",
          "--plan-written-at", "2026-11-07T19:00:00Z", "--write", str(tmp_path / "ride.json")])
    plan = json.loads((tmp_path / "ride.json").read_text())["plan"]
    assert (plan["stop"], plan["target"], plan["written_at"]) == (600, 700, "2026-11-07T19:00:00Z")


def test_from_tx_refuses_a_bad_signature_plainly(capsys):
    assert main(["from-tx", "abc", SIG_SALE, "--rulebook", str(ROOT / "samples" / "ride-A.json"),
                 "--tx", "nowhere"]) == 1
    assert "not a transaction signature" in capsys.readouterr().err


def test_from_tx_keeps_private_verdicts_only_for_the_same_ride(tmp_path):
    txdir = tmp_path / "tx"
    late = buy_tx()
    late["blockTime"] += 600                       # ten minutes off ride A's buy: another ride
    solana.save_tx(txdir, "buy", late, (USDC_MINT, MU))
    solana.save_tx(txdir, "sale", sale_tx(), (USDC_MINT, MU))
    main(["from-tx", SIG_BUY, SIG_SALE, "--rulebook", str(ROOT / "samples" / "ride-A.json"), "--tx", str(txdir),
          "--bars", str(FIX_A), "--out", str(tmp_path), "--id", "other"])
    lines = json.loads((tmp_path / "other-verdicts.json").read_text())["lines"]
    privates = [l for l in lines if l["kind"] == "private"]
    assert privates and all(l["state"] == "not read" and "given for another ride" in l["evidence"] for l in privates)


def test_from_tx_on_ride_a_keeps_its_private_verdicts(tmp_path):
    txdir = tmp_path / "tx"
    solana.save_tx(txdir, "buy", buy_tx(), (USDC_MINT, MU))
    solana.save_tx(txdir, "sale", sale_tx(), (USDC_MINT, MU))
    main(["from-tx", SIG_BUY, SIG_SALE, "--rulebook", str(ROOT / "samples" / "ride-A.json"), "--tx", str(txdir),
          "--bars", str(FIX_A), "--out", str(tmp_path), "--id", "ride-A"])
    lines = json.loads((tmp_path / "ride-A-verdicts.json").read_text())["lines"]
    assert all(l["state"] != "not read" for l in lines if l["kind"] == "private")
