"""A ride read from the chain: two Solana transaction signatures, the buy swap and the sale swap.

Each swap's price is read from its counterparty, not from the trader: on a buy, every owner whose
balance of the token fell (the pools that sold it) and the USDC those owners took in; on a sale,
every owner whose balance of the token rose and the USDC they paid out. That is the swap's own
price. A fee or a profit split paid in USDC inside the same transaction moves no token, so it
never touches the price, and the trader's wallet is never needed: a relayer or an executor may
pay the fee and sign.

Shapes confirmed by live calls on 2026-12-08 (getTransaction, jsonParsed, mainnet-beta):
- meta.preTokenBalances / postTokenBalances rows carry accountIndex, mint, owner and
  uiTokenAmount {amount (string, base units), decimals}. An account opened or closed in the
  transaction appears on one side only.
- The fee payer is often not an owner of any moved balance.
- The public RPC answers a burst of getTransaction asks with a JSON error, not an HTTP 429.
- Version 1 transactions are live; asking with maxSupportedTransactionVersion 0 refuses them.

What a ride keeps from the chain: the mint, each swap's time, price and size, and the last
eight characters of each signature. Never a wallet, an owner, a token account or a whole
signature: a whole signature leads to the wallet.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from grader.coingecko import USDC_MINT, CoingeckoError

PUBLIC_RPC = "https://api.mainnet-beta.solana.com"
MAX_TX_VERSION = 1  # v1 transactions are live on mainnet (seen 2026-12-08); asking for 0 refuses them
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
TAIL = 8           # signature characters a ride keeps
SPLIT_NOTE = 0.005  # the trader's own USDC differs from the swap's by more than this: say so
SOL_MINT = "So11111111111111111111111111111111111111112"   # wrapped SOL, as pools hold it
USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
DOLLARS = (USDC_MINT, USDT_MINT)   # counted at one dollar
QUOTES = DOLLARS + (SOL_MINT,)     # what a token may be paid in; SOL is priced from Coingecko at the minute
QUOTE_NAMES = {USDC_MINT: "USDC", USDT_MINT: "USDT", SOL_MINT: "SOL"}


class ChainError(Exception):
    """A signature that cannot become a fill. The message never holds an RPC URL or a key."""


def short(sig: str) -> str:
    return "…" + sig[-TAIL:]


def check_signature(sig: str) -> str:
    """A transaction signature is 64 bytes in base58 (87 or 88 characters)."""
    s = (sig or "").strip()
    if not s or any(c not in B58 for c in s):
        raise ChainError(f"not a transaction signature: {s[:12]!r}…" if len(s) > 12 else
                         f"not a transaction signature: {s!r}")
    n = 0
    for c in s:
        n = n * 58 + B58.index(c)
    size = (n.bit_length() + 7) // 8 + (len(s) - len(s.lstrip("1")))
    if size != 64:
        raise ChainError(f"not a transaction signature: {short(s)} is {size} bytes, a signature is 64")
    return s


# --- RPC ----------------------------------------------------------------------------------

class Rpc:
    """Solana JSON-RPC over urllib. URL from SOLANA_RPC_URL, else the public mainnet endpoint.
    The URL may carry a provider key, so it is never printed, logged or put in an error."""

    def __init__(self, url: str | None = None, *, max_retries: int = 4, backoff: float = 5.0,
                 opener=None, sleep=time.sleep):
        self._url = (url or os.environ.get("SOLANA_RPC_URL", "") or PUBLIC_RPC).strip()
        self.max_retries = max_retries
        self.backoff = backoff
        self._open = opener or urllib.request.urlopen
        self._sleep = sleep

    def __repr__(self) -> str:
        return f"Rpc(public={self._url == PUBLIC_RPC})"

    def _call(self, method: str, params: list):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        req = urllib.request.Request(self._url, body, {"Content-Type": "application/json",
                                                       "User-Agent": "rulebook-grader/0.1"})
        for attempt in range(self.max_retries + 1):
            busy = False
            try:
                with self._open(req, timeout=30) as resp:
                    doc = json.loads(resp.read())
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    busy = True
                else:
                    raise ChainError(f"{method}: the Solana RPC answered HTTP {e.code}") from None
            except (urllib.error.URLError, OSError) as e:
                reason = getattr(e, "reason", None) or type(e).__name__
                raise ChainError(f"{method}: the Solana RPC could not be reached ({reason})") from None
            except ValueError:
                raise ChainError(f"{method}: the Solana RPC answer is not JSON") from None
            if not busy:
                err = doc.get("error") if isinstance(doc, dict) else None
                if not err:
                    return doc.get("result")
                code, msg = err.get("code"), str(err.get("message", ""))
                busy = code in (429, -32429) or "too many" in msg.lower() or "rate limit" in msg.lower()
                if not busy:
                    raise ChainError(f"{method}: the Solana RPC refused ({code}: {msg[:120]})")
            if attempt < self.max_retries:
                self._sleep(self.backoff * (attempt + 1))
        raise ChainError(f"{method}: the Solana RPC is rate limiting; set SOLANA_RPC_URL to a provider endpoint")

    def transaction(self, sig: str) -> dict:
        tx = self._call("getTransaction", [check_signature(sig), {
            "encoding": "jsonParsed", "maxSupportedTransactionVersion": MAX_TX_VERSION, "commitment": "finalized"}])
        if not tx:
            raise ChainError(f"transaction {short(sig)} not found: not finalized yet, or not on Solana mainnet")
        return tx


# --- one swap -----------------------------------------------------------------------------

@dataclass
class Swap:
    mint: str
    side: str            # "buy": the trader took the token; "sale": the trader gave it
    at: str              # ISO, from the block time
    price: float         # dollars per token, the swap's own price
    size: float          # tokens that changed hands
    trader_price: float | None  # the trader's own USDC per token, when the trader is known
    tx: str              # the signature's tail
    basis: str = "counterparty"  # whose balances the price was read from: counterparty, pool or trader
    paid: dict | None = None     # what the token changed hands for, by name: {"SOL": 1.25}
    rates: dict | None = None    # dollars per unit used for anything other than USDC or USDT: {"SOL": 142.3}


def _payer(tx: dict) -> str | None:
    keys = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
    if not keys:
        return None
    k = keys[0]
    return k.get("pubkey") if isinstance(k, dict) else k


def deltas(tx: dict) -> dict[tuple[str, str], Decimal]:
    """Net balance change per (owner, mint), in whole tokens. An account present on one side
    only was opened or closed in the transaction and counts as zero on the other."""
    meta = tx.get("meta") or {}
    rows: dict[int, dict] = {}
    for sign, key in ((-1, "preTokenBalances"), (1, "postTokenBalances")):
        for b in meta.get(key) or []:
            r = rows.setdefault(b["accountIndex"], {"owner": b.get("owner") or f"account{b['accountIndex']}",
                                                    "mint": b["mint"], "d": Decimal(0)})
            amt = b["uiTokenAmount"]
            r["d"] += sign * Decimal(amt["amount"]) / (Decimal(10) ** int(amt["decimals"]))
    out: dict[tuple[str, str], Decimal] = {}
    for r in rows.values():
        k = (r["owner"], r["mint"])
        out[k] = out.get(k, Decimal(0)) + r["d"]
    return {k: v for k, v in out.items() if v != 0}


class Prices:
    """Dollars per unit of what a swap was paid in, at the swap's minute. USDC and USDT count as a
    dollar. SOL is read from Coingecko: the deepest SOL/USDC pool's 1-minute bar at that minute,
    the middle of its low and high. `client` is a function that gives a Coingecko client, called
    only when SOL is needed; `known` holds prices already read ("SOL 2026-12-10T06:18:00Z": 142.3)."""

    def __init__(self, client=None, known: dict | None = None):
        self._client, self.known = client, dict(known or {})
        self._pool: str | None = None

    def client(self):
        if callable(self._client):
            self._client = self._client()
        return self._client

    def __call__(self, mint: str, at: str) -> float:
        if mint in DOLLARS:
            return 1.0
        name = QUOTE_NAMES.get(mint, mint)
        minute = at[:16] + ":00Z"
        key = f"{name} {minute}"
        if key not in self.known:
            if self._client is None:
                raise ChainError(f"no {name} price is recorded for {minute}")
            try:
                c = self.client()
                if self._pool is None:
                    self._pool = c.best_pool(mint, USDC_MINT).address
                t = int(datetime.strptime(minute, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())
                bars = [b for b in c.ohlcv(self._pool, "minute", 1, before=t, limit=1) if b.ts == t]
            except CoingeckoError as e:
                raise ChainError(f"Coingecko could not price {name} at {minute}: {e}") from e
            if not bars:
                raise ChainError(f"Coingecko has no {name}/USDC 1-minute bar at {minute}")
            self.known[key] = (bars[0].low + bars[0].high) / 2
        return self.known[key]


def _legs(d: dict, owners, sign: int, quotes=QUOTES) -> dict[str, Decimal]:
    """What `owners` paid (sign -1) or took (sign +1) in `quotes` (USDC, USDT, SOL), by mint."""
    out: dict[str, Decimal] = {}
    for (o, m), v in d.items():
        if o in owners and m in quotes and v * sign > 0:
            out[m] = out.get(m, Decimal(0)) + abs(v)
    return out


def read_swap(tx: dict, side: str, sig: str, *, wallet: str | None = None, usd: Prices | None = None) -> Swap:
    """The swap in `tx` read as the ride's `side` ("buy" or "sale"), priced in dollars. `usd` prices
    SOL; without it only a swap against USDC or USDT can be read."""
    if side not in ("buy", "sale"):
        raise ValueError(f"side must be buy or sale, not {side!r}")
    usd = usd or Prices()
    what = f"the {side} {short(sig)}"
    meta = tx.get("meta") or {}
    if meta.get("err") is not None:
        raise ChainError(f"{what} failed on chain; a failed transaction moved nothing")
    if not tx.get("blockTime"):
        raise ChainError(f"{what} has no block time")
    at = datetime.fromtimestamp(int(tx["blockTime"]), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    d = deltas(tx)
    if not any(m not in DOLLARS for (_, m) in d):
        raise ChainError(f"{what} moved no token other than USDC and USDT")
    # SOL bought or sold for dollars is a ride in SOL; otherwise SOL is something a token is paid in.
    quotes = DOLLARS if all(m in QUOTES for (_, m) in d) else QUOTES
    # The ride's token: the one mint, other than what it can be paid in, whose movers also moved one
    # of those. A route through SOL is one swap (only its last pool moves the token). Two candidates
    # is a route through another token, or two trades in one transaction: refused, never guessed.
    quote_owners = {o for (o, m) in d if m in quotes}
    traded = {m for (o, m) in d if m not in quotes and o in quote_owners}
    if not traded:
        raise ChainError(f"{what} was not paid in USDC, USDT or SOL: the token changed hands for another "
                         f"token, and only those three have a dollar price here")
    if len(traded) > 1:
        raise ChainError(f"{what} trades {len(traded)} tokens against USDC, USDT or SOL in one transaction "
                         f"(a route through another token, or two trades in one)")
    mint = traded.pop()
    trader = wallet or _payer(tx)
    value = lambda legs: sum(float(v) * usd(m, at) for m, v in legs.items())
    # 1. The counterparty: owners whose token moved against the trader's, and what they took or paid.
    cp_sign = -1 if side == "buy" else 1         # on a buy the counterparty gave the token
    owners = {o for (o, m), v in d.items() if m == mint and v * cp_sign > 0}
    size = sum(abs(d[(o, mint)]) for o in owners)
    legs, basis = _legs(d, owners, -cp_sign, quotes), "counterparty"
    # 2. A venue that keeps the token and the money under different owners: the biggest single
    #    payment the right way by anyone but the trader is the pool's. A fee taken in the same
    #    transaction is a smaller payment, so it stays out of the price. Dollar legs are compared
    #    first; a SOL leg is priced only when it is the one taken, so a stray wrapped-SOL move
    #    (rent, a fee) never asks for a SOL price a plain USDC trade does not need.
    if size and not legs:
        others = [((o, m), abs(v)) for (o, m), v in d.items()
                  if m in quotes and v * -cp_sign > 0 and o != trader and o not in owners]
        dollars = [x for x in others if x[0][1] in DOLLARS]
        if dollars or others:
            (o, m), v = max(dollars or others, key=lambda x: x[1])
            legs, basis = {m: v}, "pool"
    # 3. The trader's own side, fees included.
    if not (size and legs):
        owners = {o for (o, m), v in d.items() if m == mint and v * cp_sign < 0}
        size = sum(abs(d[(o, mint)]) for o in owners)
        legs, basis = _legs(d, owners, cp_sign, quotes), "trader"
    if not (size and legs):
        raise ChainError(f"{what} has no USDC, USDT or SOL leg against the token: "
                         f"not a {side}, or the two signatures are swapped")
    price = value(legs) / float(size)
    t_mint = d.get((trader, mint))
    if t_mint is not None and (t_mint > 0) != (side == "buy"):
        raise ChainError(f"{what}: the trader's wallet {'gave' if side == 'buy' else 'took'} the token; "
                         f"this is a {'sale' if side == 'buy' else 'buy'}")
    t_legs = _legs(d, {trader}, cp_sign, quotes) if t_mint else {}
    # The trader's own price is a note, never the grade: it is skipped rather than priced when it
    # would need a SOL rate the swap's own price did not.
    try:
        trader_price = value(t_legs) / float(abs(t_mint)) if t_legs else None
    except ChainError:
        trader_price = None
    paid = {QUOTE_NAMES[m]: float(v) for m, v in legs.items()}
    rates = {QUOTE_NAMES[m]: usd(m, at) for m in legs if m not in DOLLARS} or None
    return Swap(mint, side, at, price, float(size), trader_price, short(sig), basis, paid, rates)


# --- a ride -------------------------------------------------------------------------------

def fill(s: Swap) -> dict:
    f = {"at": s.at, "price": s.price, "size": round(s.size, 9), "tx": s.tx}
    notes = []
    if s.rates:
        notes.append(("Paid in " if s.side == "buy" else "Sold for ") + " and ".join(
            f"{s.paid[n]:,.6g} {n} at {s.rates[n]:,.2f} a {n} (Coingecko, {n}/USDC 1-minute bar)" for n in s.rates)
            + "; the price is in dollars.")
    if s.basis == "trader":
        notes.append("Read from the trader's side of the swap: the counterparty was paid into another account, "
                     "so any fee paid in the same transaction is inside this price.")
    elif s.basis == "pool":
        notes.append("Read from the pool's side: the pool keeps the token and the money under different owners, "
                     "so the biggest payment the other way is taken as the pool's; a smaller one in the same "
                     "transaction (an app's fee) is left out.")
    elif s.trader_price is not None and abs(s.trader_price / s.price - 1) > SPLIT_NOTE:
        notes.append(f"The swap's own price, read from the transaction's counterparty. {s.trader_price:,.2f} "
                     f"is what reached the trader's wallet after other transfers in the same transaction; "
                     f"that is not a market price and is never checked against bars.")
    if notes:
        f["note"] = " ".join(notes)
    return f


def ride_from_swaps(buy: Swap, sale: Swap, *, rulebook: dict, plan: dict | None = None,
                    id: str = "ride", ticker: str | None = None) -> dict:
    if buy.mint != sale.mint:
        raise ChainError(f"the buy {buy.tx} and the sale {sale.tx} trade different tokens")
    if buy.at >= sale.at:
        raise ChainError(f"the buy {buy.tx} at {buy.at} is not before the sale {sale.tx} at {sale.at}")
    if sale.size > buy.size * 1.001:
        raise ChainError(f"the sale {sale.tx} sold {sale.size:g}, more than the buy {buy.tx} took ({buy.size:g})")
    return {"id": id, "ticker": ticker or buy.mint[:4] + "…", "mint": buy.mint, "side": "long",
            "source": "chain", "buy": fill(buy), "sale": fill(sale),
            "plan": plan or {"stop": None, "target": None, "words": None, "written_at": None},
            "rulebook": rulebook}


# --- recordings ---------------------------------------------------------------------------

def redact(tx: dict, keep_mints=(USDC_MINT,)) -> dict:
    """A transaction cut to what read_swap reads, with every owner renamed: the fee payer is
    `payer`, the others `owner1`, `owner2`… in order of first appearance. Mints outside
    `keep_mints` become `token1`, `token2`… The signature and every other key are dropped."""
    names: dict[str, str] = {}
    payer = _payer(tx)
    if payer:
        names[payer] = "payer"
    mints = {m: m for m in keep_mints}

    def name(o: str) -> str:
        return names.setdefault(o, f"owner{sum(v.startswith('owner') for v in names.values()) + 1}")

    def mint(m: str) -> str:
        return mints.setdefault(m, f"token{sum(v.startswith('token') for v in mints.values()) + 1}")

    meta = tx.get("meta") or {}
    rows = lambda key: [{"accountIndex": b["accountIndex"], "mint": mint(b["mint"]),
                         "owner": name(b.get("owner") or f"account{b['accountIndex']}"),
                         "uiTokenAmount": {"amount": b["uiTokenAmount"]["amount"],
                                           "decimals": b["uiTokenAmount"]["decimals"]}}
                        for b in meta.get(key) or []]
    return {"blockTime": tx.get("blockTime"),
            "meta": {"err": meta.get("err"), "preTokenBalances": rows("preTokenBalances"),
                     "postTokenBalances": rows("postTokenBalances")},
            "transaction": {"message": {"accountKeys": [{"pubkey": "payer", "signer": True}] if payer else []}}}


def save_prices(folder: Path, known: dict) -> None:
    if known:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "prices.json").write_text(json.dumps(known, indent=1, sort_keys=True) + "\n")


def load_prices(folder: Path) -> dict:
    p = folder / "prices.json"
    return json.loads(p.read_text()) if p.exists() else {}


def save_tx(folder: Path, side: str, tx: dict, keep_mints) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{side}.json").write_text(json.dumps(redact(tx, keep_mints), indent=1) + "\n")


def load_tx(folder: Path, side: str) -> dict:
    return json.loads((folder / f"{side}.json").read_text())
