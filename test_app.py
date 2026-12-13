import pytest

import db

KEY = "ab" * 32  # synthetic test key


@pytest.fixture
def conn(tmp_path):
    return db.connect(str(tmp_path / "t.db"), KEY)


def test_spending_rules(conn):
    conn.execute("INSERT INTO accounts (id, name, type) VALUES (1, 'Giro', 'checking'), (2, 'Card', 'credit_card')")
    # (account, amount in euros, label kind, my share in euros)
    rows = [
        (1, 3000, None, None),             # salary -> income
        (1, -50, None, None),              # groceries
        (1, -100, "reimbursable", 40),     # shop, partly for a flatmate
        (1, -30, "reimbursable", 0),       # pharmacy, entirely for a flatmate
        (1, 90, "reimbursement", None),    # flatmate repays both
        (1, -500, "internal_transfer", None),
        (2, 500, "internal_transfer", None),
        (2, -80, None, None),              # card purchase
        (1, -80, "card_payment", None),    # card bill, both sides
        (2, 80, "card_payment", None),
        (2, 20, "refund", None),           # card refund
    ]
    for i, (acct, eur, kind, share) in enumerate(rows):
        conn.execute("INSERT INTO transactions (id, account_id, dedupe_key, date, amount_cents) VALUES (?, ?, ?, '2026-01-15', ?)",
                     (i, acct, str(i), eur * 100))
        if kind:
            conn.execute("INSERT INTO labels (tx_id, kind, my_share_cents) VALUES (?, ?, ?)",
                         (i, kind, None if share is None else share * 100))
    spend, income = conn.execute("SELECT SUM(spend_cents), SUM(income_cents) FROM counted").fetchone()
    assert (spend, income) == (150_00, 3000_00)


def test_database_is_encrypted(tmp_path):
    path = tmp_path / "t.db"
    db.connect(str(path), KEY).close()
    assert not path.read_bytes().startswith(b"SQLite format 3")
    with pytest.raises(Exception):
        db.connect(str(path), "cd" * 32)


def test_tr_store_is_idempotent_and_keeps_labels(conn):
    import tr_sync
    ev = lambda i, v, t="CARD_TRANSACTION": {"id": i, "timestamp": "2026-11-03T10:00:00.000+0000", "title": "Shop", "body": "", "eventType": t, "amount": {"value": v}}
    events = [ev("a", -12.34), ev("b", -50, "SAVINGS_PLAN_EXECUTED"), ev("c", 100.5), {"id": "d", "timestamp": "2026-11-03T10:00:00.000+0000"}]
    assert tr_sync.store(conn, events) == (3, 1)
    conn.execute("INSERT INTO labels (tx_id, kind) SELECT id, 'internal_transfer' FROM transactions WHERE dedupe_key = 'c'")
    assert tr_sync.store(conn, events) == (0, 1)  # re-sync adds nothing
    assert conn.execute("SELECT kind FROM labels JOIN transactions t ON t.id = tx_id WHERE dedupe_key = 'c'").fetchone()[0] == "internal_transfer"
    assert tuple(conn.execute("SELECT SUM(spend_cents), SUM(income_cents) FROM counted").fetchone()) == (12_34, 0)  # investment + labeled transfer excluded


@pytest.fixture
def client(tmp_path, monkeypatch):
    import keyring
    import app as webapp
    import scalable_sync

    secrets_store: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(keyring, "get_password", lambda s, k: secrets_store.get((s, k)))
    monkeypatch.setattr(keyring, "set_password", lambda s, k, v: secrets_store.__setitem__((s, k), v))
    monkeypatch.setattr(keyring, "delete_password", lambda s, k: secrets_store.pop((s, k), None))
    monkeypatch.setattr(scalable_sync, "is_installed", lambda: False)
    monkeypatch.setattr(scalable_sync, "is_logged_in", lambda: False)
    webapp._oauth_states.clear()
    webapp._sync_state.update({
        "running": False, "card": None, "last_at": 0.0, "summary": "",
        "error": "", "needs_login": [], "sc_url": "", "sc_code": "",
    })

    orig = db.connect
    monkeypatch.setattr(db, "connect", lambda: orig(str(tmp_path / "web.db"), KEY))
    webapp.app.config["TESTING"] = True
    c = orig(str(tmp_path / "web.db"), KEY)
    c.execute("INSERT INTO accounts (id, name, type) VALUES (1, 'Giro', 'checking')")
    c.execute("INSERT INTO transactions (id, account_id, dedupe_key, date, counterparty, amount_cents) VALUES (1,1,'a','2026-01-05','Shop',-5000), (2,1,'b','2026-01-06','Shop',-2000)")
    c.commit()
    return webapp.app.test_client(), c


def test_web_pages_and_labeling(client):
    web, c = client
    origin = {"Origin": "http://localhost"}
    assert web.get("/").status_code == web.get("/transactions").status_code == 200
    web.post("/label/1", data={"category": "Groceries"}, headers=origin)
    # the category is also applied to the other uncategorized transaction from the same counterparty
    assert c.execute("SELECT COUNT(*) FROM labels WHERE category = 'Groceries'").fetchone()[0] == 2
    web.post("/label/1", data={"kind": "reimbursable", "category": "Groceries", "share": "12,50"}, headers=origin)
    assert tuple(c.execute("SELECT kind, my_share_cents FROM labels WHERE tx_id = 1").fetchone()) == ("reimbursable", 1250)
    assert c.execute("SELECT spend_cents FROM counted WHERE id = 1").fetchone()[0] == 1250
    assert b"Groceries" in web.get("/?month=2026-01").data


def test_web_rejects_foreign_requests(client):
    web, c = client
    assert web.post("/label/1", data={"category": "x"}, headers={"Origin": "http://evil.example"}).status_code == 403
    assert web.post("/label/1", data={"category": "x"}).status_code == 403  # no Origin header
    assert web.get("/", headers={"Host": "evil.example"}).status_code == 400
    assert c.execute("SELECT COUNT(*) FROM labels").fetchone()[0] == 0


def test_autolabel_confirm_and_dashboard(client):
    web, c = client
    origin = {"Origin": "http://localhost"}
    c.execute("INSERT INTO transactions (id, account_id, dedupe_key, date, counterparty, amount_cents) VALUES (3,1,'c','2025-03-01','REWE Markt',-1000), (4,1,'d','2026-01-07','Apotheke am Eck',-700)")
    c.execute("INSERT INTO labels (tx_id, category) VALUES (4, 'Leisure')")  # manual label is never overwritten
    c.commit()
    assert web.post("/autolabel", headers=origin).status_code == 302
    assert tuple(c.execute("SELECT category, auto FROM labels WHERE tx_id = 3").fetchone()) == ("Groceries", 1)
    assert tuple(c.execute("SELECT category, auto FROM labels WHERE tx_id = 4").fetchone()) == ("Leisure", 0)
    assert b"auto-labeled, unchecked" in web.get("/?month=2026-01").data and b"REWE" in web.get("/transactions?review=1").data
    web.post("/confirm/3", headers=origin)
    assert c.execute("SELECT auto FROM labels WHERE tx_id = 3").fetchone()[0] == 0
    web.post("/label/3", data={"category": "Dining"}, headers=origin)  # editing also confirms
    assert tuple(c.execute("SELECT category, auto FROM labels WHERE tx_id = 3").fetchone()) == ("Dining", 0)
    page = web.get("/?year=2025").data
    assert b"2025-03" in page and b"Dining" in page and b"2026-01" not in page
    assert b"REWE" in web.get("/transactions?year=2025&category=Dining").data


