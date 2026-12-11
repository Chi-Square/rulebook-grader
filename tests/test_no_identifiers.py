"""Repo-wide leak check: fails if any file holds an identifier that must never ship.

Blocks UUID-shaped strings, 64-hex strings (hashes), Solana transaction signatures (a whole
signature leads to the wallet that signed it), and Solana addresses other than public mints and program
accounts listed below.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache", "out"}
SKIP_FILES = {".env"}
TEXT_SUFFIXES = {".py", ".json", ".md", ".txt", ".html", ".css", ".svg", ".toml", ".cfg", ".ini", ".yml", ".yaml", ".example", ""}

ALLOWED_ADDRESSES = {
    "MUxEsUKSMACyw5fZf68wxf5FLnZVhtU9CwH8uNNGay1",  # MU xStock mint (public token address)
    "Xsc9qvGR1efVDFGLrVsmkzv3qi45LTBjeUKSPmx9qEh",  # NVDA xStock mint (public token address, ride C)
    "XsDoVfqeBukxuZHWhdvWHBhgEHjGNst4MLodqsJHzoB",  # TSLA xStock mint (public token address, trade D)
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC mint
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT mint
    "So11111111111111111111111111111111111111112",  # wrapped SOL mint
    # Jupiter Perps: the program, its custody accounts and the ETH and BTC mints they hold (public)
    "PERPHjGBqRHArX4DySjwM6UJHiR3sWAatqfdBS2qQJu",
    "7xS2gz2bTp3fwCC7knJvUWTEU9Tycczu6VhJYKgi1wdz",
    "AQCGyheWPLeo6Qp9WpYS9m3Qj479t7R636N9ey1rEjEn",
    "5Pv3gM9JrFFH883SWAhvJC9RPYmo8UNxuFtv5bMMALkm",
    "G18jKKXQwBbrHeiK3C9MRXhkHsLHf7XgCSisykV46EZa",
    "4vkNeXiYEUizLdrpdPS1eC2mccyM4NUPRtERrk6ZETkk",
    "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs",
    "3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh",
}

UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
HEX64 = re.compile(r"\b(?:0x)?[0-9a-fA-F]{64}\b")
BASE58 = re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b")
SIGNATURE = re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{80,90}\b")


def _files():
    for p in ROOT.rglob("*"):
        if not p.is_file() or p.name in SKIP_FILES:
            continue
        if any(part in SKIP_DIRS for part in p.relative_to(ROOT).parts):
            continue
        if p.suffix not in TEXT_SUFFIXES:
            continue
        yield p


def test_no_identifiers_in_repo():
    hits = []
    for p in _files():
        text = p.read_text(encoding="utf-8", errors="ignore")
        rel = p.relative_to(ROOT)
        hits += [f"{rel}: UUID {m}" for m in UUID.findall(text)]
        hits += [f"{rel}: 64-hex {m}" for m in HEX64.findall(text)]
        hits += [f"{rel}: signature {m}" for m in SIGNATURE.findall(text)]
        hits += [f"{rel}: address {m}" for m in BASE58.findall(text)
                 if m not in ALLOWED_ADDRESSES and not m.isalpha()]
    assert not hits, "identifiers found:\n" + "\n".join(hits)
