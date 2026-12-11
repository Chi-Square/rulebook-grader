# Submission spec

What has to exist, and how it has to behave, for the Coingecko × Superteam submission.
Written 8 Dec 2026 against commit `c487e38`. Deadline: **15 Dec 2026**. Seven days from writing.

## Where the entry stands

| Criterion | Today | Gap |
|---|---|---|
| Live link | none; CLI + HTML file | hard requirement, missing |
| Public GitHub repo | `Chi-Square/rulebook-grader`, **private** | flip to public; decide license |
| Demo video ≤ 3 min | none | record |
| Short answers (Coingecko, Solana) | README sections exist | tighten after Solana work lands |
| Usefulness | ride is hand-written JSON | nobody writes JSON next week |
| Coingecko data at work | pools, 5m/1m/1h OHLCV, 3-pool merge, fill check | strongest axis; keep as is |
| Execution | stdlib only, offline run from fixtures, key optional | fine |
| Solana integration | "token is SPL, trade was on Solana" | thinnest axis |
| Design and demo | HTML report, no scripts | fine; needs the web page |

Git history checked 8 Dec: no key value was ever committed. `.env` is ignored.

## Schedule

| Day | Work |
|---|---|
| Mon 8 | spec; **stamp rulebook C tonight**, buy ride C tomorrow so the 24 h hold and sale land by Thu |
| Tue 9 | WS1: `solana.py`, parsing, refusals, tests on recorded RPC fixtures |
| Wed 10 | WS1: `from-tx` CLI, fill-check wording, reproduce ride-A live; buy ride C if not yet |
| Thu 11 | WS2: `web.py`, routes, sample grades, error pages; sell ride C |
| Fri 12 | WS2: Dockerfile, deploy, secrets, README "Live"; record ride C fixtures, `samples/ride-C.json` |
| Sat 13 | README short answers final; license; secrets re-scan; flip repo public; pre-warm cache |
| Sun 14 | record video, cut to ≤ 3 min; submit |
| Mon 15 | buffer; deadline |

Ride C is on the critical path only through the 24 h hold: if the buy slips past Fri 12, ship
with rides A and B and the honest note.

## Workstreams

Order is priority order. 1 and 2 are required. 3–5 raise the score.

---

### 1. Ride from transaction signatures (Solana + Usefulness)