def test_own_name_transfers_are_ignored_and_month_view(client):
    web, c = client
    origin = {"Origin": "http://localhost"}
    c.execute("INSERT INTO own_names VALUES ('Jane Q Doe')")
    c.execute("INSERT INTO transactions (id, account_id, dedupe_key, date, counterparty, amount_cents) VALUES "
              "(5,1,'e','2026-01-08','JANE Q DOE',-30000), (6,1,'f','2026-01-08','Jane Q Doe',30000), (7,1,'g','2026-01-09','Someone Else',-100)")
    c.execute("INSERT INTO labels (tx_id, kind) VALUES (7, 'reimbursable')")  # a manual label is never overridden
    c.commit()
    web.post("/autolabel", headers=origin)
    assert [tuple(r) for r in c.execute("SELECT kind, auto FROM labels WHERE tx_id IN (5, 6) ORDER BY tx_id")] == [("internal_transfer", 1)] * 2
    assert c.execute("SELECT kind FROM labels WHERE tx_id = 7").fetchone()[0] == "reimbursable"
    assert tuple(c.execute("SELECT SUM(spend_cents), SUM(income_cents) FROM counted WHERE id IN (5, 6)").fetchone()) == (0, 0)
    page = web.get("/?month=2026-01").data
    assert b"Shop" in page and b"JANE" not in page and web.get("/?month=x").status_code == 400


def test_inline_edit_undo_and_validation(client):
    web, c = client
    origin = {"Origin": "http://localhost"}
    d = web.post("/label/1", data={"category": "Groceries"}, headers=origin).get_json()
    assert d["also"] == 1 and 'id="t1"' in d["rows"] and 'id="t2"' in d["rows"] and d["unchecked"] == 1
    web.post("/label/1", data={"kind": "reimbursable"}, headers=origin)  # sending one field keeps the others
    assert tuple(c.execute("SELECT kind, category FROM labels WHERE tx_id = 1").fetchone()) == ("reimbursable", "Groceries")
    d = web.post("/label/1", data={"share": "12,50"}, headers=origin).get_json()
    assert c.execute("SELECT my_share_cents FROM labels WHERE tx_id = 1").fetchone()[0] == 1250
    for bad in ("NaN", "Infinity", "abc", "-1", "50,01", "1.234"):
        assert web.post("/label/1", data={"share": bad}, headers=origin).status_code == 400
    web.post("/restore", json=d["undo"], headers=origin)
    assert c.execute("SELECT my_share_cents FROM labels WHERE tx_id = 1").fetchone()[0] is None
    web.post("/label/1", data={"kind": ""}, headers=origin)
    first = web.post("/label/2", data={"category": ""}, headers=origin).get_json()
    web.post("/restore", json=first["undo"], headers=origin)
    assert tuple(c.execute("SELECT category, auto FROM labels WHERE tx_id = 2").fetchone()) == ("Groceries", 1)
    assert web.post("/restore", json=[{"tx_id": 1}], headers={"Origin": "http://evil.example"}).status_code == 403


def test_uncategorized_excludes_non_spending_and_clearing_category(client):
    web, c = client
    origin = {"Origin": "http://localhost"}
    c.execute("INSERT INTO transactions (id, account_id, dedupe_key, date, counterparty, amount_cents) VALUES "
              "(3,1,'c','2026-01-07','Employer',250000), (4,1,'d','2026-01-08','Savings',-10000), "
              "(5,1,'e','2026-01-09','SharedShop',-3000), (6,1,'f','2026-01-10','Zalando',1500)")
    c.execute("INSERT INTO labels (tx_id, kind) VALUES (4, 'internal_transfer'), (5, 'reimbursable'), (6, 'refund')")
    c.commit()
    uncat = web.get("/transactions?category=Uncategorized").data
    assert b"Shop" in uncat and b"Zalando" in uncat  # regular spend + uncategorized refund
    assert b"Employer" in uncat  # uncategorized income is surfaced too
    assert b"Savings" not in uncat and b"SharedShop" not in uncat
    # setting my_share > 0 on reimbursable puts it in Uncategorized until categorized
    web.post("/label/5", data={"share": "10,00"}, headers=origin)
    assert b"SharedShop" in web.get("/transactions?category=Uncategorized").data
    # switching a categorized transaction to an excluded kind clears category, and Undo restores it
    web.post("/label/1", data={"category": "Groceries"}, headers=origin)
    d = web.post("/label/1", data={"kind": "internal_transfer"}, headers=origin).get_json()
    assert tuple(c.execute("SELECT kind, category FROM labels WHERE tx_id = 1").fetchone()) == ("internal_transfer", None)
    web.post("/restore", json=d["undo"], headers=origin)
    assert tuple(c.execute("SELECT kind, category FROM labels WHERE tx_id = 1").fetchone()) == (None, "Groceries")


def test_cross_account_propagation_history_learning_and_umlauts(client):
    web, c = client
    origin = {"Origin": "http://localhost"}
    c.execute("INSERT INTO accounts (id, name, type) VALUES (2, 'Visa', 'credit_card')")
    c.execute("INSERT INTO own_names VALUES ('Jürgen Müller')")
    c.execute("INSERT INTO transactions (id, account_id, dedupe_key, date, counterparty, amount_cents) VALUES "
              "(3,1,'c','2026-01-07','PAYPAL *Kaffeehaus 123',-450), "
              "(4,2,'d','2026-01-08','Kaffeehaus 999',-500), "
              "(5,2,'e','2026-01-08','Kaffeehaus 999',500), "
              "(6,1,'f','2026-01-09','JÜRGEN MÜLLER',-20000), "
              "(7,1,'g','2026-01-10','BÄCKEREI AM ECK',-320)")
    c.commit()
    # labeling tx 3 propagates across accounts to normalized tx 4, but NOT incoming tx 5
    d = web.post("/label/3", data={"category": "Dining"}, headers=origin).get_json()
    assert d["also"] == 1
    assert tuple(c.execute("SELECT category, auto FROM labels WHERE tx_id = 4").fetchone()) == ("Dining", 1)
    assert c.execute("SELECT * FROM labels WHERE tx_id = 5").fetchone() is None
    # new synced tx from same merchant learns from confirmed tx 3 even though not in RULES
    c.execute("INSERT INTO transactions (id, account_id, dedupe_key, date, counterparty, amount_cents) VALUES "
              "(8,2,'h','2026-01-11','SUMUP *Kaffeehaus 555',-600)")
    c.commit()
    web.post("/autolabel", headers=origin)
    assert tuple(c.execute("SELECT category, auto FROM labels WHERE tx_id = 8").fetchone()) == ("Dining", 1)
    assert tuple(c.execute("SELECT kind, auto FROM labels WHERE tx_id = 6").fetchone()) == ("internal_transfer", 1)
    # umlaut-insensitive search
    assert b"ECK" in web.get("/transactions?q=b%C3%A4ckerei").data


