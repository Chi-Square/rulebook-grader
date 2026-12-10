# Rulebook Grader

*Did you follow your own rules? Graded line by line on Coingecko on-chain data.*

**Live:** https://rulebook-grader.fly.dev (three sample trades one click away, or grade your own from two Solana signatures)

```
Trade (Solana) → playback → [ Coingecko bars → grader ] → Baglab certificate → phone
                                  └────── this repo ──────┘
```

Only the bracketed part is this entry, and it runs on its own: give it a trade (or two Solana
transaction signatures) and a rulebook. The trade, the playback and the certificate on either side
are the author's separate tools, shown for context; none of them is needed to run or judge it.

A trader writes a rulebook: when to enter, where the stop sits, when to take profit. Then they
trade. This tool takes one finished trade (a buy and a sale of a token on Solana, paid in USDC, USDT
or SOL) and the
rulebook it was meant to follow, pulls the token's real on-chain price bars from Coingecko, and
grades every line of the rulebook against what the market actually did.

Each line gets one of four states, and a line settled outside these bars is marked as read privately:

| Mark | State | Meaning |
|---|---|---|
| ✓ | followed | The bars show the line was kept. |
| ✗ | not followed | The bars show the line was broken. |
| ? | not read | Bars cannot settle this line (a weekly trend read, a feeling, sizing). Said so plainly, never guessed. |
| – | does not apply | The line asks for something this kind of trade cannot do: a trade here is one buy and one sale, sold whole, so lines about selling in layers, trims or trailing a remainder do not apply; only long (buy first) trades are graded. |
| ✓ ✗ | read privately | The author's private tool settled it from data these bars do not hold (trade history, weekly structure); carried as given, not checked here. Counted apart, never as followed or not followed. |

The grade is per line, never one score for the whole trade: a trade with one line not followed is
not called a bad trade here, and the grader prints no overall verdict.

Every ✓ and ✗ comes with its evidence, for example *"RSI 14 on 4h was 34.0 and on 1h was 47.6 at
the buy; the line asks under 30."*

## Setup

Python 3.11 or newer, standard library only.

```
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
```

**Run it offline first** (no key, no network), from the bars recorded in this repo:

```
rulebook-grader samples/ride-C.json --bars tests/fixtures/ride-C
rulebook-grader samples/ride-A.json --bars tests/fixtures/ride-A
rulebook-grader samples/ride-B.json --bars tests/fixtures/ride-B
```

**Run it live** against Coingecko:

```
cp .env.example .env          # optional: put your key after COINGECKO_PRO_KEY=
set -a; source .env; set +a
rulebook-grader samples/ride-A.json
```

The key is optional. With `COINGECKO_PRO_KEY` set, the grader uses Coingecko's on-chain API at
`pro-api.coingecko.com`. Without it, the same calls go to Coingecko's free GeckoTerminal API: no
sign-up, one request every 2.1 seconds, and about six months of bar history, so a live run is
slower and the footer reads *Data by Coingecko API (GeckoTerminal, keyless)*. The verdicts are the
same either way. The key is read from the environment only. It is never printed, logged, put in an
error message or written to any file.

Each run prints the grade and writes two files to `out/` (change with `--out`):

- `ride-A-verdicts.json`: every line's state and evidence, for other programs.
- `ride-A-report.html`: the same grade as one self-contained page (no scripts, no outside links).

**Grade a trade straight from the chain.** Give the buy swap's and the sale swap's Solana
transaction signatures instead of a trade file. The mint, each fill's time, price and size are read
from the transactions; the rulebook (and plan) come from a rulebook JSON or a trade file:

```
rulebook-grader from-tx <buy signature> <sale signature> --rulebook samples/ride-A.json \
    --stop 644 --target 756 --id my-trade --write out/my-trade.json
```

The transactions come from `SOLANA_RPC_URL`, or Solana's public endpoint when it is unset (slow
and rate limited; any provider URL works and is never printed). `--wallet <address>` checks that
each swap went the way its argument says; the wallet is never written anywhere. A trade read from
the chain keeps the last eight characters of each signature and nothing else from the chain that
names a person: no wallet, no token account, no whole signature.

