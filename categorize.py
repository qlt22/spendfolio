"""Auto-categorization by history, cross-account transfer matching, and keyword rules. First matching rule wins."""
from datetime import date
import re

RULES = {
    "Groceries": "rewe edeka aldi lidl penny netto kaufland alnatura denns bio company getir flink picnic supermarkt",
    "Dining": "restaurant cafe café bistro starbucks mcdonald burger.king subway lieferando wolt uber.eats pizza döner doner kebab sushi bäckerei backerei bakery",
    "Transport": "deutsche.bahn db.vertrieb bvg mvv hvv vgn uber bolt flixbus aral esso shell tankstelle sixt lime deutschlandticket parkhaus",
    "Health": "apotheke pharmacy docmorris arzt zahnarzt klinik krankenhaus physio optiker fielmann",
    "Leisure": "kino cinema theater theatre ticketmaster eventim museum mcfit fitx urban.sports steam playstation nintendo",
    "Subscriptions": "netflix spotify disney amazon.prime icloud youtube google.one openai anthropic dazn audible",
    "Shopping": "amazon zalando ikea h&m zara mediamarkt saturn otto ebay decathlon rossmann dm-drogerie",
    "Housing": "miete rent hausverwaltung wohnung",
    "Utilities": "vattenfall e\\.on stadtwerke telekom vodafone 1&1 strom rundfunk internet",
    "Insurance": "versicherung allianz huk axa ergo krankenkasse barmer aok",
    "Travel": "airbnb booking.com ryanair lufthansa easyjet hotel hostel expedia",
    "Cash": "geldautomat bargeld atm",
    "Fees": "gebühr kontoführung",
    "Education": "universität university tuition udemy coursera semester",
    "Gifts & Donations": "spende donation geschenk",
}
CATEGORIES = sorted([*RULES, "Other"])
INCOME_RULES = {
    "Salary": "gehalt lohn entgelt bezüge salary payroll arbeitgeber",
    "Interest": "zinsen zinsgutschrift zinsertrag interest",
    "Dividends": "dividende dividend ausschüttung distribution ertrag",
    "Cashback": "cashback saveback bonus prämie",
    "Tax Refund": "finanzamt steuererstattung tax.refund",
    "Gifts": "geschenk geburtstag weihnachten gift",
}
INCOME_CATEGORIES = sorted([*INCOME_RULES, "Other Income"])
ALL_CATEGORIES = sorted({*CATEGORIES, *INCOME_CATEGORIES})


def _compile_rules(rules: dict[str, str]) -> list[tuple[str, re.Pattern]]:
    return [(c, re.compile(r"\b(?:" + "|".join(w.replace(".", r"\s") if "\\" not in w else w for w in kw.split()) + ")", re.I)) for c, kw in rules.items()]


_PATTERNS = _compile_rules(RULES)
_INCOME_PATTERNS = _compile_rules(INCOME_RULES)
_INTERNAL_RE = re.compile(
    r"\b(?:exchanged\s+(?:to|from)|(?:to|from)\s+(?:pocket|vault)|transfer\s+(?:to|from)\s+revolut|"
    r"(?:apple|google)\s+pay\s+top-?up|top-?up\s+by|umbuchung|eigenüberweisung|pocketzins|tagesgeldpocket|"
    r"sparplan-?pocket|(?:auf|von)\s+pocket)\b",
    re.I,
)
_CARD_BANK_RE = re.compile(r"\b(?:hanseatic\s*bank|tf\s*bank)\b", re.I)
_OWN_BANK_RE = re.compile(r"\b(?:trade\s*republic|scalable\s*capital|revolut|c24)\b", re.I)
_CARD_PAY_RE = re.compile(r"\b(?:lastschrift|einzug|überweisung|ausgleich|zahlung|repayment|direct\s+debit|sepa|abbuchung|payment)\b", re.I)
_PREFIX = re.compile(r"^(?:paypal\s*\*|pp\s*\*|sumup\s*\*|zettle[_*\s]+|sq\s*\*|crv\*)\s*", re.I)
_TRAILING = re.compile(r"[\s#/\-*]*\d{2,}\s*$")
_WORD = re.compile(r"[^\W\d_]{2,}")


