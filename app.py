"""Local web UI. Run: python app.py  ->  https://127.0.0.1:5000 (localhost only, no request logs)."""
import logging
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import ipaddress
from itertools import accumulate, count
from math import ceil
from pathlib import Path
import threading
import time
from urllib.parse import parse_qs, urlencode, urlparse

from flask import Flask, abort, g, redirect, render_template, request

import card_sync
import categorize
import db
import enable_banking
import scalable_sync
import tr_sync

KINDS = {"reimbursable": "Reimbursable", "refund": "Refund", "reimbursement": "Repayment",
         "internal_transfer": "Transfer", "card_payment": "Card bill", "investment": "Investment",
         "verification": "Card check"}
EXCLUDED_KINDS = {"reimbursement", "internal_transfer", "card_payment", "investment", "verification"}
ACCT_TYPES = {"checking": "Checking", "savings": "Savings", "broker": "Broker", "credit_card": "Credit card"}
PAGE = 200
FROM = ("FROM transactions t JOIN accounts ac ON ac.id = t.account_id JOIN counted c ON c.id = t.id "
        "LEFT JOIN labels l ON l.tx_id = t.id WHERE ")
ROW = "SELECT t.*, ac.name acct, l.kind, l.category, l.my_share_cents, l.auto, c.spend_cents, c.income_cents " + FROM

app = Flask(__name__)
app.config["TRUSTED_HOSTS"] = ["127.0.0.1", "localhost"]  # rejects DNS-rebinding requests
logging.getLogger("werkzeug").setLevel(logging.ERROR)  # request logs would contain search terms
_oauth_states: set[str] = set()  # in-memory CSRF state tokens for Enable Banking OAuth redirects
_sync_lock = threading.Lock()
_state_lock = threading.Lock()
_sync_state = {"running": False, "card": None, "last_at": 0.0, "summary": "", "error": "", "needs_login": [], "sc_url": "", "sc_code": ""}
AUTO_SYNC_INTERVAL = 6 * 3600  # auto-sync unattended connectors at most once every 6 hours on open
_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; "
    "base-uri 'self'; frame-ancestors 'none'"
)


def _get_sync_state() -> dict:
    with _state_lock:
        return {**_sync_state, "needs_login": list(_sync_state["needs_login"])}


def _set_sync_state(**updates) -> dict:
    with _state_lock:
        _sync_state.update(updates)
        return {**_sync_state, "needs_login": list(_sync_state["needs_login"])}


def _safe_err(prefix: str, exc: Exception) -> str:
    return f"{prefix} ({type(exc).__name__})."


def conn():
    if "db" not in g:
        g.db = db.connect()
    return g.db


@app.teardown_appcontext
def close(_):
    if d := g.pop("db", None):
        d.close()


@app.before_request
def same_origin_only():  # any website open in the browser can POST to localhost; only accept our own pages
    if request.method != "POST":
        return
    origin = request.headers.get("Origin")
    if origin == request.host_url.rstrip("/"):
        return
    if (not origin or origin == "null") and request.headers.get("Sec-Fetch-Site") == "same-origin":
        return
    abort(403)


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Content-Security-Policy", _CSP)
    return resp


def unchecked():
    return conn().execute("SELECT COUNT(*) FROM labels WHERE auto = 1").fetchone()[0]


def expiring_consents() -> int:
    today = date.today()
    n = 0
    for (exp,) in conn().execute("SELECT consent_expires_at FROM accounts WHERE consent_expires_at IS NOT NULL"):
        try:
            if (date.fromisoformat(exp[:10]) - today).days <= 14:
                n += 1
        except ValueError:
            pass
    return n


def has_unattended_sources() -> bool:
    return enable_banking.is_configured() or scalable_sync.is_installed() or tr_sync.has_session()


def _run_unattended_sync_locked() -> dict:
    """Body of unattended sync; caller MUST already hold `_sync_lock` and have set `running = True`."""
    parts, errors, needs = [], [], []
    c = None
    try:
        c = db.connect()
        if enable_banking.is_configured():
            res = enable_banking.sync_all(c)
            if res["accounts"] or res["new"]:
                parts.append(f"PSD2 ({res['accounts']} accts): {res['new']} new")
            errors.extend(res["errors"])
        if scalable_sync.is_installed():
            if scalable_sync.is_logged_in():
                try:
                    res = scalable_sync.sync(c)
                    parts.append(f"Scalable: {res['new']} new, {res['holdings']} holdings")
                except Exception as e:
                    errors.append(f"Scalable: {type(e).__name__}")
            else:
                needs.append("Scalable Capital")
        if tr_sync.has_session():
            try:
                res = tr_sync.sync_saved_session(c)
                if res is None:
                    needs.append("Trade Republic")
                else:
                    parts.append(f"Trade Republic: {res['new']} new, {res['holdings']} holdings")
            except Exception as e:
                errors.append(f"Trade Republic: {type(e).__name__}")
        if parts:
            summary = " · ".join(parts)
        elif needs:
            summary = f"Needs login: {', '.join(needs)}"
        else:
            summary = "All accounts up to date"
        _set_sync_state(needs_login=needs, summary=summary, error="; ".join(errors), last_at=time.time())
    finally:
        if c is not None:
            c.close()
        state = _set_sync_state(running=False)
        _sync_lock.release()
    return state


def start_unattended_sync_async() -> bool:
    """Start unattended sync in a background thread with `running = True` set synchronously (no race condition)."""
    if not _sync_lock.acquire(blocking=False):
        return False
    _set_sync_state(running=True, card=None, error="", summary="", needs_login=[])
    threading.Thread(target=_run_unattended_sync_locked, daemon=True).start()
    return True


def run_unattended_sync() -> dict:
    """Synchronously run unattended sync for all configured connectors. Thread-safe."""
    if not _sync_lock.acquire(blocking=False):
        return _get_sync_state()
    _set_sync_state(running=True, card=None, error="", summary="", needs_login=[])
    return _run_unattended_sync_locked()


@app.before_request
def maybe_auto_sync():
    if app.testing or request.method != "GET" or request.path in ("/sync-status", "/callback") or request.path.startswith("/static/"):
        return
    state = _get_sync_state()
    if state["running"] or not has_unattended_sources():
        return
    if time.time() - state["last_at"] >= AUTO_SYNC_INTERVAL:
        start_unattended_sync_async()


@app.context_processor
def shared():
    return {
        "unchecked": unchecked(),
        "kinds": KINDS,
        "expiring": expiring_consents(),
        "sync_running": _get_sync_state()["running"],
        "can_sync": has_unattended_sources(),
    }


@app.template_filter("eur")
def eur(cents):
    s = f"{abs(cents) / 100:,.2f}".translate(str.maketrans(",.", ".,"))
    return f"{'−' if cents < 0 else ''}{s} €"