**The web page.** The same from-tx grade in a browser: paste the two signatures and a rulebook,
or open one of the three sample trades (graded from the recorded bars, no network).

```
python -m grader.web          # then open http://localhost:8000
```

It reads `COINGECKO_PRO_KEY` and `SOLANA_RPC_URL` from the environment like the command does and
never shows either. Signatures and rulebooks are not kept; fetched bars are cached under `cache/`
by a hash of the token and the two times. One grade at a time per visitor, two minutes at most.
`Dockerfile` and `fly.toml` deploy it as is (no secret in either; the key is set with
`fly secrets set`).

`--record <folder>` saves the bars a live run fetched, so the run can be repeated offline with
`--bars <folder>`. The tests run offline: `pip install -e '.[test]' && pytest`.

## How Coingecko API is used

All prices come from Coingecko's on-chain endpoints for the Solana network. The grader makes two
kinds of calls:

1. **`/networks/solana/tokens/{mint}/pools`** finds the token's pools. The grader keeps the three
   busiest pools quoted in USDC (any quote, SOL included, when it has none), leaving out any pool
   created after the sale. Bars are asked for in dollars, so the pool's quote does not change them.
2. **`/networks/solana/pools/{pool}/ohlcv/{timeframe}`** fetches price bars from each of those pools:
   - **5-minute bars** cover the 24 hours before the buy and the whole hold. They give RSI 14 on
     5m, the lowest price while the trade was open (the stop line), each UTC day's close when a
     stop line names a daily close, and are the bars each fill is checked against.
   - **1-minute bars** cover only the minutes of the buy and the sale, so the stop check starts at
     the buy's own minute and ends at the sale's, not at the edges of a 5-minute bar.
   - **1-hour bars** cover the 250 hours before the buy, enough to warm up RSI 14 on 1h and on 4h
     (4h bars are built from the 1h bars).

The three pools are merged into one series. A print far from the other pools on a few dollars of
volume is left out and named in the output, so one thin trade cannot mark a line not followed.

**Fills are checked against Coingecko.** Before grading, each buy and sale is matched to the pool's
bars. A fill more than 2% from the market stops the grade: wrong data never gets a verdict. The
2% is measured outside the low–high range of the fill's 5-minute bar. A refused trade says which
fill did not match and by how much, and no line is graded.

The client (`grader/coingecko.py`) also offers `token()` (`/networks/solana/tokens/{mint}`) and
`rwas_list()` (`/rwas/list`, which needs a key) for callers that want them; the grader itself does
not call either. Without a key every call above goes to the GeckoTerminal API, which has the same
paths. Where it shows data, the tool credits it: the terminal footer, `verdicts.json`, the HTML
report and every picture below say **Data by Coingecko API**.

## How Solana is used

A trade can be read from the chain: `rulebook-grader from-tx` takes two transaction signatures and
asks Solana JSON-RPC (`getTransaction`, parsed) for each. The swap's price is read from its
counterparty's token balance changes: on a buy, the owners that gave the token and what they took
in. A trade paid in USDC or USDT counts at a dollar; one paid in SOL (a route through SOL is one
swap) is turned into dollars at the SOL/USDC pool's 1-minute bar for that minute on Coingecko, and
the report says so. What you paid in does not matter; the question is whether you followed your
rules. A fee or a profit split paid inside the same transaction moves no token, so it never touches
the price, and the trader's wallet is never needed (a relayer or executor may sign).
Those on-chain prices are then checked against Coingecko's bars for the same five minutes before
any line is graded. A failed transaction, a token paid for with a token other than USDC, USDT or
SOL, a route through another token, two different tokens,
a sale larger than its buy, or a buy after its sale is refused, never guessed.

Trades A and B are in MU, the token Coingecko lists as *Micron Technology - Backpack Securities*:
an SPL token on Solana (mint `MUxEsUKSMACyw5fZf68wxf5FLnZVhtU9CwH8uNNGay1`). Trade C is in NVDAx,
*NVIDIA xStock* (mint `Xsc9qvGR1efVDFGLrVsmkzv3qi45LTBjeUKSPmx9qEh`). Each trade was made on
Solana, and its market is the token's Solana DEX pools against USDC (MU on Meteora, Raydium and
ZeroFi; NVDAx on Raydium, Meteora and Orca). Those pools' bars are the price the trade is graded on.