def test_refund_netting_summary_strip_and_confirm_all(client):
    web, c = client
    origin = {"Origin": "http://localhost"}
    c.execute("INSERT INTO transactions (id, account_id, dedupe_key, date, counterparty, amount_cents) VALUES "
              "(3,1,'c','2026-01-07','Shop',3000), (4,1,'d','2026-01-08','REWE Markt',-1000), (5,1,'e','2026-01-09','Lidl',-1500)")
    c.execute("INSERT INTO labels (tx_id, kind, category) VALUES (3, 'refund', 'Shopping')")
    c.commit()
    # Shop: 50 + 20 - 30 refund = 40,00 € net in Top Merchants and in filtered summary strip
    ov = web.get("/?month=2026-01").data
    assert b"40,00" in ov
    tx_page = web.get("/transactions?q=Shop").data
    assert b"40,00" in tx_page
    # auto-label REWE & Lidl, then confirm only REWE via filtered confirm-all, and undo it
    web.post("/autolabel", headers=origin)
    assert b"Confirm all (2)" in web.get("/transactions?review=1").data
    res = web.post("/confirm-all?review=1&q=REWE", headers=origin).get_json()
    assert res["confirmed"] == 1 and res["unchecked"] == 1
    assert c.execute("SELECT auto FROM labels WHERE tx_id = 4").fetchone()[0] == 0
    assert c.execute("SELECT auto FROM labels WHERE tx_id = 5").fetchone()[0] == 1
    web.post("/restore", json=res["undo"], headers=origin)
    assert c.execute("SELECT auto FROM labels WHERE tx_id = 4").fetchone()[0] == 1


def test_zero_euro_verifications_and_category_dedupe(client):
    web, c = client
    origin = {"Origin": "http://localhost"}
    c.execute("INSERT INTO transactions (id, account_id, dedupe_key, date, counterparty, amount_cents) VALUES "
              "(3,1,'c','2026-01-07','Card Check Merchant',0)")
    c.commit()
    web.post("/autolabel", headers=origin)
    assert tuple(c.execute("SELECT kind, category, auto FROM labels WHERE tx_id = 3").fetchone()) == ("verification", None, 0)
    assert b"Card Check Merchant" not in web.get("/transactions?review=1").data
    assert b"Card Check Merchant" not in web.get("/transactions?category=Uncategorized").data
    assert b"Card check" in web.get("/transactions").data
    # submitting lowercase 'leisure' normalizes to canonical 'Leisure'
    web.post("/label/1", data={"category": "leisure"}, headers=origin)
    assert c.execute("SELECT category FROM labels WHERE tx_id = 1").fetchone()[0] == "Leisure"
    # merging via /accounts/category-cleanup
    web.post("/accounts/category-cleanup", data={"from_cat": "Leisure", "to_cat": "Dining"}, headers=origin)
    assert c.execute("SELECT category FROM labels WHERE tx_id = 1").fetchone()[0] == "Dining"


def test_cross_account_transfer_and_card_payment_matching(conn):
    import categorize
    import sync_common
    c24 = sync_common.upsert_account(conn, "C24", "checking", balance_cents=2000_00, source="enable_banking")
    rev = sync_common.upsert_account(conn, "Revolut EUR", "checking", balance_cents=500_00, source="enable_banking")
    tf = sync_common.upsert_account(conn, "TF Bank", "credit_card", balance_cents=-300_00, source="tfbank")
    sync_common.store_transactions(conn, c24, [
        {"dedupe_key": "a1", "date": "2026-02-01", "counterparty": "Revolut", "purpose": "Top up", "amount_cents": -250_00},
        {"dedupe_key": "a2", "date": "2026-02-05", "counterparty": "TF Bank", "purpose": "Card bill", "amount_cents": -300_00},
    ])
    sync_common.store_transactions(conn, rev, [
        {"dedupe_key": "b1", "date": "2026-02-02", "counterparty": "C24", "purpose": "Top up", "amount_cents": 250_00},
    ])
    sync_common.store_transactions(conn, tf, [
        {"dedupe_key": "c1", "date": "2026-02-06", "counterparty": "Payment", "purpose": "Thank you", "amount_cents": 300_00},
    ])
    kinds = {r["dedupe_key"]: (r["kind"], r["auto"]) for r in conn.execute(
        "SELECT t.dedupe_key, l.kind, l.auto FROM transactions t JOIN labels l ON l.tx_id = t.id"
    )}
    assert kinds["a1"] == ("internal_transfer", 1) and kinds["b1"] == ("internal_transfer", 1)
    assert kinds["a2"] == ("card_payment", 1) and kinds["c1"] == ("card_payment", 1)
    assert tuple(conn.execute("SELECT SUM(spend_cents), SUM(income_cents) FROM counted").fetchone()) == (0, 0)
    assert categorize.autolabel(conn) == 0


def test_multicurrency_portfolio_networth_and_connectors(client):
    from datetime import date
    import card_sync
    import enable_banking
    import scalable_sync
    import sync_common
    import tr_sync

    web, c = client
    # Pre-seed USD rate: 1 EUR = 1.10 USD
    c.execute("INSERT INTO fx_rates (date, currency, rate) VALUES ('2026-02-10', 'USD', 1.10), (?, 'USD', 1.10)", (date.today().isoformat(),))
    # Revolut USD pocket (via enable_banking parser + sync_common)
    rev_usd = sync_common.upsert_account(c, "Revolut USD", "checking", currency="USD", balance_cents=1100_00, source="enable_banking")
    eb_rows = enable_banking.parse_transactions([{
        "entry_reference": "eb1", "status": "BOOK", "booking_date": "2026-02-10",
        "transaction_amount": {"amount": "55.00", "currency": "USD"}, "credit_debit_indicator": "DBIT",
        "creditor": {"name": "US Diner"}, "remittance_information": ["Lunch"],
    }], "USD")
    sync_common.store_transactions(c, rev_usd, eb_rows)
    assert c.execute("SELECT spend_cents FROM counted WHERE id = (SELECT id FROM transactions WHERE dedupe_key = 'eb1')").fetchone()[0] == 50_00

    # Trade Republic cash + ETF holding
    tr_sync.store(c, [], cash_cents=1500_00, positions=[
        {"instrumentId": "IE00B4L5Y983", "name": "MSCI World", "netSize": "10", "price": "100.00", "averageBuyIn": "80.00"},
    ])
    # Scalable Capital cash + same ETF holding (should combine by ISIN!)
    scalable_sync.store(c, {
        "cash": 5000.00,
        "positions": [{"isin": "IE00B4L5Y983", "name": "MSCI World", "quantity": 5, "price": 100.00, "averageBuyIn": 90.00}],
    }, [{"id": "sc1", "date": "2026-02-10", "title": "Savings Plan", "amount": -200, "type": "SAVINGS_PLAN"}])
    # TF Bank credit card with debt
    card_sync.store_card(c, "tfbank", [{"date": "10.02.2026", "merchant": "Hotel", "amount": "-120,50"}], balance_cents=-200_00)
    c.commit()

    # Net worth = Revolut USD (1000) + TR cash (1500) + Scalable cash (5000) + Holdings (1500) - TF debt (200) = 8800 EUR
    nw = web.get("/networth").data
    assert b"8.800" in nw and b"MSCI World" in nw and b"Trade Republic" in nw and b"Scalable Capital" in nw
    accts_page = web.get("/accounts").data
    assert b"Revolut USD" in accts_page and b"TF Bank" in accts_page and b"Scalable Capital" in accts_page