@app.template_filter("money_cur")
def money_cur(cents, currency="EUR"):
    cur = (currency or "EUR").upper()
    if cur == "EUR":
        return eur(cents)
    s = f"{abs(cents) / 100:,.2f}".translate(str.maketrans(",.", ".,"))
    return f"{'−' if cents < 0 else ''}{s} {cur}"


@app.template_filter("eur0")
def eur0(cents):
    whole = abs(cents) // 100
    sign = "−" if cents < 0 and whole > 0 else ""
    return f"{sign}{whole:,} €".replace(",", ".")


@app.template_filter("day")
def day_label(iso):
    return date.fromisoformat(iso).strftime("%d %b")


@app.template_filter("daylong")
def day_long(iso):
    d, today = date.fromisoformat(iso), date.today()
    return {0: "Today", 1: "Yesterday"}.get((today - d).days, d.strftime("%A, %d %B" + (" %Y" if d.year != today.year else "")))


def shift(month, n):
    y, m = divmod(int(month[:4]) * 12 + int(month[5:7]) - 1 + n, 12)
    return f"{y:04d}-{m + 1:02d}"


def scale(top):
    """A clean y-axis for values up to top: (axis maximum, tick values), at most 4 steps."""
    step = next(s for e in count(2) for s in (10 ** e, 2 * 10 ** e, 5 * 10 ** e) if s * 4 >= top)
    end = ceil(top / step) * step
    return end, list(range(0, end + 1, step))