## Pictures

The terminal output for trade A, graded from the recorded bars:

![Terminal output grading trade A](docs/pictures/ride-A-terminal.png)

*Data by Coingecko API. Rendered from this repo's own output.*

The same grade as the HTML report (`out/ride-A-report.html`):

![HTML report for trade A](docs/pictures/ride-A-report.png)

*Data by Coingecko API. Rendered from this repo's own output.*

Trade B, the second sample, on a different rulebook (`samples/ride-B.json`):

![Terminal output grading trade B](docs/pictures/ride-B-terminal.png)

*Data by Coingecko API. Rendered from this repo's own output.*

![HTML report for trade B](docs/pictures/ride-B-report.png)

*Data by Coingecko API. Rendered from this repo's own output.*

Trades A and B are graded with a note: each rulebook was stamped after its trade and each plan was
written after its sale, so the grade shows how the trade measures against those rules, not whether
it was made under them. The grader always says so when a rulebook or plan postdates the trade.

Trade C carries no such note. Its rulebook (the same rulebook as trade A) was stamped Nov 24, twelve
days before the buy on Dec 6, and the trade was sold Dec 9 at a 5.2% loss. The trade had no plan,
so the lines that need a plan target are not read. The stop line names its own number, a daily
close more than 5% below entry (133.16), and the grader reads it with no plan stop: the Dec 8 close
at 130.35 was under it, and the trade was held a day past that.

On trades A and C the exit lines about selling in layers, trimming and trailing a remainder are
marked does not apply: these trades were placed with Trade, the author's trading tool, which sells a
position whole, so it cannot be exited in parts. The rulebook asks for
something the venue does not offer, and the grade says so instead of blaming the trade.

Trade B's rulebook is mostly outside what bars can settle (a sentiment index, moving averages, a
candle count, the thesis text), and the grader says so on twelve of its sixteen lines rather than
guess. Its stop line names a daily close, so that line is read on each UTC day's close while held,
not on the lowest print: the low (580.48 on Nov 21) sat under the 585 stop, the closes never did.
Its "RSI below 30" names no frame; the sample reads it on the 5-minute bar, as the trader's own
playback did, and the trade file says so beside the line.

## Built from 1 Dec

**Built from 1 Dec 2026 (this repo):**

- The grader: each rulebook line read against the bars and marked followed, not followed, not read
  or does not apply, with its evidence.
- The fill check: a buy or sale more than 2% from the market refuses the grade.
- The late-rules Note: a rulebook stamped, or a plan written, after the trade is reported.
- The Coingecko client: pro API with the keyless GeckoTerminal fallback, paging, rate-limit
  handling, the three-pool merge with thin prints left out, and the `/rwas/list` call.
- The stop check on 1-minute bars at the buy and sale minutes, and 4h RSI from whole 4h bars only.
- The HTML report, the sample trade and its recorded bars, and the offline tests.
- Trade B (8 Dec): RSI on 5m, the daily-close stop, and a second sample with its recorded bars.
- Trade C (9 Dec): a trade on NVDAx under a rulebook stamped before the buy, with its recorded bars.
- Trades from the chain (8 Dec): `from-tx`, the Solana RPC client, prices read from each swap's
  counterparty, transaction recordings with every owner renamed, and the signature leak check.
- The Coingecko client is this repo's own module. The author's private playback tool keeps its own
  copy of it; nothing here imports from that tool, and that tool no longer installs this repo.

**Before 1 Dec (private, not in this repo):**

- The author's playback tool, which walks a trade bar by bar (built Nov 23–24).
- The keyless GeckoTerminal pulls the client grew from.
- The RSI math.
- The ledger that records the trades and rulebooks.

## Next

The rules a trader has checked become the guide an execution agent trades by, and the agent's trades
are graded the same way.

## Not in scope

Execution quality, where a fill sat inside its minute, is left out on purpose: on the author's own
trades the order is placed by Trade, the author's trading tool, not by the trader. The grader grades the trader's rules.

## License

MIT. See [LICENSE](LICENSE).