def test_legacy_db_migration(tmp_path):
    import sqlcipher3
    path = str(tmp_path / "legacy.db")
    raw = sqlcipher3.connect(path)
    raw.execute(f"PRAGMA key = \"x'{KEY}'\"")
    raw.executescript("""
        CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, type TEXT NOT NULL CHECK (type IN ('checking', 'credit_card')));
        CREATE TABLE transactions (id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, dedupe_key TEXT NOT NULL, date TEXT NOT NULL,
          counterparty TEXT NOT NULL DEFAULT '', purpose TEXT NOT NULL DEFAULT '', amount_cents INTEGER NOT NULL, bank_type TEXT, UNIQUE (account_id, dedupe_key));
        CREATE TABLE own_names (name TEXT PRIMARY KEY);
        CREATE TABLE labels (tx_id INTEGER PRIMARY KEY, kind TEXT CHECK (kind IN ('reimbursable','reimbursement','internal_transfer','card_payment','refund','investment')),
          category TEXT, my_share_cents INTEGER, auto INTEGER NOT NULL DEFAULT 0);
        CREATE VIEW counted AS SELECT t.id, t.account_id, t.date, substr(t.date,1,4) year, substr(t.date,1,7) month, COALESCE(l.category,'Uncategorized') category,
          CASE WHEN l.kind IS NULL THEN MAX(-t.amount_cents,0) ELSE 0 END spend_cents, 0 income_cents FROM transactions t LEFT JOIN labels l ON l.tx_id = t.id;
        INSERT INTO accounts VALUES (1, 'Trade Republic', 'checking');
        INSERT INTO transactions VALUES (1, 1, 'k1', '2026-01-05', 'Cinema', '', -1500, 'CARD_TRANSACTION'), (2, 1, 'k2', '2026-01-06', 'Verify', '', 0, 'CARD_VERIFICATION');
        INSERT INTO labels VALUES (1, NULL, 'leisure', NULL, 0);
    """)
    raw.close()
    migrated = db.connect(path, KEY)
    assert migrated.execute("SELECT category FROM labels WHERE tx_id = 1").fetchone()[0] == "Leisure"
    migrated.execute("INSERT INTO labels (tx_id, kind, auto) VALUES (2, 'verification', 0)")
    assert migrated.execute("SELECT spend_cents FROM counted WHERE id = 1").fetchone()[0] == 1500
    assert migrated.execute("SELECT spend_cents FROM counted WHERE id = 2").fetchone()[0] == 0


def test_in_app_tr_login_sync_all_and_consent_badge(client, monkeypatch):
    import card_sync
    import enable_banking
    import scalable_sync
    import tr_sync

    web, c = client
    origin = {"Origin": "http://localhost"}

    # Expiring PSD2 consent shows amber badge in nav
    from datetime import date, timedelta
    exp_soon = (date.today() + timedelta(days=5)).isoformat()
    c.execute("UPDATE accounts SET consent_expires_at = ? WHERE id = 1", (exp_soon,))
    c.commit()
    assert b"bank consent(s) expiring soon" in web.get("/").data

    # Invalid TR phone redirects with error, never crashes
    r = web.post("/accounts/tr-start", data={"phone": "0176", "pin": "1234"}, headers=origin)
    assert r.status_code == 302 and "tr_login=1" in r.headers["Location"]

    # Mocked in-app 2-step TR login clears PIN from memory and syncs
    class FakeTR:
        def __init__(self, phone_no, pin, **kw):
            assert phone_no and pin  # mirrors pytr's non-empty pin requirement
            self.phone_no, self.pin = phone_no, pin
            self.weblogin_needs_authenticator = True
            self._websession = type("S", (), {"cookies": type("CJ", (), {
                "__iter__": lambda s: iter([type("C", (), {"name": "tr_sess", "value": "tok", "domain": "api.tr", "path": "/", "secure": True})()]),
                "set": lambda s, *a, **k: None,
            })()})()
        def initiate_weblogin(self):
            assert self.pin == "1234"
        def complete_weblogin(self, code=None):
            assert code == "654321"
        def settings(self):
            assert self.pin == ""  # pin must be wiped before resuming session

    stored_keys = {}
    monkeypatch.setattr(tr_sync, "TradeRepublicApi", FakeTR)
    monkeypatch.setattr(tr_sync.keyring, "set_password", lambda s, k, v: stored_keys.__setitem__(k, v))
    monkeypatch.setattr(tr_sync.keyring, "get_password", lambda s, k: stored_keys.get(k))
    async def fake_fetch(tr):
        return ([{"id": "tr1", "timestamp": "2026-11-10T10:00:00Z", "title": "REWE", "body": "", "eventType": "CARD_TRANSACTION", "amount": {"value": -12.5}}], 500_00, [])
    monkeypatch.setattr(tr_sync, "fetch", fake_fetch)

    res = tr_sync.start_web_login("+491761234567", "1234")
    assert res["needs_code"] is True
    assert tr_sync._pending_logins[res["token"]][1].pin == ""  # PIN immediately wiped from memory
    fin = tr_sync.finish_web_login(res["token"], "654321", c)
    assert fin["new"] == 1 and stored_keys["tr_phone"] == "+491761234567" and "tr_session" in stored_keys
    assert tr_sync._restore_session() is not None  # restores saved session without needing PIN

    # Sync status + card provider guard + CSRF on sync-all
    assert web.get("/sync-status").get_json()["running"] is False
    assert web.post("/accounts/sync-all").status_code == 403
    assert web.post("/accounts/sync-card/unknown", headers=origin).status_code == 404
    monkeypatch.setattr(card_sync, "is_installed", lambda: False)
    r2 = web.post("/accounts/sync-card/tfbank", headers=origin)
    assert r2.status_code == 302 and "Playwright" in r2.headers["Location"]
    monkeypatch.setattr(enable_banking, "is_configured", lambda: False)
    monkeypatch.setattr(scalable_sync, "is_installed", lambda: False)
    monkeypatch.setattr(tr_sync, "has_session", lambda: False)
    assert web.post("/accounts/sync-all", headers=origin).status_code == 302


def test_delete_account_cascades_and_prunes_psd2_session(client, monkeypatch):
    import enable_banking
    import sync_common

    web, c = client
    origin = {"Origin": "http://localhost"}
    acct_id = sync_common.upsert_account(c, "Joint C24", "checking", balance_cents=100_00, source="enable_banking", external_id="uid-joint")
    sync_common.store_transactions(c, acct_id, [{"dedupe_key": "p1", "date": "2026-02-01", "counterparty": "REWE", "purpose": "", "amount_cents": -10_00}])
    sync_common.store_holdings(c, acct_id, [{"isin": "DE0001", "name": "Test", "qty": 1, "price_cents": 100, "value_cents": 100, "cost_cents": 100}])

    saved = [{"session_id": "s1", "aspsp": "C24", "accounts": [{"uid": "uid-mine"}, {"uid": "uid-joint"}]}]
    monkeypatch.setattr(enable_banking, "_load_sessions", lambda: list(saved))
    monkeypatch.setattr(enable_banking, "_save_sessions", lambda s: saved.__setitem__(slice(None), s))

    assert web.post(f"/accounts/delete/{acct_id}").status_code == 403  # CSRF protected
    r = web.post(f"/accounts/delete/{acct_id}", headers=origin)
    assert r.status_code == 302
    assert c.execute("SELECT COUNT(*) FROM accounts WHERE id = ?", (acct_id,)).fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM transactions WHERE account_id = ?", (acct_id,)).fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM holdings WHERE account_id = ?", (acct_id,)).fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM snapshots WHERE account_id = ?", (acct_id,)).fetchone()[0] == 0
    assert [a["uid"] for a in saved[0]["accounts"]] == ["uid-mine"]