**Status 8 Dec: built.** `grader/solana.py`, `rulebook-grader from-tx`, 25 offline tests, and a
live keyless run on two real MU swaps (both fills within 0.2% of Coingecko's bars). Where the
build differs from the plan below, the build is right; the differences, all found on live data:

- **Price is read from the counterparty, not summed over all accounts.** Summing every account's
  change nets to zero (the pool's change cancels the trader's). The fee payer is often not the
  trader (a relayer), so the trader cannot be found from the signer either. Counterparty = owners
  whose token balance moved against the trader's; their USDC is the swap's own price. A split paid
  in USDC in the same transaction drops out on its own, so `--sale-price` is not needed.
- **Fallback to the trader's side** when the counterparty was paid into another owner (seen live).
  The fill's note says the price then includes any USDC fee in the transaction.
- **No whole signature is stored.** A signature leads to its wallet. A ride keeps the last eight
  characters; the leak check now fails on any 80–90 character base58 run.
- **Version 1 transactions are live on mainnet.** Asking with `maxSupportedTransactionVersion: 0`
  refuses them; the client asks for 1.
- **Private verdicts stay with their ride.** `--rulebook` with another ride's file turns that file's
  private lines into "not read", with the reason, unless the chain fills match its times.
- **`--wallet`** (optional, never written) checks each swap's direction. Without it, the fee payer
  is checked when it moved the token; otherwise direction is taken from argument order.

**Goal.** A ride is built from the chain, not typed. Two Solana transaction signatures
(the buy swap and the sale swap) replace `buy.at`, `buy.price`, `sale.at`, `sale.price`
and `mint`.

**Module.** `grader/solana.py`, standard library only (`urllib`, `json`).

```
ride_from_tx(buy_sig: str, sale_sig: str, *, rpc: Rpc, rulebook: dict, plan: dict,
             id: str | None = None) -> dict
```

Returns a ride dict in the exact shape of `samples/ride-A.json`. `grade()` is not changed.

**RPC.** `Rpc` class, same conventions as `coingecko.Client`: URL from
`SOLANA_RPC_URL`, default `https://api.mainnet-beta.solana.com`; `opener`, `sleep`, `clock`
injectable for tests; retries on 429 with backoff; never logs the URL (it may carry a key).
One method used: `getTransaction(sig, {"encoding": "jsonParsed",
"maxSupportedTransactionVersion": 0})`.

**Parsing one swap.** From `meta.preTokenBalances` / `meta.postTokenBalances`:

1. Group by `mint`. Sum `uiTokenAmount.uiAmountString` deltas per mint across every account.
2. Exactly one mint other than USDC (`EPjF…Dt1v`) must have a non-zero net delta: that is the
   ride's mint. Zero or two or more: refuse with "not a single-token swap against USDC".
3. USDC net delta must have the opposite sign. Else refuse: "no USDC leg".
4. `price = |ΔUSDC| / |Δmint|`. `at = blockTime` as ISO `…Z`.
5. Buy: Δmint > 0. Sale: Δmint < 0. Buy sig that parses as a sale (or vice versa): refuse.
6. Both signatures must resolve to the same mint, and buy `at` < sale `at`.
7. `size = |Δmint|` on the buy; recorded on the ride as `buy.size` and `sale.size`
   (new optional fields; grader ignores them today, exit lines may read them later).

Fee and profit-split transfers in the same transaction do not touch these two mints, so the
swap's own price falls out. If a split is paid in USDC inside the sale transaction, the
sale's USDC delta is understated: document this, and let the user pass `--sale-price` to
override, with the override named in the output as "price given, not read from chain".

**Ticker.** From `Client.token(mint)` (`attributes.symbol`), already in the client. On failure,
the first 4 chars of the mint plus `…`.

**Privacy.** The ride dict carries the two signatures under `buy.tx` and `sale.tx` and
nothing else from the chain: no wallet, no token-account, no signer. The leak check
(`tests/test_no_identifiers.py`) must keep passing; signatures are 87–88 chars, outside its
32–44 base58 window, but the test gets an explicit `SIGNATURE` pattern and a `tests/fixtures`
allowlist for the two sample signatures so a stray wallet address can never ride in on a
fixture. Recorded transaction fixtures are stored with `accountKeys`, `owner` and
`signatures[1:]` replaced by `"redacted"` before commit.

**CLI.**

```
rulebook-grader from-tx <buy_sig> <sale_sig> --rulebook RB.json [--stop 644 --target 756]
                [--plan-written-at ISO] [--id ride-C] [--write samples/ride-C.json]
                [--bars DIR | --record DIR] [--tx-record DIR] [--out DIR]
```

Builds the ride, prints it as JSON to stderr when `--write` is given, then grades it exactly
as `rulebook-grader RIDE.json` does. `--tx-record` saves the two raw RPC responses (redacted)
beside `bars.json`; `--bars DIR` with a `tx/` folder present grades fully offline.
The existing positional form keeps working unchanged.

**Fill check becomes a real claim.** Today `fill_check` compares a typed price to the pools'
bars. With chain fills it compares the on-chain swap price to Coingecko's bars for the same
5-minute window. The report's fill line reads: *"Buy at 693.21 read from transaction …Gay1
on chain, inside the pools' 5-minute bar 689.90–696.40 (Coingecko)."* This is the one sentence
the Solana judge needs to hear.

**Tests** (offline, recorded RPC responses, redacted):
- buy and sale parse to the expected price and time
- mint mismatch between the two signatures refuses
- a transfer with no USDC leg refuses
- a transaction touching two non-USDC mints refuses
- `ride_from_tx` output round-trips through `grade()` with ride-A's fixtures and gives the
  same verdicts as `samples/ride-A.json`
- leak check passes with the new fixtures in place

**Done when** `rulebook-grader from-tx <ride-A buy sig> <ride-A sale sig> --rulebook …`
reproduces ride-A's grade live, and offline from `--bars`.

---

### 2. Live link (web page)

**Goal.** A URL a judge opens, clicks once, and sees a grade within 2 seconds; then pastes
two signatures and a rulebook and sees a live grade.

**Module.** `grader/web.py`, `http.server.ThreadingHTTPServer`, standard library only.
No framework, no JS build. One HTML page, one POST.

**Routes.**

| Route | Does |
|---|---|
| `GET /` | the form, with ride-A and ride-B as one-click samples |
| `GET /sample/ride-A` | grades from `tests/fixtures/ride-A`, no network, returns the HTML report |
| `POST /grade` | form fields: `buy_sig`, `sale_sig`, `rulebook` (JSON textarea, prefilled with ride-A's rulebook), `stop`, `target`; runs `ride_from_tx` + `fetch_market` + `grade`; returns the HTML report |
| `GET /health` | `200 ok`, mode (`pro` / `keyless`) |

The report returned is `render_html(r)` as today, plus a "Data by Coingecko API" footer and
a link back to `/`. Errors (`CoingeckoError`, refusal from `solana.py`, bad rulebook JSON)
render as a plain page with the message and nothing else; the key and the RPC URL never
appear in any error.

**Limits.** One grade at a time per client IP (a lock per IP, second request gets `429
"one grade at a time"`). Hard timeout 120 s per grade. Request body cap 256 KiB. Bars for a
`(mint, buy_at, sale_at)` triple are cached on disk under `cache/` so a repeat of the same
ride is instant; cache key is a hash of the triple, not the signatures.

**Deploy.** Fly.io (or Render; whichever the author has an account for).

- `Dockerfile`: `python:3.12-slim`, `pip install .`, `CMD ["python", "-m", "grader.web"]`,
  port from `PORT`.
- Secrets: `COINGECKO_PRO_KEY` (so a live grade takes seconds, not a minute keyless),
  optional `SOLANA_RPC_URL`.
- `fly.toml` committed; no secrets in it.
- README gets a "Live" line with the URL and a "Run the web page locally" block:
  `python -m grader.web` then open `http://localhost:8000`.

**Done when** a stranger with the URL and no key can: load the page, click ride-A, see the
report; paste ride-A's two signatures and the prefilled rulebook, click Grade, see the same
report produced live, with the footer saying which Coingecko door answered.

---

### 3. Ride C: rulebook stamped before the trade

Both samples carry the "rulebook stamped after the trade" note. Every demo screen today
says it. One ride where the rulebook predates the trade removes that from the story.

**Author's action (not code):** stamp the current rulebook, then make one small ride on a
Coingecko-listed Solana token with USDC pools, hold at least 24 h (line 6), sell. Any token
works; MU again is fine.

**Repo action:** `rulebook-grader from-tx … --record tests/fixtures/ride-C --tx-record
tests/fixtures/ride-C --write samples/ride-C.json`; add the leak-check allowlist entry for
its mint if not MU; a test that ride-C's `integrity()` returns no notes.

Ride C becomes the first sample on the web page and the ride shown in the video.

---

### 4. Public repo and license

- Flip `Chi-Square/rulebook-grader` to public on the day of submission, not before the
  secrets scan below is re-run.
- Before flipping: `git log --all -p | grep -c COINGECKO_PRO_KEY=` must show only the
  `.env.example` line (checked clean 8 Dec; re-check after workstreams 1–3).
- License: pick one before going public. "All rights reserved" is legal but a public repo
  with no OSS license reads as unfinished to judges. Options, author's call:
  - MIT: simplest, lets anyone use it.
  - Apache-2.0: same, with a patent grant.
  - Keep all rights reserved: state it in README as today. Judges can still run it.
- README "Built from 1 Dec" section stays: it is the honest boundary between hackathon work
  and the private tool, and a judge who asks will find the answer already written.

---

### 5. Demo video (≤ 3 min)

Screen recording plus voice. No slides. Baglab appears for at most 10 seconds, as context,
never as the entry.

| Time | Screen | Say |
|---|---|---|
| 0:00–0:20 | README title, rulebook lines in `samples/ride-C.json` | "A trader writes rules before trading. After the trade nobody checks them. This grades every line against what the market did, on Coingecko's on-chain bars." |
| 0:20–0:30 | Baglab phone shot, one frame | "The ride comes from a Solana trade. This is where the grade ends up. Everything in between is this repo." |
| 0:30–1:10 | Live URL. Paste buy sig and sale sig. Rulebook prefilled. Click Grade. | "Two transaction signatures. The ride is read from the chain: mint, size, price, time. Coingecko finds the token's three busiest USDC pools on Solana and pulls 5-minute, 1-minute and hourly bars." |
| 1:10–1:50 | Report. Scroll the fill line, then one ✓ with evidence, one ✗ with evidence, one ? | "First the fills are checked against the bars: a fill more than 2 % off the market gets no grade. Then each line. RSI 14 on 4h was 34 at the buy; the rule asks under 30: not followed. Stop never hit: followed. A weekly-trend line the bars cannot settle: not read, said plainly, never guessed." |
| 1:50–2:20 | Terminal: `rulebook-grader samples/ride-C.json --bars tests/fixtures/ride-C` | "Same grade offline from recorded bars, no key, no network, standard library only. Judges can run this from the README in two minutes." |
| 2:20–2:45 | `verdicts.json` open; footer "Data by Coingecko API" | "Per line, never one score. Machine-readable, so an execution agent can be held to the same rules next." |
| 2:45–3:00 | README "Live" line, repo URL | "Repo, live link, README. Thanks." |

Record after workstreams 1–3 land. Record the live grade for real; if the keyless path is
in use, pre-warm the cache so the wait is not on camera.

---

## Short answers (draft, update after 1 and 2)

**How we used Coingecko.** On-chain API, Solana network: `/networks/solana/tokens/{mint}/pools`
to find the token's three busiest USDC pools, `/networks/solana/pools/{pool}/ohlcv/{tf}` for
5-minute, 1-minute and hourly bars, `/networks/solana/tokens/{mint}` for the symbol. The
three pools are merged, thin prints are dropped and named. Every verdict's evidence is a
number from these bars; the fills read from the chain are checked against them before any
line is graded. Pro key when present, keyless GeckoTerminal fallback when not; same paths.

**How we used Solana.** The ride is read from two Solana transaction signatures over JSON-RPC:
mint, size, price and time come from the swap's token balance changes, not from the user.
The token is an SPL token whose market is Solana DEX pools against USDC; those pools' bars,
via Coingecko, are what the trade is graded on. On-chain fills checked against on-chain
pool prices.

## Out of scope for the submission

- Multi-leg rides (several buys or sales). One buy sig, one sale sig.
- Wallet connect, Actions, Blinks. Read-only chain access is the honest extent of it.
- Rulebook authoring UI. The rulebook is JSON; the sample is prefilled.
- Any change to grading rules or verdict logic.
