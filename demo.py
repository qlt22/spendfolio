"""Try the UI with invented data, no bank account needed. Run: python demo.py  ->  http://127.0.0.1:5001
Uses a temporary database and an in-memory keyring, so it never touches real accounts or credentials."""
from datetime import date, timedelta
import os
from pathlib import Path
import random
import tempfile

import keyring
from keyring.backend import KeyringBackend


class MemoryKeyring(KeyringBackend):
    priority = 1

    def __init__(self):
        super().__init__()
        self.data = {}

    def get_password(self, service, name):
        return self.data.get((service, name))

    def set_password(self, service, name, value):
        self.data[service, name] = value

    def delete_password(self, service, name):
        self.data.pop((service, name), None)


keyring.set_keyring(MemoryKeyring())
tmp = tempfile.TemporaryDirectory()
os.environ["SPENDFOLIO_DB"] = str(Path(tmp.name) / "demo.db")

import app  # noqa: E402  (the database path and keyring must be set first)
import db  # noqa: E402
import scalable_sync  # noqa: E402
import sync_common  # noqa: E402

scalable_sync.is_installed = lambda: False  # never sync a real `sc` login into the demo

SHOPS = [  # (merchant, from, to, purchases per month)
    ("REWE Markt 1042", 12, 68, 6), ("Lidl", 8, 45, 4), ("Bäckerei Sonnenkorn", 3, 11, 6), ("Café Morgenrot", 4, 16, 4),
    ("Lieferando", 18, 36, 2), ("Restaurant Olive", 24, 62, 1), ("Aral Tankstelle", 45, 72, 1), ("Zalando", 30, 110, 1),
    ("Rossmann", 7, 28, 2), ("Kino am Markt", 11, 24, 1), ("Apotheke am Park", 6, 30, 1),
]
MONTHLY = [(1, "Hausverwaltung Beispiel", "Miete", -890), (2, "Stadtwerke", "Strom", -64), (3, "Deutschlandticket", "", -63),
           (5, "Spotify", "", -11.99), (5, "Netflix", "", -13.99), (8, "Muster Versicherung", "Haftpflicht", -9.5), (27, "Beispiel GmbH", "Gehalt", 3150)]


def seed(c):
    rnd, today = random.Random(7), date.today()
    giro = sync_common.upsert_account(c, "Girokonto", "checking", balance_cents=4_218_40)
    card = sync_common.upsert_account(c, "Credit Card", "credit_card", balance_cents=-386_15)
    sync_common.upsert_account(c, "Savings", "savings", balance_cents=9_500_00)
    broker = sync_common.upsert_account(c, "Broker", "broker", balance_cents=742_10)
    broker2 = sync_common.upsert_account(c, "Second Broker", "broker", balance_cents=55_00)
    rows = {giro: [], card: []}

    def add(acct, day, who, euros, purpose=""):
        if day <= today:
            rows[acct].append({"dedupe_key": str(len(rows[acct])), "date": day.isoformat(), "counterparty": who, "purpose": purpose,
                               "amount_cents": sync_common.cents(euros)})

    first = today.replace(day=1)
    for _ in range(14):
        for day, who, purpose, euros in MONTHLY:
            add(giro, first.replace(day=day), who, euros, purpose)
        for who, lo, hi, n in SHOPS:
            for _ in range(n):
                add(rnd.choice([giro, card]), first.replace(day=rnd.randint(1, 28)), who, -round(rnd.uniform(lo, hi), 2))
        bill = round(rnd.uniform(280, 460), 2)
        add(giro, first.replace(day=20), "Credit Card", -bill, "Kartenabrechnung")
        add(card, first.replace(day=21), "Payment received", bill)
        first = (first - timedelta(days=1)).replace(day=1)
    recent = today - timedelta(days=3)
    add(card, recent, "IKEA", -240, "Shelves for the shared flat")
    add(giro, recent + timedelta(days=1), "Sam Example", 80, "Shelves, first part")
    for acct, items in rows.items():
        sync_common.store_transactions(c, acct, items)
    tx = "(SELECT id FROM transactions WHERE counterparty = ?)"
    c.execute(f"UPDATE labels SET kind = 'reimbursable', my_share_cents = 8000, auto = 0 WHERE tx_id = {tx}", ("IKEA",))
    c.execute(f"INSERT INTO labels (tx_id, kind) VALUES ({tx}, 'reimbursement')", ("Sam Example",))
    c.execute("UPDATE labels SET auto = 0 WHERE tx_id IN (SELECT id FROM transactions WHERE date < ?)", ((today - timedelta(days=6)).isoformat(),))

    funds = [("IE0000000001", "Example World ETF", 92.4, 118.30, 96.10), ("IE0000000002", "Example Small Cap ETF", 41, 71.85, 66.20), ("DE0000000003", "Example AG", 12, 154.20, 171.00)]
    holding = lambda isin, name, qty, price, cost: {"isin": isin, "name": name, "qty": qty, "price_cents": sync_common.cents(price),
                                                    "value_cents": sync_common.cents(price * qty), "cost_cents": sync_common.cents(cost * qty)}
    sync_common.store_holdings(c, broker, [holding(*f) for f in funds])
    sync_common.store_holdings(c, broker2, [holding("IE0000000001", "Example World ETF", 18, 118.30, 109.40)])
    for s in c.execute("SELECT * FROM snapshots").fetchall():  # a believable history for the net worth chart
        for ago in range(7, 181, 7):
            trend = 1 - ago / 620 + rnd.uniform(-.012, .012)
            c.execute("INSERT INTO snapshots VALUES (?, ?, ?, ?)", ((today - timedelta(days=ago)).isoformat(), s["account_id"],
                      int(s["cash_cents"] * trend), int(s["invested_cents"] * trend)))
    c.commit()


if __name__ == "__main__":
    with tmp:
        conn = db.connect()
        seed(conn)
        conn.close()
        print("Demo with invented data: http://127.0.0.1:5001")
        app.app.run("127.0.0.1", 5001)