def display_name(name: str) -> str:
    """Strip common payment-processor prefixes and trailing store numbers while keeping readable casing."""
    s = _TRAILING.sub("", _PREFIX.sub("", name.strip()))
    return " ".join(s.split()) or name.strip()


def normalize(name: str) -> str:
    """Strip common payment-processor prefixes and trailing store/reference numbers for merchant matching."""
    s = _PREFIX.sub("", name.strip())
    s = _TRAILING.sub("", s)
    return " ".join(s.casefold().split())


def is_own_name(counterparty: str, own_names: list[str]) -> bool:
    """Match a counterparty against saved own_names: for multi-word names, any combination of >=2 distinct
    name parts matches (e.g. 'Last, First TR' or 'First Last'), avoiding false matches on relatives sharing one surname."""
    cp = (counterparty or "").casefold()
    if not cp:
        return False
    for raw in own_names:
        folded = raw.strip().casefold()
        if not folded:
            continue
        if folded in cp:
            return True
        tokens = list(dict.fromkeys(_WORD.findall(folded)))
        if len(tokens) >= 2 and sum(1 for t in tokens if t in cp) >= 2:
            return True
    return False


def guess(text: str) -> str | None:
    return next((c for c, p in _PATTERNS if p.search(text)), None)


def guess_income(text: str) -> str | None:
    return next((c for c, p in _INCOME_PATTERNS if p.search(text)), None)


def learned_categories(conn, *, income: bool = False) -> dict[str, str]:
    """Map normalized counterparties to the user's most frequently confirmed category (ties broken by most recent)."""
    counts: dict[str, dict[str, tuple[int, int]]] = {}
    cond = "t.amount_cents > 0 AND l.kind IS NULL" if income else "t.amount_cents < 0 AND (l.kind IS NULL OR l.kind = 'reimbursable')"
    rows = conn.execute(
        f"SELECT t.id, t.counterparty, l.category FROM transactions t JOIN labels l ON l.tx_id = t.id "
        f"WHERE l.auto = 0 AND l.category IS NOT NULL AND {cond} AND t.counterparty <> ''"
    ).fetchall()
    for tx_id, cp, cat in rows:
        key = normalize(cp)
        if not key:
            continue
        bucket = counts.setdefault(key, {})
        c, last = bucket.get(cat, (0, 0))
        bucket[cat] = (c + 1, max(last, tx_id))
    return {key: max(cats.items(), key=lambda kv: kv[1])[0] for key, cats in counts.items()}


def match_transfers(conn) -> int:
    """Pair opposite-sign unlabeled transactions across different accounts within ±4 days (exact for EUR, ±1.5% across currencies)."""
    rows = conn.execute(
        "SELECT t.id, t.account_id, a.type acct_type, t.date, t.currency, COALESCE(t.eur_cents, t.amount_cents) eur "
        "FROM transactions t JOIN accounts a ON a.id = t.account_id LEFT JOIN labels l ON l.tx_id = t.id "
        "WHERE (l.tx_id IS NULL OR (l.auto = 1 AND l.kind IS NULL)) AND COALESCE(t.eur_cents, t.amount_cents) <> 0 "
        "ORDER BY t.date, t.id"
    ).fetchall()
    outs = [r for r in rows if r["eur"] < 0]
    ins = [r for r in rows if r["eur"] > 0]
    used_in: set[int] = set()
    pairs: list[tuple[int, str]] = []
    for o in outs:
        od = date.fromisoformat(o["date"])
        best, best_score = None, None
        for i in ins:
            if i["id"] in used_in or i["account_id"] == o["account_id"]:
                continue
            days = abs((date.fromisoformat(i["date"]) - od).days)
            if days > 4:
                continue
            tol = 0 if o["currency"] == i["currency"] == "EUR" else max(2, int(abs(o["eur"]) * 0.015))
            diff = abs(o["eur"] + i["eur"])
            if diff <= tol:
                score = (days, diff)
                if best_score is None or score < best_score:
                    best, best_score = i, score
        if best is not None:
            used_in.add(best["id"])
            kind = "card_payment" if "credit_card" in (o["acct_type"], best["acct_type"]) else "internal_transfer"
            pairs += [(o["id"], kind), (best["id"], kind)]
    if not pairs:
        return 0
    return conn.executemany(
        "INSERT INTO labels (tx_id, kind, category, auto) VALUES (?, ?, NULL, 1) "
        "ON CONFLICT (tx_id) DO UPDATE SET kind = excluded.kind, category = NULL, auto = 1",
        pairs,
    ).rowcount