def test_own_name_combinations_and_quick_add(client):
    import categorize

    web, c = client
    origin = {"Origin": "http://localhost"}
    names = ["Alex Jordan Miller"]
    # Any >=2 parts match regardless of order or suffixes like TR
    for match in ("Alex Jordan Miller TR", "Miller, Alex", "Jordan Miller", "ALEX JORDAN", "Miller Alex TR"):
        assert categorize.is_own_name(match, names)
    # Relative sharing only the last name must NOT match
    assert not categorize.is_own_name("Maria Miller", names)
    assert not categorize.is_own_name("Miller Bakery", names)

    c.execute("INSERT INTO transactions (id, account_id, dedupe_key, date, counterparty, amount_cents) VALUES "
              "(3,1,'c','2026-01-07','Alex Jordan Miller TR',-10000), (4,1,'d','2026-01-08','Miller, Jordan',10000)")
    c.commit()
    res = web.post("/own-name/quick", data={"name": "Alex Jordan Miller TR", "tx_id": "3"}, headers=origin).get_json()
    assert res["added"] == "Alex Jordan Miller TR"
    assert c.execute("SELECT kind FROM labels WHERE tx_id = 3").fetchone()[0] == "internal_transfer"
    assert c.execute("SELECT kind FROM labels WHERE tx_id = 4").fetchone()[0] == "internal_transfer"


def test_same_name_pockets_do_not_overwrite_balances(conn):
    import enable_banking
    import sync_common

    assert enable_banking._acct_name("C24", {"name": "Holder Name", "product": "C24 Smartkonto", "currency": "EUR"}, True) == "C24 Smartkonto"
    assert enable_banking._acct_type({"product": "C24 PocketZINS Smart", "details": "Tagesgeld", "cash_account_type": "CACC"}) == "savings"
    a1 = sync_common.upsert_account(conn, "Bank Pocket", "checking", balance_cents=1234_56, source="enable_banking", external_id="uid-1")
    a2 = sync_common.upsert_account(conn, "Bank Pocket", "savings", balance_cents=0, source="enable_banking", external_id="uid-2")
    assert a1 != a2
    assert conn.execute("SELECT balance_cents FROM accounts WHERE id = ?", (a1,)).fetchone()[0] == 1234_56
    assert conn.execute("SELECT balance_cents FROM accounts WHERE id = ?", (a2,)).fetchone()[0] == 0


def test_tfbank_keyring_validation(client, monkeypatch):
    import card_sync

    web, _ = client
    origin = {"Origin": "http://localhost"}
    store = {}
    monkeypatch.setattr(card_sync.keyring, "set_password", lambda s, k, v: store.__setitem__(k, v))
    monkeypatch.setattr(card_sync.keyring, "get_password", lambda s, k: store.get(k))
    monkeypatch.setattr(card_sync, "is_installed", lambda: False)

    # Rejects invalid DOB format
    r = web.post("/accounts/sync-card/tfbank", data={"customer_id": "123456", "dob": "1990-01-01"}, headers=origin)
    assert r.status_code == 302 and "TT.MM.JJJJ" in r.headers["Location"]
    assert not card_sync.has_tf_login()

    # Valid customer_id + DD.MM.YYYY saves to OS keyring
    web.post("/accounts/sync-card/tfbank", data={"customer_id": "123 456", "dob": "01.01.1990"}, headers=origin)
    assert card_sync.get_tf_login() == ("123456", "01.01.1990")
    assert card_sync.has_tf_login()


def test_db_wal_pragmas_once_only_migration_and_key_validation(tmp_path, monkeypatch):
    path = str(tmp_path / "pragmas.db")
    # Invalid keys are rejected before PRAGMA key
    for bad_key in ("short", "z" * 64, "ab" * 31 + "'; DROP TABLE accounts;--"):
        with pytest.raises(ValueError):
            db.connect(path, bad_key)

    calls = []
    orig_migrate = db._migrate
    monkeypatch.setattr(db, "_migrate", lambda c: (calls.append(1), orig_migrate(c)))

    c1 = db.connect(path, KEY)
    assert c1.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert c1.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert c1.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    c1.close()

    # Subsequent connections to the same DB path skip _migrate() / schema.sql DDL
    c2 = db.connect(path, KEY)
    assert c2.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert c2.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert c2.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    c2.close()
    assert len(calls) == 0  # brand-new DB had no pre-existing transactions table on first init, and skipped on c2

    # Existing DB path (not yet in _initialized) runs _migrate() exactly once
    db._initialized.clear()
    c3 = db.connect(path, KEY)
    c3.close()
    c4 = db.connect(path, KEY)
    c4.close()
    assert len(calls) == 1


def test_keyring_unavailable_degrades_gracefully(monkeypatch):
    import keyring
    import card_sync
    import enable_banking
    import tr_sync

    def boom(*a, **k):
        raise keyring.errors.NoKeyringError("no backend")

    monkeypatch.setattr(keyring, "get_password", boom)
    assert enable_banking.is_configured() is False
    assert enable_banking._load_sessions() == []
    assert enable_banking.account_aspsps() == {}
    assert tr_sync.has_session() is False
    assert tr_sync.saved_phone() == ""
    assert card_sync.get_tf_login() == ("", "")
    assert card_sync.has_tf_login() is False


def test_snapshot_carry_forward_on_partial_syncs(conn):
    from datetime import date, timedelta
    import sync_common

    yesterday = (date.today() - timedelta(days=1)).isoformat()
    today = date.today().isoformat()

    # Account 1: yesterday had both cash and invested; today only cash syncs
    a1 = sync_common.upsert_account(conn, "Broker Cash First", "broker", source="tr")
    conn.execute("INSERT INTO snapshots (date, account_id, cash_cents, invested_cents) VALUES (?, ?, 150000, 800000)", (yesterday, a1))
    conn.commit()
    sync_common.upsert_account(conn, "Broker Cash First", "broker", balance_cents=1600_00, source="tr")
    row1 = conn.execute("SELECT cash_cents, invested_cents FROM snapshots WHERE date = ? AND account_id = ?", (today, a1)).fetchone()
    assert tuple(row1) == (1600_00, 8000_00)

    # Account 2: yesterday had both cash and invested; today only holdings sync
    a2 = sync_common.upsert_account(conn, "Broker Holdings First", "broker", source="scalable")
    conn.execute("INSERT INTO snapshots (date, account_id, cash_cents, invested_cents) VALUES (?, ?, 200000, 500000)", (yesterday, a2))
    conn.commit()
    sync_common.store_holdings(conn, a2, [{"isin": "IE0001", "name": "ETF", "qty": 10, "price_cents": 600_00, "value_cents": 6000_00, "cost_cents": 5000_00}])
    row2 = conn.execute("SELECT cash_cents, invested_cents FROM snapshots WHERE date = ? AND account_id = ?", (today, a2)).fetchone()
    assert tuple(row2) == (2000_00, 6000_00)


