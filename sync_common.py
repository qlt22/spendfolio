"""Shared ingestion helpers for all bank, card, and broker connectors: FX conversion, idempotent transaction storage,
holdings sync, and daily net-worth snapshots."""
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP

import requests

import categorize

FX_API = "https://api.frankfurter.dev/v1"


def cents(val) -> int:
    """Convert a decimal-like euro/currency amount to integer cents without float rounding error."""
    return int((Decimal(str(val)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def fx_rate(conn, currency: str, tx_date: str | None = None) -> float:
    """Return how many units of `currency` equal 1 EUR. Caches ECB rates in SQLite so syncs work offline."""
    cur = (currency or "EUR").upper()
    if cur == "EUR":
        return 1.0
    key = tx_date or date.today().isoformat()
    row = conn.execute("SELECT rate FROM fx_rates WHERE date = ? AND currency = ?", (key, cur)).fetchone()
    if row:
        return row["rate"]
    endpoint = f"{FX_API}/{tx_date}" if tx_date else f"{FX_API}/latest"
    try:
        r = requests.get(endpoint, params={"base": "EUR", "symbols": cur}, timeout=6)
        r.raise_for_status()
        rate = float(r.json()["rates"][cur])
        conn.execute("INSERT OR REPLACE INTO fx_rates (date, currency, rate) VALUES (?, ?, ?)", (key, cur, rate))
        return rate
    except Exception:
        fallback = conn.execute(
            "SELECT rate FROM fx_rates WHERE currency = ? ORDER BY date DESC LIMIT 1", (cur,)
        ).fetchone()
        if fallback:
            return fallback["rate"]
        raise RuntimeError(f"Could not fetch EUR/{cur} exchange rate and no cached rate exists.")


def to_eur_cents(conn, amount_cents: int, currency: str = "EUR", tx_date: str | None = None) -> int:
    cur = (currency or "EUR").upper()
    if cur == "EUR" or amount_cents == 0:
        return amount_cents
    rate = fx_rate(conn, cur, tx_date)
    return int(round(amount_cents / rate))


def upsert_account(
    conn,
    name: str,
    acct_type: str,
    *,
    currency: str = "EUR",
    balance_cents: int | None = None,
    source: str = "manual",
    external_id: str | None = None,
    consent_expires_at: str | None = None,
) -> int:
    """Create or update an account and record today's cash balance snapshot when balance_cents is provided."""
    cur = (currency or "EUR").upper()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    row = None
    if external_id:
        row = conn.execute("SELECT id, name FROM accounts WHERE external_id = ?", (external_id,)).fetchone()
    if not row:
        cand = conn.execute("SELECT id, name, external_id FROM accounts WHERE name = ?", (name,)).fetchone()
        if cand and (not external_id or not cand["external_id"] or cand["external_id"] == external_id):
            row = cand
        elif cand:
            # Distinct external_id with same display name: disambiguate instead of overwriting the other account
            n = 2
            while conn.execute("SELECT 1 FROM accounts WHERE name = ?", (f"{name} #{n}",)).fetchone():
                n += 1
            name = f"{name} #{n}"
    eur_bal = to_eur_cents(conn, balance_cents, cur) if balance_cents is not None else None
    if row:
        acct_id = row["id"]
        conn.execute(
            "UPDATE accounts SET type = ?, currency = ?, source = ?, external_id = COALESCE(?, external_id), "
            "last_synced_at = ?, consent_expires_at = COALESCE(?, consent_expires_at), "
            "balance_cents = COALESCE(?, balance_cents), eur_balance_cents = COALESCE(?, eur_balance_cents) WHERE id = ?",
            (acct_type, cur, source, external_id, now, consent_expires_at, balance_cents, eur_bal, acct_id),
        )
    else:
        acct_id = conn.execute(
            "INSERT INTO accounts (name, type, currency, balance_cents, eur_balance_cents, source, external_id, last_synced_at, consent_expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (name, acct_type, cur, balance_cents, eur_bal, source, external_id, now, consent_expires_at),
        ).lastrowid
    if eur_bal is not None:
        today = date.today().isoformat()
        prev = conn.execute(
            "SELECT invested_cents FROM snapshots WHERE account_id = ? AND date < ? ORDER BY date DESC LIMIT 1",
            (acct_id, today),
        ).fetchone()
        carry_inv = (
            prev["invested_cents"]
            if prev
            else conn.execute("SELECT COALESCE(SUM(value_cents), 0) FROM holdings WHERE account_id = ?", (acct_id,)).fetchone()[0]
        )
        conn.execute(
            "INSERT INTO snapshots (date, account_id, cash_cents, invested_cents) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (date, account_id) DO UPDATE SET cash_cents = excluded.cash_cents",
            (today, acct_id, eur_bal, carry_inv),
        )
    conn.commit()
    return acct_id


def store_transactions(conn, account_id: int, rows: list[dict]) -> int:
    """Idempotently insert normalized transactions for `account_id`, preserving existing labels, then run autolabel.
    Each row dict: dedupe_key, date, counterparty, purpose, amount_cents, optional currency, eur_cents, bank_type, auto_kind."""
    new = 0
    for r in rows:
        cur = (r.get("currency") or "EUR").upper()
        amt = int(r["amount_cents"])
        eur = r.get("eur_cents")
        if eur is None:
            eur = to_eur_cents(conn, amt, cur, r["date"])
        res = conn.execute(
            "INSERT OR IGNORE INTO transactions (account_id, dedupe_key, date, counterparty, purpose, amount_cents, currency, eur_cents, bank_type) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (account_id, r["dedupe_key"], r["date"], r.get("counterparty") or "", r.get("purpose") or "",
             amt, cur, int(eur), r.get("bank_type")),
        )
        if r.get("bank_type"):
            conn.execute(
                "UPDATE transactions SET bank_type = ? WHERE account_id = ? AND dedupe_key = ? AND bank_type IS NULL",
                (r["bank_type"], account_id, r["dedupe_key"]),
            )
        if res.rowcount:
            new += 1
            if kind := r.get("auto_kind"):
                conn.execute("INSERT OR IGNORE INTO labels (tx_id, kind) VALUES (?, ?)", (res.lastrowid, kind))
    categorize.autolabel(conn)  # commits
    return new


def store_holdings(conn, account_id: int, holdings: list[dict]) -> int:
    """Replace current holdings for a broker account and record today's invested snapshot (all EUR cents).
    Each holding dict: isin, name, qty, price_cents, value_cents, cost_cents."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    today = date.today().isoformat()
    conn.execute("DELETE FROM holdings WHERE account_id = ?", (account_id,))
    total_invested = 0
    for h in holdings:
        val = int(h["value_cents"])
        total_invested += val
        conn.execute(
            "INSERT INTO holdings (account_id, isin, name, qty, price_cents, value_cents, cost_cents, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (account_id, h["isin"], h["name"], float(h["qty"]), int(h["price_cents"]), val, int(h["cost_cents"]), now),
        )
    prev = conn.execute(
        "SELECT cash_cents FROM snapshots WHERE account_id = ? AND date < ? ORDER BY date DESC LIMIT 1",
        (account_id, today),
    ).fetchone()
    if prev:
        carry_cash = prev["cash_cents"]
    else:
        acct_row = conn.execute("SELECT eur_balance_cents FROM accounts WHERE id = ?", (account_id,)).fetchone()
        carry_cash = (acct_row["eur_balance_cents"] or 0) if acct_row else 0
    conn.execute(
        "INSERT INTO snapshots (date, account_id, cash_cents, invested_cents) VALUES (?, ?, ?, ?) "
        "ON CONFLICT (date, account_id) DO UPDATE SET invested_cents = excluded.invested_cents",
        (today, account_id, carry_cash, total_invested),
    )
    conn.commit()
    return len(holdings)