def match_refunds(conn) -> int:
    """Flag incoming transactions from a merchant paid in the 90 days before (purchase >= inflow) as probable refunds.
    A refund of a reimbursable purchase is a repayment instead, so it never lowers my own spending."""
    outflows: dict[str, list] = {}
    for r in conn.execute(
        "SELECT t.counterparty, t.date, -COALESCE(t.eur_cents, t.amount_cents) eur, l.kind, l.category "
        "FROM transactions t LEFT JOIN labels l ON l.tx_id = t.id "
        "WHERE t.amount_cents < 0 AND t.counterparty <> '' AND (l.kind IS NULL OR l.kind = 'reimbursable') ORDER BY t.date DESC, t.id DESC"
    ):
        outflows.setdefault(normalize(r["counterparty"]), []).append(r)
    refunds = []
    for tx_id, cp, purpose, day, eur in conn.execute(
        "SELECT t.id, t.counterparty, t.purpose, t.date, COALESCE(t.eur_cents, t.amount_cents) "
        "FROM transactions t LEFT JOIN labels l ON l.tx_id = t.id WHERE t.amount_cents > 0 AND t.counterparty <> '' AND l.tx_id IS NULL"
    ):
        if guess_income(f"{cp} {purpose}"):
            continue
        age = lambda o: (date.fromisoformat(day) - date.fromisoformat(o["date"])).days
        cands = [o for o in outflows.get(normalize(cp), []) if o["eur"] >= eur and 0 <= age(o) <= 90]
        if cands:
            o = next((o for o in cands if o["eur"] == eur), cands[0])  # the exact amount, else the latest purchase
            refunds.append((tx_id, "reimbursement", None) if o["kind"] else (tx_id, "refund", o["category"]))
    return conn.executemany("INSERT INTO labels (tx_id, kind, category, auto) VALUES (?, ?, ?, 1)", refunds).rowcount if refunds else 0