def test_tr_empty_or_partial_ticker_guard_preserves_holdings(conn, monkeypatch):
    import asyncio
    import tr_sync

    # Seed an existing Trade Republic holding
    tr_sync.store(conn, [], cash_cents=500_00, positions=[
        {"instrumentId": "IE00B4L5Y983", "name": "MSCI World", "netSize": "5", "price": "100.00", "averageBuyIn": "90.00"},
    ])
    assert conn.execute("SELECT COUNT(*) FROM holdings").fetchone()[0] == 1

    class FakeWS:
        def __init__(self, raw_positions):
            self.closed = False
            self._queue = [
                (1, {"type": "timelineTransactions"}, {"items": [], "cursors": {}}),
                (2, {"type": "cash"}, [{"amount": 520.0}]),
                (3, {"type": "compactPortfolioByType"}, {"categories": [{"positions": raw_positions}]}),
            ]
        async def timeline_transactions(self, after=None): pass
        async def cash(self): pass
        async def compact_portfolio(self): pass
        async def unsubscribe(self, sub_id): pass
        async def recv(self): return self._queue.pop(0)
        async def close(self): self.closed = True

    async def noop_details(tr, pos): pass
    async def failed_tickers(tr, pos): pass  # leaves "price" missing
    async def partial_tickers(tr, pos): pos[0]["price"] = "105.00"  # only 1 of 2 gets a price

    monkeypatch.setattr(tr_sync, "fetch_instrument_details", noop_details)

    # Complete ticker failure -> positions is None -> existing holdings preserved
    monkeypatch.setattr(tr_sync, "fetch_tickers", failed_tickers)
    _, cash, pos = asyncio.run(tr_sync.fetch(FakeWS([{"isin": "IE00B4L5Y983", "netSize": "5"}])))
    assert cash == 520_00 and pos is None
    tr_sync.store(conn, [], cash_cents=cash, positions=pos)
    assert conn.execute("SELECT COUNT(*) FROM holdings").fetchone()[0] == 1

    # Partial ticker failure -> positions is None -> existing holdings preserved
    monkeypatch.setattr(tr_sync, "fetch_tickers", partial_tickers)
    _, _, pos_partial = asyncio.run(tr_sync.fetch(FakeWS([
        {"isin": "IE00B4L5Y983", "netSize": "5"},
        {"isin": "DE0000000001", "netSize": "2"},
    ])))
    assert pos_partial is None

    # Legitimately empty portfolio -> returns [] and clears holdings
    _, _, pos_empty = asyncio.run(tr_sync.fetch(FakeWS([])))
    assert pos_empty == []
    tr_sync.store(conn, [], cash_cents=520_00, positions=pos_empty)
    assert conn.execute("SELECT COUNT(*) FROM holdings").fetchone()[0] == 0

    # Websocket is always closed even if timeline_transactions fails
    class FailingWS(FakeWS):
        async def timeline_transactions(self, after=None):
            raise RuntimeError("ws disconnect")
    ws_fail = FailingWS([])
    with pytest.raises(RuntimeError):
        asyncio.run(tr_sync.fetch(ws_fail))
    assert ws_fail.closed is True