def month_chart(q, m):
    """Cumulative spending of a month against the month before."""
    first, today, prev = date.fromisoformat(m + "-01"), date.today(), shift(m, -1)
    dim = monthrange(first.year, first.month)[1]
    running = m == today.strftime("%Y-%m")
    day = today.day if running else dim

    def cumulative(mm, n):
        daily = dict(q("SELECT CAST(substr(date, 9, 2) AS INT), SUM(spend_cents) FROM counted WHERE month = ? GROUP BY 1", (mm,)).fetchall())
        return list(accumulate(daily.get(d, 0) for d in range(1, n + 1)))

    cur = cumulative(m, day)
    has_prev = q("SELECT 1 FROM counted WHERE month = ? LIMIT 1", (prev,)).fetchone()
    last = cumulative(prev, monthrange(int(prev[:4]), int(prev[5:]))[1])[:dim] if has_prev else []
    top, ticks = scale(max(cur + last + [1]))
    x = lambda i: (i + .5) * 100 / dim
    y = lambda v: 100 * max(v, 0) / top

    def curve(vals):  # monotone cubic: smooth, passes through every value and never overshoots
        p = [(x(i), 100 - y(v)) for i, v in enumerate(vals)]
        if len(p) < 2:
            return "".join(f"M{a:.2f},{b:.2f}" for a, b in p)
        h = (p[1][0] - p[0][0]) / 3
        d = [(b[1] - a[1]) / (b[0] - a[0]) for a, b in zip(p, p[1:])]
        m = [d[0]] + [2 * s * t / (s + t) if s * t > 0 else 0 for s, t in zip(d, d[1:])] + [d[-1]]
        return f"M{p[0][0]:.2f},{p[0][1]:.2f}" + "".join(f"C{a + h:.2f},{b + m[i] * h:.2f} {c - h:.2f},{e - m[i + 1] * h:.2f} {c:.2f},{e:.2f}" for i, ((a, b), (c, e)) in enumerate(zip(p, p[1:])))

    points = []
    for i in range(dim):
        a, b = cur[i] if i < day else None, last[i] if i < len(last) else None
        tip = [f"{i + 1} {first:%b}"] + ([f"This month: {eur(a)}"] if a is not None else []) + ([f"Last month: {eur(b)}"] if b is not None else [])
        points.append({"label": i + 1, "x": x(i), "y": None if a is None else y(a), "a": a, "b": b, "tip": "\n".join(tip),
                       "tick": i == 0 or i == dim - 1 or (i % 7 == 0 and i < dim - 4)})
    spent = cur[-1]
    return {"points": points, "cur": curve(cur), "area": f"{curve(cur)}V100H{x(0):.2f}Z", "last": curve(last), "end": (x(day - 1), y(spent)),
            "top": top, "ticks": ticks, "heads": ("Day", "This month", "Last month"),
            "running": running, "day": day, "dim": dim, "same": last[min(day, len(last)) - 1] if last else None,
            "projected": spent * dim // day if running else None, "per_day": spent // day}


def saved_pct(income, spent):
    """Savings rate: the share of income not spent, or None without income."""
    return f"{round(100 * (income - spent) / income)}%".replace("-", "−") if income > 0 else None


def year_chart(q, year):
    """Spending and income per calendar month of a year."""
    data = {r["month"]: r for r in q("SELECT month, SUM(spend_cents) spend, SUM(income_cents) income FROM counted WHERE year = ? GROUP BY month", (year,)).fetchall()}
    top, ticks = scale(max([max(r["spend"], r["income"]) for r in data.values()] + [1]))
    points = []
    for i in range(1, 13):
        m, r = f"{year}-{i:02d}", data.get(f"{year}-{i:02d}")
        name = date(int(year), i, 1).strftime("%b")
        hs, hi = (100 * max(r["spend"], 0) / top, 100 * max(r["income"], 0) / top) if r else (0, 0)
        net = r["income"] - r["spend"] if r else None
        saved = saved_pct(r["income"], r["spend"]) if r else None
        tip = f"{name} {year}\nSpent: {eur(r['spend'])}\nIncome: {eur(r['income'])}\nNet: {eur(net)}" + (f"\nSaved: {saved}" if saved else "") if r else ""
        points.append({"label": name, "month": m if r else None, "now": m == max(data, default=""), "h": max(hs, hi), "hs": hs, "hi": hi,
                       "a": r["spend"] if r else None, "b": r["income"] if r else None, "net": net, "saved": saved, "tip": tip})
    return {"points": points, "top": top, "ticks": ticks, "heads": ("Month", "Spending", "Income", "Net", "Saved"), "active": len(data)}


def reimbursable_balance(q) -> tuple[int, bool]:
    """All-time net reimbursable balance owed to you (EUR cents) and whether any reimbursable/repayment rows exist."""
    owed, n = q(
        "SELECT COALESCE(SUM(CASE "
        "WHEN l.kind = 'reimbursable' THEN -COALESCE(t.eur_cents, t.amount_cents) - COALESCE(l.my_share_cents, 0) "
        "WHEN l.kind = 'reimbursement' THEN -COALESCE(t.eur_cents, t.amount_cents) "
        "ELSE 0 END), 0), COUNT(*) "
        "FROM transactions t JOIN labels l ON l.tx_id = t.id "
        "WHERE l.kind IN ('reimbursable', 'reimbursement')"
    ).fetchone()
    return int(owed), n > 0


def top_merchants(q, col: str, val: str, limit: int = 6, flow: str = "spend") -> list[dict]:
    """Group spending (or income) by normalized counterparty while keeping the cleanest readable display name."""
    groups: dict[str, dict] = {}
    for cp, spend in q(
        f"SELECT t.counterparty, c.{flow}_cents FROM counted c JOIN transactions t ON t.id = c.id WHERE c.{col} = ? AND c.{flow}_cents <> 0",
        (val,),
    ).fetchall():
        key = categorize.normalize(cp) or cp.strip().casefold()
        g = groups.setdefault(key, {"cents": 0, "n": 0, "names": {}})
        g["cents"] += spend
        if spend > 0:
            g["n"] += 1
        disp = categorize.display_name(cp)
        g["names"][disp] = g["names"].get(disp, 0) + 1
    out = []
    for g in groups.values():
        if g["cents"] > 0:
            best_name = max(g["names"].items(), key=lambda kv: (kv[1], -len(kv[0])))[0]
            out.append({"name": best_name, "cents": g["cents"], "n": g["n"]})
    out.sort(key=lambda r: r["cents"], reverse=True)
    return out[:limit]


@app.route("/")
def overview():
    q = conn().execute
    lo, hi = q("SELECT MIN(month), MAX(month) FROM counted").fetchone()
    hi = hi or date.today().strftime("%Y-%m")
    lo = lo or hi
    year, month = request.args.get("year"), request.args.get("month")
    if not year and not month:
        month = hi
    try:
        start = date.fromisoformat(f"{month}-01" if month else f"{year}-01-01")
    except ValueError:
        abort(400)
    if month:
        col, val, title = "month", month, start.strftime("%B %Y")
        prev, nxt = month > lo and f"month={shift(month, -1)}", month < hi and f"month={shift(month, 1)}"
        chart = month_chart(q, month)
    else:
        col, val, title = "year", year, year
        prev, nxt = year > lo[:4] and f"year={int(year) - 1}", year < hi[:4] and f"year={int(year) + 1}"
        chart = year_chart(q, year)
    spent, income = q(f"SELECT COALESCE(SUM(spend_cents), 0), COALESCE(SUM(income_cents), 0) FROM counted WHERE {col} = ?", (val,)).fetchone()
    flow = "income" if request.args.get("flow") == "income" else "spend"
    by_cat = q(f"SELECT category name, SUM({flow}_cents) cents FROM counted WHERE {col} = ? GROUP BY category HAVING cents <> 0 ORDER BY cents DESC", (val,)).fetchall()
    by_acct = q(f"SELECT a.id id, a.name name, SUM({flow}_cents) cents FROM counted c JOIN accounts a ON a.id = c.account_id WHERE {col} = ? GROUP BY a.id HAVING cents <> 0 ORDER BY cents DESC", (val,)).fetchall()
    reimb_owed, reimb_has = reimbursable_balance(q)
    return render_template(
        "overview.html", title=title, month=month, year=val[:4], col=col, val=val, prev=prev, nxt=nxt, chart=chart, spent=spent, income=income, saved=saved_pct(income, spent),
        month_link=month or min(f"{year}-12", hi), by_cat=by_cat, by_acct=by_acct,
        flow=flow, total=income if flow == "income" else spent, merchants=top_merchants(q, col, val, flow=flow),
        biggest=q(f"SELECT t.id, t.date, t.counterparty name, c.{flow}_cents cents FROM counted c JOIN transactions t ON t.id = c.id WHERE c.{col} = ? AND c.{flow}_cents > 0 ORDER BY cents DESC LIMIT 6", (val,)).fetchall(),
        reimb_owed=reimb_owed, reimb_has=reimb_has)


def tx_filter(a):
    where, params = ["1"], []
    for col, key in (("t.account_id", "account"), ("c.year", "year"), ("c.month", "month")):
        if a.get(key):
            where.append(f"{col} = ?")
            params.append(a[key])
    flow = a.get("flow")
    if flow == "spend":
        where.append("c.spend_cents <> 0")
    elif flow == "income":
        where.append("c.income_cents > 0")
    if a.get("category") == "Uncategorized":
        where.append("c.category = 'Uncategorized' AND (c.spend_cents <> 0 OR c.income_cents > 0)")
    elif a.get("category"):
        where.append("c.category = ?")
        params.append(a["category"])
    if a.get("kind") == "none":
        where.append("l.kind IS NULL")
    elif a.get("kind") == "reimb_all":
        where.append("l.kind IN ('reimbursable', 'reimbursement')")
    elif a.get("kind"):
        where.append("l.kind = ?")
        params.append(a["kind"])
    if a.get("review"):
        where.append("l.auto = 1")
    if a.get("q"):
        where.append("(instr(fold(t.counterparty), ?) > 0 OR instr(fold(t.purpose), ?) > 0)")
        params += [a["q"].casefold()] * 2
    return " AND ".join(where), params


@app.route("/transactions")
def transactions():
    a = request.args
    sql, params = tx_filter(a)
    page = max(a.get("page", 1, type=int), 1)
    sort = a.get("sort", "")
    order = "ABS(COALESCE(t.eur_cents, t.amount_cents)) DESC, t.date DESC, t.id DESC" if sort == "amount" else "t.date DESC, t.id DESC"
    q = conn().execute
    rows = q(ROW + sql + f" ORDER BY {order} LIMIT ? OFFSET ?", (*params, PAGE, (page - 1) * PAGE)).fetchall()
    total, sum_spend, sum_income = q("SELECT COUNT(*), COALESCE(SUM(c.spend_cents), 0), COALESCE(SUM(c.income_cents), 0) " + FROM + sql, params).fetchone()
    reimb_owed, reimb_has = reimbursable_balance(q)
    tabs = {k: v for k, v in a.items() if k not in ("page", "review") and (k, v) != ("category", "Uncategorized")}
    spend_cats = sorted({
        *categorize.CATEGORIES,
        *(r[0] for r in q("SELECT DISTINCT l.category FROM labels l JOIN transactions t ON t.id = l.tx_id WHERE l.category IS NOT NULL AND (t.amount_cents < 0 OR l.kind = 'refund')")),
    })
    income_cats = sorted({
        *categorize.INCOME_CATEGORIES,
        *(r[0] for r in q("SELECT DISTINCT l.category FROM labels l JOIN transactions t ON t.id = l.tx_id WHERE l.category IS NOT NULL AND t.amount_cents > 0 AND l.kind IS NULL")),
    })
    return render_template(
        "transactions.html", rows=rows, days=(sort != "amount"), page=page, args={k: v for k, v in a.items() if k != "page"}, tabs=tabs,
        total=total, sum_spend=sum_spend, sum_income=sum_income, size=PAGE,
        reimb_owed=reimb_owed, reimb_has=reimb_has,
        accounts=q("SELECT id, name FROM accounts").fetchall(), months=q("SELECT DISTINCT month FROM counted ORDER BY month DESC").fetchall(),
        spend_categories=spend_cats, income_categories=income_cats, categories=sorted({*spend_cats, *income_cats}))


def snapshot(ids):
    """The current labels of these transactions, so a change can be undone exactly."""
    have = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        marks = ",".join("?" * len(chunk))
        for r in conn().execute(f"SELECT tx_id, kind, category, my_share_cents, auto FROM labels WHERE tx_id IN ({marks})", chunk):
            have[r["tx_id"]] = dict(r)
    return [have.get(i, {"tx_id": i}) for i in ids]


def saved(ids, undo=None):
    """What the page needs after a change: the re-rendered rows, the review count and how to undo it."""
    reimb_owed, reimb_has = reimbursable_balance(conn().execute)
    if len(ids) > PAGE:
        return {"rows": "", "reload": True, "unchecked": unchecked(), "also": len(ids) - 1, "undo": undo, "reimb_owed": reimb_owed, "reimb_has": reimb_has}
    marks = ",".join("?" * len(ids))
    rows = conn().execute(ROW + f"t.id IN ({marks})", ids).fetchall() if ids else []
    return {"rows": render_template("_rows.html", rows=rows), "unchecked": unchecked(), "also": max(len(ids) - 1, 0), "undo": undo, "reimb_owed": reimb_owed, "reimb_has": reimb_has}


def parse_share(text, amount_cents):
    """Euros as typed (12,50 or 1.234,56 or 12.50) to cents; rejects anything outside 0..amount."""
    s = text.strip().replace("€", "").strip()
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        d = Decimal(s)
    except InvalidOperation:
        abort(400)
    if not d.is_finite() or d.as_tuple().exponent < -2 or not 0 <= d * 100 <= abs(amount_cents):
        abort(400)
    return int(d * 100)


def canonical_category(c, name: str | None) -> str | None:
    """Match an existing category case-insensitively so typos like 'leisure' never duplicate 'Leisure'."""
    if not name:
        return None
    existing = [*categorize.ALL_CATEGORIES, *(r[0] for r in c.execute("SELECT DISTINCT category FROM labels WHERE category IS NOT NULL"))]
    by_fold = {cat.casefold(): cat for cat in reversed(existing)}
    return by_fold.get(name.casefold(), name)


@app.post("/label/<int:tx_id>")
def label(tx_id):
    """Change only the fields that were sent, so quick successive edits never undo each other."""
    c, f = conn(), request.form
    tx = c.execute("SELECT t.account_id, t.counterparty, t.amount_cents, COALESCE(t.eur_cents, t.amount_cents) eur_cents, "
                   "l.kind, l.category, l.my_share_cents "
                   "FROM transactions t LEFT JOIN labels l ON l.tx_id = t.id WHERE t.id = ?", (tx_id,)).fetchone()
    if not tx:
        abort(404)
    kind = (f["kind"] or None) if "kind" in f else tx["kind"]
    if kind and kind not in KINDS:
        abort(400)
    cat = canonical_category(c, f["category"].strip() or None) if "category" in f else tx["category"]
    share = tx["my_share_cents"]
    if "share" in f:
        share = parse_share(f["share"], tx["eur_cents"]) if f["share"].strip() else None
    if kind != "reimbursable":
        share = None
    if kind in EXCLUDED_KINDS or tx["amount_cents"] == 0:
        cat = None  # categories only apply to counted spending, refunds, and counted income
    elif "kind" in f and "category" not in f and tx["amount_cents"] > 0 and kind != tx["kind"]:
        cat = None  # switching incoming tx between income and refund resets incompatible category
    ids = [tx_id]
    propagate_out = tx["amount_cents"] < 0 and kind in (None, "reimbursable")
    propagate_in = tx["amount_cents"] > 0 and kind is None
    if "category" in f and cat and tx["counterparty"] and (propagate_out or propagate_in):
        key = categorize.normalize(tx["counterparty"])
        if key:
            sign = "< 0" if propagate_out else "> 0"
            ids += [
                r[0] for r in c.execute(
                    f"SELECT t.id, t.counterparty FROM transactions t LEFT JOIN labels l ON l.tx_id = t.id "
                    f"WHERE t.id <> ? AND t.amount_cents {sign} AND l.category IS NULL AND l.kind IS NULL AND t.counterparty <> ''",
                    (tx_id,),
                )
                if categorize.normalize(r[1]) == key
            ]
    undo = snapshot(ids)
    if kind or cat or "kind" in f:  # choosing Income/Spending is a decision too: the kept row stops auto-labeling from overriding it
        c.execute("INSERT INTO labels (tx_id, kind, category, my_share_cents, auto) VALUES (?, ?, ?, ?, 0) ON CONFLICT (tx_id) DO UPDATE SET "
                  "kind = excluded.kind, category = excluded.category, my_share_cents = excluded.my_share_cents, auto = 0", (tx_id, kind, cat, share))
    else:
        c.execute("DELETE FROM labels WHERE tx_id = ?", (tx_id,))
    c.executemany("INSERT INTO labels (tx_id, category, auto) VALUES (?, ?, 1) ON CONFLICT (tx_id) DO UPDATE SET category = excluded.category",
                  [(i, cat) for i in ids[1:]])
    c.commit()
    return saved(ids, undo)


@app.post("/confirm/<int:tx_id>")
def confirm(tx_id):
    undo = snapshot([tx_id])
    conn().execute("UPDATE labels SET auto = 0 WHERE tx_id = ?", (tx_id,))
    conn().commit()
    return saved([tx_id], undo)


@app.post("/confirm-all")
def confirm_all():
    c = conn()
    sql, params = tx_filter(request.args)
    ids = [r[0] for r in c.execute("SELECT t.id " + FROM + sql + " AND l.auto = 1", params)]
    if not ids:
        return {"confirmed": 0, "unchecked": unchecked(), "undo": []}
    undo = snapshot(ids)
    c.executemany("UPDATE labels SET auto = 0 WHERE tx_id = ?", [(i,) for i in ids])
    c.commit()
    return {"confirmed": len(ids), "unchecked": unchecked(), "undo": undo}


@app.post("/restore")
def restore():
    """Undo: put back the labels from a snapshot."""
    c, items = conn(), request.get_json()
    for r in items:
        c.execute("DELETE FROM labels WHERE tx_id = ?", (r["tx_id"],))
        if len(r) > 1:
            c.execute("INSERT INTO labels (tx_id, kind, category, my_share_cents, auto) VALUES (:tx_id, :kind, :category, :my_share_cents, :auto)", r)
    c.commit()
    return saved([r["tx_id"] for r in items])


@app.post("/autolabel")
def autolabel():
    categorize.autolabel(conn())
    return redirect("/transactions?review=1")


@app.post("/own-name/quick")
def quick_own_name():
    """Add a counterparty from the transaction inspector to own_names and immediately auto-label matching transfers."""
    c = conn()
    name = (request.form.get("name") or "").strip()
    if not name:
        abort(400)
    c.execute("INSERT OR IGNORE INTO own_names (name) VALUES (?)", (name,))
    # Also promote any manually-uncategorized or auto-labeled rows matching this name to internal_transfer
    n = categorize.autolabel(c)
    tx_id = request.form.get("tx_id", type=int)
    if tx_id:
        c.execute(
            "INSERT INTO labels (tx_id, kind, category, my_share_cents, auto) VALUES (?, 'internal_transfer', NULL, NULL, 0) "
            "ON CONFLICT (tx_id) DO UPDATE SET kind = 'internal_transfer', category = NULL, my_share_cents = NULL, auto = 0",
            (tx_id,),
        )
        c.commit()
    return {"added": name, "labeled": n, "unchecked": unchecked(), "reload": True}


def _nw_curve(points: list[dict]) -> dict | None:
    """Build a smooth SVG curve for Net Worth history from daily snapshot totals."""
    if len(points) < 2:
        return None
    vals = [p["net"] for p in points]
    lo, hi = min(vals), max(vals)
    top, ticks = scale(max(hi, 1))
    bot = min(0, lo)
    span = max(top - bot, 1)
    n = len(points)
    x = lambda i: (i + .5) * 100 / n
    y = lambda v: 100 * (v - bot) / span
    coords = [(x(i), 100 - y(v)) for i, v in enumerate(vals)]
    h = (coords[1][0] - coords[0][0]) / 3
    d = [(b[1] - a[1]) / (b[0] - a[0]) for a, b in zip(coords, coords[1:])]
    m = [d[0]] + [2 * s * t / (s + t) if s * t > 0 else 0 for s, t in zip(d, d[1:])] + [d[-1]]
    path = f"M{coords[0][0]:.2f},{coords[0][1]:.2f}" + "".join(
        f"C{a + h:.2f},{b + m[i] * h:.2f} {c - h:.2f},{e - m[i + 1] * h:.2f} {c:.2f},{e:.2f}"
        for i, ((a, b), (c, e)) in enumerate(zip(coords, coords[1:]))
    )
    step = max(1, n // 6)
    for i, p in enumerate(points):
        p["x"], p["y"] = x(i), y(p["net"])
        p["label"] = day_label(p["date"])
        p["tick"] = i == 0 or i == n - 1 or (i % step == 0 and i < n - step // 2)
        p["tip"] = f"{p['label']} {p['date'][:4]}\nNet worth: {eur(p['net'])}\nCash: {eur(p['cash'])}\nInvestments: {eur(p['invested'])}"
    return {"points": points, "path": path, "area": f"{path}V100H{x(0):.2f}Z", "end": (x(n - 1), y(vals[-1])),
            "ticks": [{"v": t, "pct": y(t)} for t in ticks]}


@app.route("/networth")
def networth():
    q = conn().execute
    accts = q("SELECT * FROM accounts ORDER BY type, name").fetchall()
    inv_by_acct = dict(q("SELECT account_id, SUM(value_cents) FROM holdings GROUP BY account_id").fetchall())
    cash_total = sum((a["eur_balance_cents"] or 0) for a in accts if a["type"] != "credit_card")
    debt_total = sum((a["eur_balance_cents"] or 0) for a in accts if a["type"] == "credit_card")
    # Combine holdings across all connected brokers by ISIN
    raw_h = q("SELECT h.*, a.name broker FROM holdings h JOIN accounts a ON a.id = h.account_id ORDER BY h.value_cents DESC").fetchall()
    by_isin: dict[str, dict] = {}
    for h in raw_h:
        entry = by_isin.setdefault(h["isin"], {
            "isin": h["isin"], "name": h["name"], "qty": 0.0, "value_cents": 0, "cost_cents": 0, "brokers": [],
        })
        entry["qty"] += h["qty"]
        entry["value_cents"] += h["value_cents"]
        entry["cost_cents"] += h["cost_cents"]
        if h["broker"] not in entry["brokers"]:
            entry["brokers"].append(h["broker"])
    holdings = sorted(by_isin.values(), key=lambda x: x["value_cents"], reverse=True)
    invested_total = sum(h["value_cents"] for h in holdings)
    cost_total = sum(h["cost_cents"] for h in holdings)
    gain_total = invested_total - cost_total
    net_total = cash_total + invested_total + debt_total

    # Carry forward each account's latest snapshot across all snapshot dates so partial syncs never dip totals
    snaps = q("SELECT date, account_id, cash_cents, invested_cents FROM snapshots ORDER BY date, account_id").fetchall()
    by_date: dict[str, list] = {}
    for s in snaps:
        by_date.setdefault(s["date"], []).append(s)
    latest_acct: dict[int, tuple[int, int]] = {}
    history = []
    for d in sorted(by_date):
        for s in by_date[d]:
            latest_acct[s["account_id"]] = (s["cash_cents"], s["invested_cents"])
        c_sum = sum(v[0] for v in latest_acct.values())
        i_sum = sum(v[1] for v in latest_acct.values())
        history.append({"date": d, "cash": c_sum, "invested": i_sum, "net": c_sum + i_sum})

    reimb_owed, reimb_has = reimbursable_balance(q)
    return render_template(
        "networth.html", net_total=net_total, cash_total=cash_total, invested_total=invested_total,
        cost_total=cost_total, gain_total=gain_total, debt_total=debt_total,
        reimb_owed=reimb_owed, reimb_has=reimb_has,
        accts=accts, inv_by_acct=inv_by_acct, acct_types=ACCT_TYPES, holdings=holdings,
        holding_top=max([h["value_cents"] for h in holdings] + [1]),
        chart=_nw_curve(history),
    )


def _accounts_redirect(msg: str, err: bool = False):
    return redirect("/accounts?" + urlencode({"err" if err else "msg": msg}))


def sync_queue(c, sc_ready: bool, sc_logged_in: bool) -> list[dict]:
    """Build an ordered list of only the accounts that currently need user input (login, 2FA, or >7d card refresh)."""
    steps: list[dict] = []
    now = datetime.now(timezone.utc)
    today = date.today()
    by_source: dict[str, list[dict]] = {}
    for r in c.execute("SELECT * FROM accounts ORDER BY id").fetchall():
        by_source.setdefault(r["source"], []).append(dict(r))

    def _stale_hours(accts: list[dict]) -> float:
        times = []
        for a in accts:
            if a.get("last_synced_at"):
                try:
                    dt = datetime.fromisoformat(a["last_synced_at"]).replace(tzinfo=timezone.utc)
                    times.append((now - dt).total_seconds() / 3600)
                except ValueError:
                    pass
        return min(times) if times else 1e9

    # 1. Expiring PSD2 consents (<= 14 days left)
    uid_aspsps = enable_banking.account_aspsps()
    seen_aspsp: set[tuple[str, str]] = set()
    for a in by_source.get("enable_banking", []):
        if a.get("consent_expires_at"):
            try:
                days = (date.fromisoformat(a["consent_expires_at"][:10]) - today).days
            except ValueError:
                days = 99
            if days <= 14:
                aspsp, country = uid_aspsps.get(a.get("external_id") or "", (a["name"], "DE"))
                if not aspsp:
                    aspsp = a["name"]
                key = (aspsp, country)
                if key not in seen_aspsp:
                    seen_aspsp.add(key)
                    steps.append({
                        "id": f"psd2-{aspsp.lower()}-{country.lower()}", "kind": "psd2",
                        "title": f"Renew {aspsp} (90-day consent)",
                        "aspsp": aspsp, "country": country,
                        "detail": "Consent expired — click to re-approve on the bank's page." if days <= 0 else f"Expires in {days} day(s) — click to renew for 90 days.",
                    })

    # 2. Trade Republic (needs PIN + phone tap when session expired and >12h stale, or when user explicitly opened login)
    tr_accts = by_source.get("tr", [])
    if not tr_sync.has_session() and (_stale_hours(tr_accts) >= 12 or request.args.get("tr_login") == "1" or request.args.get("tr_token")):
        steps.append({
            "id": "tr", "kind": "tr", "title": "Trade Republic",
            "detail": "Enter your authenticator code below." if request.args.get("tr_token") else (
                "Enter your TR PIN, click Continue, then tap Confirm on your phone." if tr_sync.saved_phone()
                else "Enter your TR phone (+49…) and PIN, then tap Confirm on your phone."
            ),
        })

    # 3. Scalable Capital (needs device-code approval when sc is installed and session expired)
    if sc_ready and not sc_logged_in:
        state = _get_sync_state()
        steps.append({
            "id": "scalable", "kind": "scalable", "title": "Scalable Capital",
            "detail": (f"Click Approve below and confirm code {state['sc_code']} in Scalable." if state.get("sc_url")
                       else "Click Start Login to get your one-click Scalable approval link (lasts up to 7 days with regular use)."),
        })

    # 4. Interactive browser cards (TF Bank, Hanseatic) — only prompt if never synced or >7 days old
    for key, cfg in card_sync.PROVIDERS.items():
        accts = by_source.get(cfg["source"], [])
        hrs = _stale_hours(accts)
        if not accts or hrs >= 7 * 24:
            if key == "tfbank":
                detail = (
                    "Customer ID & DOB saved — click to auto-fill and only enter your SMS code."
                    if card_sync.has_tf_login()
                    else "Enter Customer ID & DOB once (saved to OS keyring) so future logins only need the SMS code."
                )
            else:
                detail = (
                    "Never synced yet — opens a clean browser window. Log in, open transactions, then close the window."
                    if not accts
                    else f"Last synced {int(hrs // 24)} days ago — click to refresh transactions & balance."
                )
            steps.append({
                "id": f"card-{key}", "kind": "card", "provider": key, "title": cfg["name"], "detail": detail,
            })

    return steps


@app.route("/accounts")
def accounts_page():
    q = conn().execute
    today = date.today()
    accts = []
    for a in q("SELECT a.*, (SELECT COUNT(*) FROM transactions t WHERE t.account_id = a.id) tx_count, "
               "(SELECT COALESCE(SUM(value_cents), 0) FROM holdings h WHERE h.account_id = a.id) inv_cents "
               "FROM accounts a ORDER BY a.type, a.name").fetchall():
        d = dict(a)
        if d["consent_expires_at"]:
            try:
                days = (date.fromisoformat(d["consent_expires_at"][:10]) - today).days
                d["consent_days"] = days
            except ValueError:
                d["consent_days"] = None
        else:
            d["consent_days"] = None
        accts.append(d)
    own_names = [r[0] for r in q("SELECT name FROM own_names ORDER BY name").fetchall()]
    cat_counts = q("SELECT category name, COUNT(*) n FROM labels WHERE category IS NOT NULL GROUP BY category ORDER BY name").fetchall()
    sc_ready = scalable_sync.is_installed()
    sc_logged_in = scalable_sync.is_logged_in() if sc_ready else False
    queue = sync_queue(conn(), sc_ready, sc_logged_in)
    auto_accts = [a for a in accts if a["source"] == "enable_banking" or (a["source"] == "scalable" and sc_logged_in) or (a["source"] == "tr" and tr_sync.has_session())]
    return render_template(
        "accounts.html", accts=accts, acct_types=ACCT_TYPES, own_names=own_names, cat_counts=cat_counts,
        eb_ready=enable_banking.is_configured(), eb_presets=enable_banking.PRESETS,
        sc_ready=sc_ready, sc_logged_in=sc_logged_in,
        pw_ready=card_sync.is_installed(), tf_saved=card_sync.has_tf_login(),
        tr_phone=tr_sync.saved_phone(), tr_has_session=tr_sync.has_session(),
        tr_token=request.args.get("tr_token"), tr_needs_code=request.args.get("tr_code") == "1",
        tr_show_login=request.args.get("tr_login") == "1",
        queue=queue, auto_count=len(auto_accts),
        sync_state=_get_sync_state(),
        msg=request.args.get("msg"), err=request.args.get("err"),
        all_categories=sorted({*categorize.CATEGORIES, *(r["name"] for r in cat_counts)}),
    )


@app.get("/sync-status")
def sync_status():
    return {**_get_sync_state(), "unchecked": unchecked()}


@app.post("/accounts/sync-all")
def sync_all_route():
    if request.headers.get("Accept") == "application/json":
        started = start_unattended_sync_async()
        return {"started": started, "running": True}
    state = run_unattended_sync()
    notes = [state["summary"]]
    if state["needs_login"] and not state["summary"].startswith("Needs login:"):
        notes.append(f"Needs login: {', '.join(state['needs_login'])}")
    if state["error"]:
        return _accounts_redirect(f"{' · '.join(notes)} ({state['error']})", err=True)
    params = {"msg": " · ".join(notes)}
    if "Trade Republic" in state["needs_login"]:
        params["tr_login"] = "1"
    return redirect("/accounts?" + urlencode(params))


@app.post("/accounts/scalable-login")
def scalable_login_route():
    if not scalable_sync.is_installed():
        return _accounts_redirect("`sc` CLI is not installed yet.", err=True)
    if not _sync_lock.acquire(blocking=False):
        return _accounts_redirect("Another sync is already running.", err=True)
    try:
        proc, url, code = scalable_sync.start_login()
    except Exception as e:
        _sync_lock.release()
        return _accounts_redirect(_safe_err("Could not start Scalable login", e), err=True)
    _set_sync_state(
        running=True, card="Scalable Capital", error="",
        sc_url=url, sc_code=code,
        summary=f"Waiting for Scalable approval ({code})…",
    )

    def _run():
        c = None
        try:
            proc.communicate(timeout=300)
            if proc.returncode != 0:
                raise RuntimeError("Scalable login exited with non-zero status")
            c = db.connect()
            res = scalable_sync.sync(c)
            _set_sync_state(
                summary=f"Synced Scalable Capital: {res['new']} new, {res['holdings']} holdings",
                last_at=time.time(),
            )
        except Exception as e:
            if proc.poll() is None:
                proc.terminate()
            _set_sync_state(error=_safe_err("Scalable login failed", e), summary="")
        finally:
            if c is not None:
                c.close()
            _set_sync_state(running=False, card=None, sc_url="", sc_code="")
            _sync_lock.release()

    threading.Thread(target=_run, daemon=True).start()
    return _accounts_redirect("Click the Scalable activation link below to approve read-only access—sync will finish automatically.")


@app.post("/accounts/tr-start")
def tr_start_route():
    phone = request.form.get("phone", "").strip()
    pin = request.form.get("pin", "").strip()
    if not _sync_lock.acquire(blocking=False):
        return redirect("/accounts?" + urlencode({"tr_login": "1", "err": "A sync or login is already in progress—check your phone or wait a moment."}))
    try:
        res = tr_sync.start_web_login(phone, pin)
    except ValueError as e:
        _sync_lock.release()
        return redirect("/accounts?" + urlencode({"tr_login": "1", "err": str(e)}))
    except Exception as e:
        _sync_lock.release()
        return redirect("/accounts?" + urlencode({"tr_login": "1", "err": _safe_err("Trade Republic login failed", e)}))
    if res["needs_code"]:
        _sync_lock.release()
        return redirect("/accounts?" + urlencode({"tr_token": res["token"], "tr_code": "1"}))
    # App push confirmation: wait asynchronously while holding `_sync_lock` so double-clicks cannot spawn duplicate pushes
    token = res["token"]
    _set_sync_state(running=True, card="Trade Republic", error="", summary="Confirm the login notification in your Trade Republic app…")

    def _run():
        c = None
        try:
            c = db.connect()
            fin = tr_sync.finish_web_login(token, None, c)
            _set_sync_state(
                summary=f"Synced Trade Republic: {fin['new']} new transaction(s), {fin['holdings']} holding(s)",
                last_at=time.time(),
            )
        except Exception as e:
            _set_sync_state(error=_safe_err("Trade Republic sync failed", e), summary="")
        finally:
            if c is not None:
                c.close()
            _set_sync_state(running=False, card=None)
            _sync_lock.release()

    threading.Thread(target=_run, daemon=True).start()
    return _accounts_redirect("Confirm the login notification in your Trade Republic app—Spendfolio will sync automatically once you approve.")


@app.post("/accounts/tr-finish")
def tr_finish_route():
    token = request.form.get("token", "").strip()
    code = request.form.get("code", "").strip() or None
    try:
        res = tr_sync.finish_web_login(token, code, conn())
        return _accounts_redirect(f"Synced Trade Republic: {res['new']} new transaction(s), {res['holdings']} holding(s).")
    except ValueError as e:
        return redirect("/accounts?" + urlencode({"tr_login": "1", "err": str(e)}))
    except Exception as e:
        return redirect("/accounts?" + urlencode({"tr_login": "1", "err": _safe_err("Trade Republic login failed", e)}))


@app.post("/accounts/tr-sync")
def tr_sync_route():
    try:
        res = tr_sync.sync_saved_session(conn())
    except Exception as e:
        return redirect("/accounts?" + urlencode({"tr_login": "1", "err": _safe_err("Trade Republic sync failed", e)}))
    if res is None:
        return redirect("/accounts?" + urlencode({"tr_login": "1", "msg": "Trade Republic session expired. Log in below to refresh."}))
    return _accounts_redirect(f"Synced Trade Republic: {res['new']} new transaction(s), {res['holdings']} holding(s).")


@app.post("/accounts/sync-card/<provider>")
def sync_card_route(provider):
    if provider not in card_sync.PROVIDERS:
        abort(404)
    if provider == "tfbank" and ("customer_id" in request.form or "dob" in request.form):
        try:
            card_sync.save_tf_login(request.form.get("customer_id", ""), request.form.get("dob", ""))
        except ValueError as e:
            return _accounts_redirect(str(e), err=True)
    if not card_sync.is_installed():
        return _accounts_redirect("Install Playwright first: .venv/bin/pip install playwright && .venv/bin/playwright install chromium", err=True)
    if not _sync_lock.acquire(blocking=False):
        return _accounts_redirect("Another sync is already running.", err=True)
    name = card_sync.PROVIDERS[provider]["name"]
    _set_sync_state(running=True, card=name, error="", summary=f"Waiting for {name} login window…")

    def _run():
        c = None
        try:
            c = db.connect()
            res = card_sync.sync_interactive(c, provider)
            rng = f" ({res['min_date']} → {res['max_date']})" if res.get("min_date") else ""
            _set_sync_state(
                summary=f"Synced {res['provider']}: {res['new']} new ({res['captured']} captured{rng})",
                last_at=time.time(),
            )
        except Exception as e:
            _set_sync_state(error=_safe_err(f"{name} sync failed", e), summary="")
        finally:
            if c is not None:
                c.close()
            _set_sync_state(running=False, card=None)
            _sync_lock.release()

    threading.Thread(target=_run, daemon=True).start()
    return _accounts_redirect(f"Opened {name} login window. Complete login & 2FA, open your transactions list, then close the browser window.")


@app.post("/accounts/eb-config")
def eb_config():
    app_id = request.form.get("app_id", "").strip()
    pem = request.form.get("private_key", "").strip()
    if not app_id or not pem:
        return _accounts_redirect("App ID and PEM private key are required.", err=True)
    try:
        enable_banking.configure(app_id, pem)
    except Exception:
        return _accounts_redirect("Invalid RSA private key PEM format.", err=True)
    return _accounts_redirect("Enable Banking credentials saved to OS keyring.")


@app.post("/accounts/connect")
def eb_connect():
    name = request.form.get("aspsp_name", "").strip()
    country = (request.form.get("aspsp_country", "DE") or "DE").strip().upper()
    if not name:
        return _accounts_redirect("Enter a bank name to connect.", err=True)
    try:
        url, state = enable_banking.start_auth(name, country, request.host_url.rstrip("/") + "/callback")
        _oauth_states.add(state)
        return redirect(url)
    except Exception as e:
        return _accounts_redirect(_safe_err("Could not start bank login", e), err=True)


def _start_eb_session_sync(session: dict) -> None:
    """Sync a newly connected Enable Banking session in the background so /callback redirects instantly."""
    def _run():
        if not _sync_lock.acquire(blocking=True, timeout=60):
            return
        _set_sync_state(running=True, card=session.get("aspsp"), error="", summary=f"Syncing {session.get('aspsp')}…")
        c = None
        try:
            c = db.connect()
            res = enable_banking.sync_session(c, session, full_history=True)
            _set_sync_state(
                summary=f"Synced {res['aspsp']}: {res['accounts']} account(s), {res['new']} new transaction(s)",
                error="; ".join(res.get("errors", [])),
                last_at=time.time(),
            )
        except Exception as e:
            _set_sync_state(error=_safe_err(f"{session.get('aspsp', 'Bank')} sync failed", e), summary="")
        finally:
            if c is not None:
                c.close()
            _set_sync_state(running=False, card=None)
            _sync_lock.release()

    threading.Thread(target=_run, daemon=True).start()


@app.route("/callback")
def eb_callback():
    state = request.args.get("state", "")
    code = request.args.get("code", "")
    if not state or state not in _oauth_states:
        return _accounts_redirect("OAuth state expired or mismatched—please click Connect again.", err=True)
    _oauth_states.discard(state)
    if not code:
        return _accounts_redirect("Bank authorization was canceled or declined.", err=True)
    try:
        session = enable_banking.exchange_code(code, conn())
        _start_eb_session_sync(session)
        return _accounts_redirect(f"Connected {session['aspsp']} ({len(session['accounts'])} account(s))—syncing transactions now…")
    except Exception as e:
        return _accounts_redirect(_safe_err("Bank connection failed", e), err=True)


@app.post("/accounts/eb-manual-callback")
def eb_manual_callback():
    raw = request.form.get("callback_url", "").strip()
    qs = parse_qs(urlparse(raw).query) if "?" in raw else {}
    code = (qs.get("code") or [raw])[0].strip()
    if not code:
        return _accounts_redirect("Paste the full callback URL or authorization code.", err=True)
    try:
        session = enable_banking.exchange_code(code, conn())
        _start_eb_session_sync(session)
        return _accounts_redirect(f"Connected {session['aspsp']} ({len(session['accounts'])} account(s))—syncing transactions now…")
    except Exception as e:
        return _accounts_redirect(_safe_err("Could not complete connection", e), err=True)


@app.post("/accounts/sync-psd2")
def eb_sync():
    try:
        res = enable_banking.sync_all(conn())
    except Exception as e:
        return _accounts_redirect(_safe_err("PSD2 sync failed", e), err=True)
    if res["errors"]:
        return _accounts_redirect(f"Synced {res['accounts']} accounts ({res['new']} new). Errors: {', '.join(res['errors'])}", err=True)
    return _accounts_redirect(f"Synced {res['accounts']} PSD2 account(s): {res['new']} new transactions.")


@app.post("/accounts/sync-scalable")
def sync_scalable_route():
    try:
        res = scalable_sync.sync(conn())
        return _accounts_redirect(f"Synced Scalable Capital: {res['new']} new transactions, {res['holdings']} holdings.")
    except Exception as e:
        return _accounts_redirect(_safe_err("Scalable sync failed", e), err=True)


@app.post("/accounts/own-name")
def own_name_route():
    c, action, name = conn(), request.form.get("action", "add"), request.form.get("name", "").strip()
    if not name:
        return _accounts_redirect("Name cannot be empty.", err=True)
    if action == "delete":
        c.execute("DELETE FROM own_names WHERE name = ?", (name,))
        c.commit()
        return _accounts_redirect(f"Removed '{name}'.")
    c.execute("INSERT OR IGNORE INTO own_names (name) VALUES (?)", (name,))
    n = categorize.autolabel(c)
    return _accounts_redirect(f"Saved own name and auto-labeled {n} transaction(s).")


@app.post("/accounts/delete/<int:acct_id>")
def delete_account_route(acct_id):
    c = conn()
    acct = c.execute("SELECT id, name, source, external_id FROM accounts WHERE id = ?", (acct_id,)).fetchone()
    if not acct:
        abort(404)
    c.execute("DELETE FROM labels WHERE tx_id IN (SELECT id FROM transactions WHERE account_id = ?)", (acct_id,))
    c.execute("DELETE FROM transactions WHERE account_id = ?", (acct_id,))
    c.execute("DELETE FROM holdings WHERE account_id = ?", (acct_id,))
    c.execute("DELETE FROM snapshots WHERE account_id = ?", (acct_id,))
    c.execute("DELETE FROM accounts WHERE id = ?", (acct_id,))
    c.commit()
    if acct["source"] == "enable_banking":
        enable_banking.remove_account(acct["external_id"])
    return _accounts_redirect(f"Deleted account '{acct['name']}' and all of its transactions.")


@app.post("/accounts/category-cleanup")
def category_cleanup():
    c = conn()
    src = request.form.get("from_cat", "").strip()
    dst = request.form.get("to_cat", "").strip()
    if not src:
        return _accounts_redirect("Pick a category to clean up.", err=True)
    if dst:
        dst = canonical_category(c, dst) or dst
        n = c.execute("UPDATE labels SET category = ? WHERE category = ?", (dst, src)).rowcount
        c.commit()
        return _accounts_redirect(f"Merged '{src}' into '{dst}' ({n} transaction(s)).")
    n = c.execute("UPDATE labels SET category = NULL WHERE category = ?", (src,)).rowcount
    c.execute("DELETE FROM labels WHERE kind IS NULL AND category IS NULL AND my_share_cents IS NULL")
    c.commit()
    return _accounts_redirect(f"Removed category '{src}' from {n} transaction(s).")


def _local_tls() -> tuple[str, str]:
    """Generate and reuse a persistent self-signed cert for 127.0.0.1/localhost so browser exceptions survive restarts."""
    d = Path.home() / ".cache" / "spendfolio"
    crt, key = d / "localhost.crt", d / "localhost.key"
    if crt.is_file() and key.is_file():
        return str(crt), str(key)
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    d.mkdir(parents=True, exist_ok=True)
    pk = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subj).issuer_name(subj).public_key(pk.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.SubjectAlternativeName([
            x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")), x509.DNSName("localhost"),
        ]), critical=False)
        .sign(pk, hashes.SHA256())
    )
    key.touch(mode=0o600)  # private before the key is written, not after
    key.write_bytes(pk.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
    crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return str(crt), str(key)


if __name__ == "__main__":
    app.run("127.0.0.1", 5000, ssl_context=_local_tls())
