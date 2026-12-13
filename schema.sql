-- Bank data (transactions) is never modified after import; my decisions live in labels.
CREATE TABLE IF NOT EXISTS accounts (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  type TEXT NOT NULL CHECK (type IN ('checking', 'credit_card', 'savings', 'broker')),
  currency TEXT NOT NULL DEFAULT 'EUR',
  balance_cents INTEGER,               -- latest cash/card balance in account currency (negative = card debt)
  eur_balance_cents INTEGER,           -- latest balance converted to EUR
  source TEXT NOT NULL DEFAULT 'manual',
  external_id TEXT,
  last_synced_at TEXT,
  consent_expires_at TEXT
);

CREATE TABLE IF NOT EXISTS transactions (
  id INTEGER PRIMARY KEY,
  account_id INTEGER NOT NULL REFERENCES accounts(id),
  dedupe_key TEXT NOT NULL,
  date TEXT NOT NULL,                  -- ISO YYYY-MM-DD
  counterparty TEXT NOT NULL DEFAULT '',
  purpose TEXT NOT NULL DEFAULT '',
  amount_cents INTEGER NOT NULL,       -- negative = money out, in transaction currency
  currency TEXT NOT NULL DEFAULT 'EUR',
  eur_cents INTEGER,                   -- amount converted to EUR (NULL = same as amount_cents for EUR)
  bank_type TEXT,                      -- the bank's own event type, e.g. CARD_TRANSACTION
  UNIQUE (account_id, dedupe_key)
);

-- My own names: a transaction whose counterparty contains one is a transfer between my accounts. Data lives in the encrypted DB, not in code.
CREATE TABLE IF NOT EXISTS own_names (name TEXT PRIMARY KEY);

CREATE TABLE IF NOT EXISTS labels (
  tx_id INTEGER PRIMARY KEY REFERENCES transactions(id),
  kind TEXT CHECK (kind IN ('reimbursable', 'reimbursement', 'internal_transfer', 'card_payment', 'refund', 'investment', 'verification')),
  category TEXT,
  my_share_cents INTEGER,              -- reimbursable only: the part that is my own spending (in EUR cents)
  auto INTEGER NOT NULL DEFAULT 0      -- 1 = set by auto-categorization, not yet checked by me
);

-- Latest investment holdings per broker account (all values in EUR cents).
CREATE TABLE IF NOT EXISTS holdings (
  account_id INTEGER NOT NULL REFERENCES accounts(id),
  isin TEXT NOT NULL,
  name TEXT NOT NULL,
  qty REAL NOT NULL,
  price_cents INTEGER NOT NULL,
  value_cents INTEGER NOT NULL,
  cost_cents INTEGER NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (account_id, isin)
);

-- Daily net worth snapshots per account (all values in EUR cents).
CREATE TABLE IF NOT EXISTS snapshots (
  date TEXT NOT NULL,
  account_id INTEGER NOT NULL REFERENCES accounts(id),
  cash_cents INTEGER NOT NULL DEFAULT 0,
  invested_cents INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (date, account_id)
);

-- Cached ECB EUR exchange rates (1 EUR = rate * currency).
CREATE TABLE IF NOT EXISTS fx_rates (
  date TEXT NOT NULL,
  currency TEXT NOT NULL,
  rate REAL NOT NULL,
  PRIMARY KEY (date, currency)
);

-- The single place that decides what counts as my spending (always in EUR cents). Every statistic is a GROUP BY on this view.
DROP VIEW IF EXISTS counted;
CREATE VIEW counted AS
SELECT t.id, t.account_id, t.date, substr(t.date, 1, 4) AS year, substr(t.date, 1, 7) AS month,
       COALESCE(l.category, 'Uncategorized') AS category,
       CASE
         WHEN l.kind IS NULL THEN MAX(-COALESCE(t.eur_cents, t.amount_cents), 0)
         WHEN l.kind = 'reimbursable' THEN COALESCE(l.my_share_cents, 0)
         WHEN l.kind = 'refund' THEN -COALESCE(t.eur_cents, t.amount_cents)
         ELSE 0                        -- reimbursement, internal_transfer, card_payment, investment, verification
       END AS spend_cents,
       CASE WHEN l.kind IS NULL THEN MAX(COALESCE(t.eur_cents, t.amount_cents), 0) ELSE 0 END AS income_cents
FROM transactions t LEFT JOIN labels l ON l.tx_id = t.id;
