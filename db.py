"""Encrypted database access and idempotent schema migrations. The key lives in the OS keyring, never in code, git or the database."""
import functools
import os
import re
import secrets
import threading
from pathlib import Path

import keyring
import sqlcipher3

DB_PATH = os.environ.get("SPENDFOLIO_DB", str(Path(__file__).with_name("spendfolio.db")))
_HEX_KEY_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_initialized: set[tuple[str, int, int]] = set()
_init_lock = threading.Lock()


@functools.cache
def get_key() -> str:
    key = keyring.get_password("spendfolio", "db_key")
    if not key:
        key = secrets.token_hex(32)
        keyring.set_password("spendfolio", "db_key", key)
    return key


def _cols(db, table: str) -> set[str]:
    return {r[1] for r in db.execute(f"PRAGMA table_info({table})")}


def _ddl(db, table: str) -> str:
    row = db.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
    return row[0] if row else ""


def _migrate(db):
    """Upgrade older databases in place without losing any accounts, transactions, or labels."""
    db.execute("DROP VIEW IF EXISTS counted")  # recreated right after by schema.sql; avoids ALTER TABLE view validation errors
    # 1. Extend accounts table (types + balance/sync metadata)
    if "'broker'" not in _ddl(db, "accounts"):
        have = _cols(db, "accounts")
        db.execute("PRAGMA foreign_keys = OFF")
        db.execute("DROP TABLE IF EXISTS accounts_new")
        db.execute("""CREATE TABLE accounts_new (
          id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
          type TEXT NOT NULL CHECK (type IN ('checking', 'credit_card', 'savings', 'broker')),
          currency TEXT NOT NULL DEFAULT 'EUR', balance_cents INTEGER, eur_balance_cents INTEGER,
          source TEXT NOT NULL DEFAULT 'manual', external_id TEXT, last_synced_at TEXT, consent_expires_at TEXT
        )""")
        shared = [c for c in ("id", "name", "type", "currency", "balance_cents", "eur_balance_cents",
                              "source", "external_id", "last_synced_at", "consent_expires_at") if c in have]
        cols = ", ".join(shared)
        db.execute(f"INSERT INTO accounts_new ({cols}) SELECT {cols} FROM accounts")
        db.execute("DROP TABLE accounts")
        db.execute("ALTER TABLE accounts_new RENAME TO accounts")
        db.execute("PRAGMA foreign_keys = ON")

    # 2. Extend transactions table with multi-currency columns
    tx_cols = _cols(db, "transactions")
    if "currency" not in tx_cols:
        db.execute("ALTER TABLE transactions ADD COLUMN currency TEXT NOT NULL DEFAULT 'EUR'")
    if "eur_cents" not in tx_cols:
        db.execute("ALTER TABLE transactions ADD COLUMN eur_cents INTEGER")
        db.execute("UPDATE transactions SET eur_cents = amount_cents WHERE eur_cents IS NULL")

    # 3. Extend labels table (auto column + 'verification' kind for 0€ card checks)
    if "auto" not in _cols(db, "labels"):
        db.execute("ALTER TABLE labels ADD COLUMN auto INTEGER NOT NULL DEFAULT 0")
    if "'verification'" not in _ddl(db, "labels"):
        db.execute("PRAGMA foreign_keys = OFF")
        db.execute("DROP TABLE IF EXISTS labels_new")
        db.execute("""CREATE TABLE labels_new (
          tx_id INTEGER PRIMARY KEY REFERENCES transactions(id),
          kind TEXT CHECK (kind IN ('reimbursable', 'reimbursement', 'internal_transfer', 'card_payment', 'refund', 'investment', 'verification')),
          category TEXT, my_share_cents INTEGER, auto INTEGER NOT NULL DEFAULT 0
        )""")
        db.execute("INSERT INTO labels_new (tx_id, kind, category, my_share_cents, auto) SELECT tx_id, kind, category, my_share_cents, auto FROM labels")
        db.execute("DROP TABLE labels")
        db.execute("ALTER TABLE labels_new RENAME TO labels")
        db.execute("PRAGMA foreign_keys = ON")

    # 4. Deduplicate case-only category variants (e.g. 'leisure' -> 'Leisure')
    rows = db.execute("SELECT category, COUNT(*) n FROM labels WHERE category IS NOT NULL GROUP BY category").fetchall()
    if rows:
        import categorize
        canonical = {c.casefold(): c for c in categorize.ALL_CATEGORIES}
        by_fold: dict[str, list[tuple[str, int]]] = {}
        for r in rows:
            by_fold.setdefault(r["category"].casefold(), []).append((r["category"], r["n"]))
        for fold_key, variants in by_fold.items():
            target = canonical.get(fold_key) or max(variants, key=lambda v: v[1])[0]
            for name, _ in variants:
                if name != target:
                    db.execute("UPDATE labels SET category = ? WHERE category = ?", (target, name))
    db.commit()


def _db_id(path: str) -> tuple[str, int, int] | None:
    if path == ":memory:" or path.startswith("file:"):
        return None
    norm = os.path.abspath(path)
    try:
        st = os.stat(norm)
        return (norm, st.st_dev, st.st_ino)
    except OSError:
        return None


def connect(path: str = DB_PATH, key: str | None = None):
    raw_key = key if key is not None else get_key()
    if not isinstance(raw_key, str) or not _HEX_KEY_RE.match(raw_key):
        raise ValueError("Database key must be a 64-character hex string.")
    db = sqlcipher3.connect(path)
    try:
        db.execute(f"PRAGMA key = \"x'{raw_key}'\"")  # raw 256-bit hex key, no passphrase derivation
        db.execute("PRAGMA busy_timeout = 5000")
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA foreign_keys = ON")
        db.row_factory = sqlcipher3.Row
        db.create_function("fold", 1, lambda s: (s or "").casefold())  # Unicode-safe case folding (German umlauts)
        ident = _db_id(path)
        if ident is None or ident not in _initialized:
            with _init_lock:
                ident = _db_id(path)
                if ident is None or ident not in _initialized:
                    # Run table migrations before recreating views that reference new columns
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'transactions'").fetchone():
                        _migrate(db)
                    db.executescript(Path(__file__).with_name("schema.sql").read_text())
                    db.execute("PRAGMA foreign_keys = ON")
                    ident = _db_id(path)
                    if ident is not None:
                        _initialized.add(ident)
    except Exception:
        db.close()
        raise
    return db


if __name__ == "__main__":  # `python db.py` prints the key once so you can back it up in a password manager
    print(get_key())