def autolabel(conn) -> int:
    """Auto-label unlabeled transactions: 0€ card verifications -> verification (auto=0), own names -> internal transfer,
    cross-account opposite pairs & internal/card heuristics -> transfer / card_payment / refund,
    other expenses & income -> learned confirmed category or keyword rule."""
    # 1. Zero-amount card checks / authorizations: never affect totals, so confirm automatically (auto = 0)
    n = conn.execute(
        "INSERT INTO labels (tx_id, kind, category, auto) "
        "SELECT t.id, 'verification', NULL, 0 FROM transactions t LEFT JOIN labels l ON l.tx_id = t.id "
        "WHERE t.amount_cents = 0 AND (l.tx_id IS NULL OR (l.auto = 1 AND l.kind IS NULL)) "
        "ON CONFLICT (tx_id) DO UPDATE SET kind = 'verification', category = NULL, auto = 0"
    ).rowcount

    # 2. Own-name transfers (Unicode case-insensitive; any >=2 parts of a multi-word own name match)
    names = [r[0] for r in conn.execute("SELECT name FROM own_names").fetchall() if r[0].strip()]
    if names:
        transfer_ids = [
            (tx_id,) for tx_id, cp in conn.execute(
                "SELECT t.id, t.counterparty FROM transactions t LEFT JOIN labels l ON l.tx_id = t.id "
                "WHERE t.amount_cents <> 0 AND (l.tx_id IS NULL OR (l.auto = 1 AND l.kind IS NULL))"
            ).fetchall()
            if is_own_name(cp, names)
        ]
        if transfer_ids:
            n += conn.executemany(
                "INSERT INTO labels (tx_id, kind, auto) VALUES (?, 'internal_transfer', 1) "
                "ON CONFLICT (tx_id) DO UPDATE SET kind = 'internal_transfer', category = NULL, auto = 1",
                transfer_ids,
            ).rowcount

    # 3. Cross-account opposite-sign transfer & credit card bill pairs
    n += match_transfers(conn)

    # 4. Unmatched pocket/FX transfers, money to or from my other banks & card bills
    heur: list[tuple[int, str]] = []
    for tx_id, acct, acct_type, amt, cp, purpose in conn.execute(
        "SELECT t.id, a.name, a.type, t.amount_cents, t.counterparty, t.purpose "
        "FROM transactions t JOIN accounts a ON a.id = t.account_id LEFT JOIN labels l ON l.tx_id = t.id "
        "WHERE t.amount_cents <> 0 AND (l.tx_id IS NULL OR (l.auto = 1 AND l.kind IS NULL))"
    ).fetchall():
        text = f"{cp} {purpose}"
        if guess_income(text):
            continue
        if acct_type == "credit_card" and amt > 0 and _CARD_PAY_RE.search(text):
            heur.append((tx_id, "card_payment"))
        elif _CARD_BANK_RE.search(cp) and not _CARD_BANK_RE.search(acct):
            heur.append((tx_id, "card_payment"))
        elif _INTERNAL_RE.search(text) or ((m := _OWN_BANK_RE.search(cp)) and m[0].casefold() not in acct.casefold()):
            heur.append((tx_id, "internal_transfer"))
    if heur:
        n += conn.executemany(
            "INSERT INTO labels (tx_id, kind, category, auto) VALUES (?, ?, NULL, 1) "
            "ON CONFLICT (tx_id) DO UPDATE SET kind = excluded.kind, category = NULL, auto = 1",
            heur,
        ).rowcount

    # 5. Outgoing expenses: confirmed merchant history first, then keyword rules
    learned_spend = learned_categories(conn, income=False)
    for tx_id, cp, purpose in conn.execute(
        "SELECT id, counterparty, purpose FROM transactions WHERE amount_cents < 0 AND id NOT IN (SELECT tx_id FROM labels)"
    ).fetchall():
        cat = learned_spend.get(normalize(cp)) or guess(f"{cp} {purpose}")
        if cat:
            conn.execute("INSERT INTO labels (tx_id, category, auto) VALUES (?, ?, 1)", (tx_id, cat))
            n += 1

    # 6. Probable merchant refunds: after expenses, so they inherit the purchase's category
    n += match_refunds(conn)

    # 7. Incoming income: confirmed income source history first, then income keyword rules
    learned_inc = learned_categories(conn, income=True)
    for tx_id, cp, purpose in conn.execute(
        "SELECT id, counterparty, purpose FROM transactions WHERE amount_cents > 0 AND id NOT IN (SELECT tx_id FROM labels)"
    ).fetchall():
        cat = learned_inc.get(normalize(cp)) or guess_income(f"{cp} {purpose}")
        if cat:
            conn.execute("INSERT INTO labels (tx_id, category, auto) VALUES (?, ?, 1)", (tx_id, cat))
            n += 1
    conn.commit()
    return n


if __name__ == "__main__":  # `python categorize.py "First Last"` registers one of my own names, then re-runs auto-labeling
    import sys

    import db
    c = db.connect()
    for name in sys.argv[1:]:
        c.execute("INSERT OR IGNORE INTO own_names (name) VALUES (?)", (name.strip(),))
    print(f"{autolabel(c)} transactions auto-labeled")  # count only