def test_security_headers_sanitized_errors_lock_and_delete_guard(client, monkeypatch):
    import app as webapp
    import enable_banking
    import scalable_sync
    import sync_common
    import tr_sync

    web, c = client
    origin = {"Origin": "http://localhost"}

    # Security headers on HTML responses
    resp = web.get("/")
    assert resp.headers["Referrer-Policy"] == "same-origin"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["X-Frame-Options"] == "DENY"
    csp = resp.headers["Content-Security-Policy"]
    assert "default-src 'self'" in csp and "script-src 'self'" in csp and "frame-ancestors 'none'" in csp

    # Same-origin form POSTs with Origin: null succeed only with Sec-Fetch-Site: same-origin
    assert web.post("/accounts/sync-all", headers={"Origin": "null", "Sec-Fetch-Site": "same-origin"}).status_code == 302
    assert web.post("/accounts/sync-all", headers={"Origin": "null", "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert web.post("/accounts/sync-all", headers={"Origin": "null"}).status_code == 403
    assert web.post("/accounts/sync-all", headers={"Origin": "http://evil.example", "Sec-Fetch-Site": "same-origin"}).status_code == 403

    # Sensitive details in exceptions never leak into redirect query params
    secret = "IBAN_DE89_SECRET_TOKEN_999"
    monkeypatch.setattr(enable_banking, "start_auth", lambda *a, **k: (_ for _ in ()).throw(RuntimeError(secret)))
    r = web.post("/accounts/connect", data={"aspsp_name": "C24", "aspsp_country": "DE"}, headers=origin)
    assert r.status_code == 302 and secret not in r.headers["Location"] and "RuntimeError" in r.headers["Location"]

    monkeypatch.setattr(enable_banking, "sync_all", lambda *a, **k: (_ for _ in ()).throw(RuntimeError(secret)))
    r = web.post("/accounts/sync-psd2", headers=origin)
    assert r.status_code == 302 and secret not in r.headers["Location"]

    monkeypatch.setattr(scalable_sync, "sync", lambda *a, **k: (_ for _ in ()).throw(RuntimeError(secret)))
    r = web.post("/accounts/sync-scalable", headers=origin)
    assert r.status_code == 302 and secret not in r.headers["Location"]

    monkeypatch.setattr(tr_sync, "start_web_login", lambda *a, **k: (_ for _ in ()).throw(RuntimeError(secret)))
    r = web.post("/accounts/tr-start", data={"phone": "+491761234567", "pin": "1234"}, headers=origin)
    assert r.status_code == 302 and secret not in r.headers["Location"]

    # Callback must not reflect attacker-supplied error_description
    webapp._oauth_states.add("st1")
    r = web.get(f"/callback?state=st1&error_description={secret}")
    assert r.status_code == 302 and secret not in r.headers["Location"]

    # tr_start_route checks _sync_lock BEFORE calling start_web_login (no TOCTOU duplicate push)
    called = []
    monkeypatch.setattr(tr_sync, "start_web_login", lambda *a, **k: called.append(1))
    assert webapp._sync_lock.acquire(blocking=False)
    try:
        r = web.post("/accounts/tr-start", data={"phone": "+491761234567", "pin": "1234"}, headers=origin)
        assert r.status_code == 302 and "already+in+progress" in r.headers["Location"]
        assert called == []
    finally:
        webapp._sync_lock.release()

    # delete_account_route only calls enable_banking.remove_account when source == 'enable_banking'
    removed = []
    monkeypatch.setattr(enable_banking, "remove_account", lambda uid: removed.append(uid))
    tr_acct = sync_common.upsert_account(c, "Trade Republic", "broker", source="tr", external_id="tr-ext-1")
    web.post(f"/accounts/delete/{tr_acct}", headers=origin)
    assert removed == []

    # Unattended sync sanitizes connector errors in _sync_state["error"]
    monkeypatch.setattr(scalable_sync, "is_installed", lambda: True)
    monkeypatch.setattr(scalable_sync, "is_logged_in", lambda: True)
    monkeypatch.setattr(scalable_sync, "sync", lambda conn: (_ for _ in ()).throw(RuntimeError(secret)))
    state = webapp.run_unattended_sync()
    assert secret not in state["error"] and "Scalable: RuntimeError" in state["error"]


def test_psd2_multiword_renewal_remittance_none_and_pagination_cap(client, monkeypatch):
    from datetime import date, timedelta
    import enable_banking

    web, c = client
    exp_soon = (date.today() + timedelta(days=3)).isoformat()

    # exchange_code persists country and exact multi-word ASPSP name
    monkeypatch.setattr(enable_banking, "_req", lambda m, p, **kw: {
        "session_id": "sess-db-at",
        "aspsp": {"name": "Deutsche Bank", "country": "AT"},
        "access": {"valid_until": f"{exp_soon}T00:00:00+00:00"},
        "accounts": [{"uid": "uid-db-1", "product": "Girokonto", "currency": "EUR", "cash_account_type": "CACC"}],
    })
    entry = enable_banking.exchange_code("code-1", c)
    assert entry["aspsp"] == "Deutsche Bank" and entry["country"] == "AT"
    assert enable_banking.account_aspsps()["uid-db-1"] == ("Deutsche Bank", "AT")

    # /accounts renewal form uses exact multi-word ASPSP name + AT country (not "Deutsche" + "DE")
    page = web.get("/accounts").data
    assert b'value="Deutsche Bank"' in page and b'value="AT"' in page

    # remittance_information containing None does not crash
    rows = enable_banking.parse_transactions([{
        "entry_reference": "r1", "status": "BOOK", "booking_date": "2026-03-01",
        "transaction_amount": {"amount": "12.50", "currency": "EUR"}, "credit_debit_indicator": "DBIT",
        "creditor": {"name": "Bakery"}, "remittance_information": ["Bread", None, "Roll"],
    }])
    assert rows[0]["purpose"] == "Bread Roll"

    # Pagination stops on repeated continuation_key
    calls = []
    def loop_req(m, p, params=None, **kw):
        calls.append(params.get("continuation_key"))
        return {"transactions": [{"entry_reference": f"t{len(calls)}"}], "continuation_key": "same-key"}
    monkeypatch.setattr(enable_banking, "_req", loop_req)
    txs = enable_banking._fetch_transactions("uid-1")
    assert len(calls) == 2 and len(txs) == 2

    # Pagination caps at MAX_TX_PAGES even with ever-changing continuation keys
    calls.clear()
    def endless_req(m, p, params=None, **kw):
        calls.append(1)
        return {"transactions": [{"entry_reference": f"e{len(calls)}"}], "continuation_key": f"k{len(calls)}"}
    monkeypatch.setattr(enable_banking, "_req", endless_req)
    txs = enable_banking._fetch_transactions("uid-1")
    assert len(calls) == enable_banking.MAX_TX_PAGES and len(txs) == enable_banking.MAX_TX_PAGES

    # HTTP error labels report safe status hints without leaking raw response bodies
    import requests
    def make_http_err(code, body):
        resp = requests.Response()
        resp.status_code = code
        resp._content = body
        return requests.HTTPError(response=resp)

    assert "HTTP 429" in enable_banking._http_err_label(make_http_err(429, b'{"error":"ACCESS_EXCEEDED","message":"IBAN_SECRET"}'))
    assert "IBAN_SECRET" not in enable_banking._http_err_label(make_http_err(429, b'{"error":"ACCESS_EXCEEDED","message":"IBAN_SECRET"}'))
    assert "reconnect" in enable_banking._http_err_label(make_http_err(401, b'{"error":"EXPIRED_SESSION"}'))
    assert "HTTP 503" in enable_banking._http_err_label(make_http_err(503, b'secret html'))
    assert "IBAN_SECRET" not in enable_banking._http_err_label(make_http_err(400, b'{"error":"IBAN_SECRET"}'))


def test_card_sync_balance_ignores_tx_fields():
    import card_sync

    # Nested transaction-level `balance` must NOT supply or overwrite the account's card balance
    payload = {
        "latestTransaction": {"bookingDate": "2026-03-01", "amount": -15.0, "balance": 999.99},
        "transactions": [
            {"bookingDate": "2026-03-01", "merchantName": "Cafe", "amount": -4.50, "balance": -12.34},
            {"bookingDate": "2026-03-02", "merchantName": "Store", "amount": -20.00, "saldo": -32.34},
        ],
        "accountSummary": {"usedCredit": 415.25},
    }
    items, bal = card_sync._collect_json_items(payload)
    assert len(items) == 2
    assert bal == -415_25

    # Top-level balance wins over any nested child balance
    payload2 = {"nested": {"balance": 0}, "currentBalance": -250.00}
    _, bal2 = card_sync._collect_json_items(payload2)
    assert bal2 == -250_00

    # List of account summaries containing a statement 'date' is NOT misclassified as transactions
    payload3 = [{"accountId": "c1", "date": "2026-03-01", "currentBalance": -180.50}]
    items3, bal3 = card_sync._collect_json_items(payload3)
    assert items3 == [] and bal3 == -180_50


def test_eur0_negative_and_normalized_top_merchants(client):
    import app as webapp

    assert webapp.eur0(0) == "0 €"
    assert webapp.eur0(1234_56) == "1.234 €"
    assert webapp.eur0(-50) == "0 €"
    assert webapp.eur0(-150) == "−1 €"
    assert webapp.eur0(-1234_56) == "−1.234 €"

    web, c = client
    c.execute("INSERT INTO transactions (id, account_id, dedupe_key, date, counterparty, amount_cents) VALUES "
              "(3,1,'c','2026-02-01','PAYPAL *Kaffeehaus 123',-450), "
              "(4,1,'d','2026-02-02','Kaffeehaus 999',-500), "
              "(5,1,'e','2026-02-03','SUMUP *Kaffeehaus 555',-600), "
              "(6,1,'f','2026-02-04','Kaffeehaus 111',200)")
    c.execute("INSERT INTO labels (tx_id, kind, category) VALUES (6, 'refund', 'Dining')")
    c.commit()
    ov = web.get("/?month=2026-02").data
    # 4.50 + 5.00 + 6.00 - 2.00 refund = 13.50 € grouped under one "Kaffeehaus" with 3 payments
    top_panel = ov.split(b"<h2>Top merchants</h2>")[1].split(b"<h2>Biggest expenses</h2>")[0]
    assert b"<b>Kaffeehaus</b>" in top_panel and b"13,50" in top_panel and b"3 payments" in top_panel
    assert b"PAYPAL *Kaffeehaus" not in top_panel and b"SUMUP *Kaffeehaus" not in top_panel


def test_reimbursable_balance_tracker_and_filter(client):
    web, c = client
    origin = {"Origin": "http://localhost"}

    # Before any reimbursable labels, indicator is absent on Overview
    assert b"Owed to you" not in web.get("/?month=2026-01").data

    c.execute("INSERT INTO transactions (id, account_id, dedupe_key, date, counterparty, amount_cents, eur_cents) VALUES "
              "(3,1,'c','2026-01-10','Shared Groceries',-10000,-10000), "
              "(4,1,'d','2026-01-12','Pharmacy',-3000,NULL), "
              "(5,1,'e','2026-02-01','Flatmate Repayment',5000,5000)")
    c.execute("INSERT INTO labels (tx_id, kind, my_share_cents) VALUES "
              "(3, 'reimbursable', 4000), "   # 60,00 € owed
              "(4, 'reimbursable', NULL), "   # 30,00 € owed
              "(5, 'reimbursement', NULL)")   # -50,00 € repaid -> net 40,00 € owed
    c.commit()

    # Shown on Overview (all-time balance even when viewing Jan only), Net Worth, and Transactions
    for url in ("/?month=2026-01", "/networth", "/transactions"):
        page = web.get(url).data
        assert b"Owed to you (reimbursable)" in page
        assert b"40,00" in page
        assert b"/transactions?kind=reimb_all" in page

    # Filtered view shows both reimbursable & reimbursement rows, excluding regular tx
    filt = web.get("/transactions?kind=reimb_all").data
    assert b"Shared Groceries" in filt and b"Pharmacy" in filt and b"Flatmate Repayment" in filt
    assert b">Shop<" not in filt

    # Updating my_share_cents inline returns updated live reimbursable balance
    res = web.post("/label/3", data={"share": "60,00"}, headers=origin).get_json()
    assert res["reimb_has"] is True and res["reimb_owed"] == 20_00


def test_income_audit_overview_and_year_chart(client):
    web, c = client
    c.execute("INSERT INTO transactions (id, account_id, dedupe_key, date, counterparty, amount_cents) VALUES "
              "(3,1,'c','2026-01-07','Employer',250000), (4,1,'d','2026-01-08','Uncle',3000), (5,1,'e','2025-12-08','Employer',1000)")
    c.execute("INSERT INTO labels (tx_id, category) VALUES (3, 'Salary')")
    c.commit()
    page = web.get("/transactions?month=2026-01&flow=income&sort=amount").data
    assert b'data-name="Shop"' not in page and page.index(b"Employer") < page.index(b"Uncle") and b'class="day"' not in page
    page = web.get("/transactions?month=2026-01&flow=spend").data
    assert b'data-name="Shop"' in page and b"Employer" not in page
    assert b"Uncle" in web.get("/transactions?flow=income&category=Uncategorized").data
    page = web.get("/?month=2026-01").data.decode()
    assert "Savings rate" in page and "97%" in page and "flow=income&sort=amount" in page and "Salary" not in page  # (2530 - 70) / 2530
    page = web.get("/?month=2026-01&flow=income").data
    assert all(x in page for x in (b"Income sources", b"Salary", b"Uncle", b"Uncategorized")) and b"Shop" not in page
    page = web.get("/?year=2026&flow=income").data.decode()
    assert "Net: 2.460,00 €" in page and "Saved: 97%" in page
    assert "Savings rate" not in web.get("/?month=2025-11").data.decode()


def test_income_autolabel_refunds_banks_and_manual_income_sticks(client):
    import categorize
    web, c = client
    origin = {"Origin": "http://localhost"}
    c.execute("INSERT INTO accounts (id, name, type) VALUES (2, 'Trade Republic', 'broker'), (3, 'Visa', 'credit_card')")
    c.execute("INSERT INTO transactions (id, account_id, dedupe_key, date, counterparty, purpose, amount_cents) VALUES "
              "(10,1,'a1','2026-02-01','Acme GmbH','Gehalt Februar',250000), (11,2,'a2','2026-02-01','Trade Republic','Saveback',500), "
              "(12,1,'a3','2026-02-02','Trade Republic Bank GmbH','Auszahlung',70000), (13,2,'a4','2026-02-03','Trade Republic','Korrektur',300), "
              "(14,3,'a5','2026-02-04','Danke','Lastschrift',12345), "
              "(20,1,'b1','2026-02-05','Zalando','',-8000), (21,1,'b2','2026-02-15','Zalando','',3000), "  # refund inherits category
              "(22,1,'b3','2026-02-01','Pharma Nord','',900), (23,1,'b4','2026-02-05','Pharma Nord','',-900), "  # inflow before purchase
              "(24,1,'b5','2026-02-06','SharedShop','',-4000), (25,1,'b6','2026-02-08','SharedShop','',4000), "
              "(26,1,'b7','2026-02-09','TF Bank AB','',-5555)")
    c.execute("INSERT INTO labels (tx_id, kind) VALUES (24, 'reimbursable')")
    c.commit()
    categorize.autolabel(c)
    got = {r["tx_id"]: (r["kind"], r["category"]) for r in c.execute("SELECT * FROM labels WHERE auto = 1")}
    assert got[10] == (None, "Salary") and got[11] == (None, "Cashback")
    assert got[12] == ("internal_transfer", None) and 13 not in got  # a bank's own credit on its own account is no transfer
    assert got[14] == ("card_payment", None) and got[26] == ("card_payment", None)
    assert got[20] == (None, "Shopping") and got[21] == ("refund", "Shopping")
    assert 22 not in got
    assert got[25] == ("reimbursement", None)  # refund of a reimbursable never lowers my spending
    # deciding "Income" by hand survives the next auto-label run, and Undo still restores the flag
    d = web.post("/label/21", data={"kind": ""}, headers=origin).get_json()
    categorize.autolabel(c)
    assert tuple(c.execute("SELECT kind, category, auto FROM labels WHERE tx_id = 21").fetchone()) == (None, None, 0)
    assert c.execute("SELECT income_cents FROM counted WHERE id = 21").fetchone()[0] == 3000
    web.post("/restore", json=d["undo"], headers=origin)
    assert tuple(c.execute("SELECT kind, auto FROM labels WHERE tx_id = 21").fetchone()) == ("refund", 1)
    # a confirmed income category is learned for the same payer
    web.post("/label/13", data={"category": "Other Income"}, headers=origin)
    c.execute("INSERT INTO transactions (id, account_id, dedupe_key, date, counterparty, amount_cents) VALUES (30,2,'z','2026-03-01','Trade Republic',400)")
    categorize.autolabel(c)
    assert tuple(c.execute("SELECT category, auto FROM labels WHERE tx_id = 30").fetchone()) == ("Other Income", 1)


def test_psd2_renewal_keeps_accounts_and_transactions(client, monkeypatch):
    import enable_banking
    _, c = client

    def connect(uids, hashes):
        monkeypatch.setattr(enable_banking, "_req", lambda m, p, **kw: {
            "session_id": f"s-{uids[0]}", "aspsp": {"name": "Revolut", "country": "DE"}, "access": {"valid_until": "2026-06-01"},
            "accounts": [{"uid": u, "currency": "EUR", **({"identification_hash": h} if h else {})} for u, h in zip(uids, hashes)],
        })
        enable_banking.exchange_code("code", c)
        return c.execute("SELECT name, external_id FROM accounts WHERE source = 'enable_banking' ORDER BY id").fetchall()

    assert [tuple(r) for r in connect(["a1", "b1"], [None, None])] == [("Revolut EUR", "a1"), ("Revolut EUR #2", "b1")]
    # sessions saved without a hash are matched by name, later ones by hash even when the bank changes the order
    assert [tuple(r) for r in connect(["a2", "b2"], ["ha", "hb"])] == [("Revolut EUR", "a2"), ("Revolut EUR #2", "b2")]
    assert [tuple(r) for r in connect(["b3", "a3"], ["hb", "ha"])] == [("Revolut EUR", "a3"), ("Revolut EUR #2", "b3")]


def test_psd2_transaction_id_is_not_used_for_dedupe():
    import enable_banking
    tx = {"booking_date": "2026-03-01", "transaction_amount": {"amount": "5.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT"}
    first, second = (enable_banking.parse_transactions([{**tx, "transaction_id": i}])[0]["dedupe_key"] for i in ("x", "y"))
    assert first == second


def test_tr_session_survives_being_offline(client, monkeypatch):
    import keyring
    import requests
    import tr_sync

    class Offline:
        def __init__(self, **kw): self._websession = requests.Session()
        def settings(self): raise requests.ConnectionError

    monkeypatch.setattr(tr_sync, "TradeRepublicApi", Offline)
    keyring.set_password(tr_sync.SERVICE, "tr_phone", "+490000000000")
    keyring.set_password(tr_sync.SERVICE, "tr_session", "[]")
    with pytest.raises(requests.ConnectionError):
        tr_sync._restore_session()
    assert tr_sync.has_session()


def test_card_login_prefers_installed_browser_and_downloads_only_without_one(tmp_path, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    from types import SimpleNamespace
    import card_sync

    bundled, downloads = tmp_path / "chromium", []
    monkeypatch.setattr(card_sync.subprocess, "run", lambda cmd, check: (downloads.append(cmd), bundled.touch()))

    def open_with(*installed):
        def launch(headless, channel=None):
            if channel in installed or (channel is None and bundled.exists()):
                return channel or "chromium"
            raise playwright.Error("not found")
        return card_sync._launch(SimpleNamespace(chromium=SimpleNamespace(launch=launch, executable_path=str(bundled))))

    assert open_with("chrome", "msedge") == "chrome" and open_with("msedge") == "msedge" and not downloads
    assert open_with() == "chromium" and len(downloads) == 1
    assert open_with() == "chromium" and len(downloads) == 1  # already downloaded
