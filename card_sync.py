"""Interactive browser-login sync for credit cards without open PSD2 APIs (TF Bank, and Hanseatic Bank).
Opens a clean window of your installed Chrome or Edge (or a downloaded Chromium) directly on the bank's official login page so YOU enter login + 2FA.
Displays a live capture badge inside the window so you can scroll / load older months and see them captured before closing.
No passwords or session cookies are ever stored on disk. Run: .venv/bin/python card_sync.py tfbank|hanseatic"""
import hashlib
from pathlib import Path
import re
import subprocess
import sys

import keyring

import db
import sync_common

SERVICE = "spendfolio"
_DOB_RE = re.compile(r"^\d{2}\.\d{2}\.\d{4}$")

PROVIDERS = {
    "tfbank": {
        "name": "TF Bank",
        "login_url": "https://meine.tfbank.de/",
        "source": "tfbank",
        "api_hints": ("transaction", "umsatz", "booking", "account", "card", "saldo", "balance", "graphql"),
    },
    "hanseatic": {
        "name": "Hanseatic Bank",
        "login_url": "https://meine.hanseaticbank.de/",
        "source": "hanseatic",
        "api_hints": ("transaction", "umsatz", "turnover", "account", "card", "credit", "saldo", "balance", "statement", "graphql"),
    },
}

_AMT_RE = re.compile(r"([+-]?\s*\d{1,3}(?:\.\d{3})*,\d{2}|[+-]?\s*\d+\.\d{2})")
_DATE_DE = re.compile(r"\b(\d{2})\.(\d{2})\.(\d{4})\b")
_DATE_ISO = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")

_TX_KEYS = ("bookingDate", "transactionDate", "valutaDate", "valueDate", "buchungsdatum", "datum", "date", "merchantName", "umsatzDatum")
_BAL_KEYS = (
    "currentBalance", "usedCredit", "usedLimit", "openBalance", "openAmount", "bookedBalance",
    "accountBalance", "cardBalance", "balance", "saldo", "aktuellerSaldo", "kontostand", "inanspruchnahme",
)

_HUD_INIT_SCRIPT = """
(() => {
  const ensure = () => {
    if (document.getElementById('__sf_hud') || !document.body) return;
    const el = document.createElement('div');
    el.id = '__sf_hud';
    el.style.cssText = 'position:fixed;right:14px;bottom:14px;z-index:2147483647;background:#111216;color:#fff;' +
      'font:500 12.5px/1.4 system-ui,-apple-system,sans-serif;padding:10px 14px;border-radius:12px;' +
      'box-shadow:0 8px 28px rgba(0,0,0,.35);max-width:340px;pointer-events:none;border:1px solid rgba(255,255,255,.15)';
    el.textContent = 'Spendfolio: log in & open your transactions (scroll or filter older dates), then close this window.';
    document.body.appendChild(el);
  };
  document.addEventListener('DOMContentLoaded', ensure);
  setInterval(ensure, 1200);
})();
"""


def is_installed() -> bool:
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False


def _secret(key: str) -> str | None:
    try:
        return keyring.get_password(SERVICE, key)
    except Exception:
        return None


def get_tf_login() -> tuple[str, str]:
    """Return saved (customer_id, dob) from OS keyring. Neither is a password/TAN."""
    return (
        _secret("tf_customer_id") or "",
        _secret("tf_dob") or "",
    )


def has_tf_login() -> bool:
    cid, dob = get_tf_login()
    return bool(cid and dob)


def save_tf_login(customer_id: str, dob: str) -> None:
    cid = re.sub(r"\s+", "", (customer_id or "").strip())
    dob = (dob or "").strip()
    if not cid:
        raise ValueError("TF Bank Customer ID (Kundennummer) is required.")
    if not _DOB_RE.match(dob):
        raise ValueError("Date of birth must be in TT.MM.JJJJ format (e.g. 01.01.1990).")
    keyring.set_password(SERVICE, "tf_customer_id", cid)
    keyring.set_password(SERVICE, "tf_dob", dob)


def _autofill_tfbank(page) -> bool:
    """Fill saved TF Bank Customer ID + DOB and click Einloggen so only the SMS code is needed."""
    cid, dob = get_tf_login()
    if not (cid and dob):
        return False
    try:
        page.wait_for_selector("input#customerId", timeout=12_000)
        try:
            decline = page.locator("#CybotCookiebotDialogBodyButtonDecline")
            if decline.is_visible(timeout=2000):
                decline.click()
        except Exception:
            pass
        cid_in = page.locator("input#customerId")
        cid_in.click()
        cid_in.fill(cid)
        dob_in = page.locator('input[placeholder="TT.MM.JJJJ"]')
        dob_in.click()
        dob_in.fill("")
        dob_in.type(dob, delay=25)
        page.locator('button:has-text("Einloggen")').click()
        return True
    except Exception:
        return False


def parse_german_amount(text: str) -> int | None:
    m = _AMT_RE.search(text or "")
    if not m:
        return None
    s = m.group(1).replace(" ", "")
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    return sync_common.cents(s)


def parse_date(text: str) -> str | None:
    if not text:
        return None
    if m := _DATE_ISO.search(text):
        return m.group(1)
    if m := _DATE_DE.search(text):
        return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    return None


def _parse_any_amount(raw) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, dict):
        raw = raw.get("value") if "value" in raw else raw.get("amount")
    if isinstance(raw, (int, float)):
        return sync_common.cents(raw)
    if isinstance(raw, str):
        return parse_german_amount(raw)
    return None


def normalize_card_rows(raw_items: list[dict]) -> list[dict]:
    """Normalize scraped/intercepted credit card transactions with deterministic SHA-256 deduplication."""
    rows, seen, seen_ids = [], {}, set()
    for item in raw_items:
        tx_date = parse_date(str(
            item.get("date") or item.get("bookingDate") or item.get("transactionDate")
            or item.get("valutaDate") or item.get("valueDate") or item.get("buchungsdatum")
            or item.get("umsatzDatum") or item.get("datum") or ""
        ))
        if not tx_date:
            continue
        amt = item.get("amount_cents")
        if amt is None:
            for k in ("amount", "billingAmount", "bookedAmount", "transactionAmount", "betrag", "umsatzBetrag"):
                if k in item and item[k] is not None:
                    amt = _parse_any_amount(item[k])
                    if amt is not None:
                        break
        if amt is None:
            continue
        # Some German card portals return positive amounts with a debit/credit flag
        ind = str(item.get("creditDebitIndicator") or item.get("type") or item.get("direction") or "").upper()
        if ind in ("DBIT", "DEBIT", "OUT", "EXPENSE") and amt > 0:
            amt = -amt
        elif ind in ("CRDT", "CREDIT", "IN", "PAYMENT") and amt < 0:
            amt = abs(amt)
        cp = str(
            item.get("counterparty") or item.get("merchantName") or item.get("merchant")
            or item.get("creditorName") or item.get("empfaenger") or item.get("description")
            or item.get("title") or ""
        ).strip()
        purpose = str(
            item.get("purpose") or item.get("text") or item.get("verwendungszweck")
            or item.get("bookingText") or item.get("category") or ""
        ).strip()
        cur_raw = item.get("currency")
        if not cur_raw and isinstance(item.get("amount"), dict):
            cur_raw = item["amount"].get("currency")
        cur = str(cur_raw or "EUR").upper()
        ref = item.get("id") or item.get("transactionId") or item.get("reference") or item.get("entryReference")
        if ref:
            dedupe = str(ref)
            if dedupe in seen_ids:
                continue
            seen_ids.add(dedupe)
        else:
            fp = f"{tx_date}|{amt}|{cur}|{cp}|{purpose}"
            idx = seen.get(fp, 0)
            seen[fp] = idx + 1
            dedupe = hashlib.sha256(f"{fp}|{idx}".encode()).hexdigest()[:24]
        rows.append({
            "dedupe_key": dedupe,
            "date": tx_date,
            "counterparty": cp,
            "purpose": purpose,
            "amount_cents": int(amt),
            "currency": cur,
        })
    return rows


def store_card(conn, provider_key: str, raw_items: list[dict], *, balance_cents: int | None = None) -> dict:
    cfg = PROVIDERS[provider_key]
    rows = normalize_card_rows(raw_items)
    acct_id = sync_common.upsert_account(conn, cfg["name"], "credit_card", currency="EUR", balance_cents=balance_cents, source=cfg["source"])
    new = sync_common.store_transactions(conn, acct_id, rows)
    dates = [r["date"] for r in rows]
    return {
        "provider": cfg["name"],
        "new": new,
        "captured": len(rows),
        "min_date": min(dates) if dates else None,
        "max_date": max(dates) if dates else None,
        "balance_cents": balance_cents,
    }


_TX_STRONG_KEYS = ("bookingDate", "transactionDate", "valutaDate", "valueDate", "buchungsdatum", "umsatzDatum", "merchantName")
_TX_AMT_OR_CP_KEYS = ("amount", "amount_cents", "billingAmount", "bookedAmount", "transactionAmount", "betrag", "umsatzBetrag", "merchant", "counterparty", "creditorName")


def _is_tx_dict(d: dict) -> bool:
    if any(k in d for k in _TX_STRONG_KEYS):
        return True
    return ("date" in d or "datum" in d) and any(k in d for k in _TX_AMT_OR_CP_KEYS)


def _collect_json_items(payload) -> tuple[list[dict], int | None]:
    """Recursively look for transaction arrays and top-level/account card balance values in intercepted JSON."""
    items, bal = [], None
    if isinstance(payload, list):
        if payload and isinstance(payload[0], dict) and _is_tx_dict(payload[0]):
            items.extend(payload)
        else:
            for x in payload:
                sub, sb = _collect_json_items(x)
                items.extend(sub)
                if bal is None and sb is not None:
                    bal = sb
    elif isinstance(payload, dict):
        if _is_tx_dict(payload):
            # Transaction-level fields (e.g. running balance) must never supply or overwrite the card balance
            return items, None
        for k in _BAL_KEYS:
            if k in payload and bal is None:
                parsed = _parse_any_amount(payload[k])
                if parsed is not None:
                    # "usedCredit"/"usedLimit"/"openAmount"/"inanspruchnahme" are reported positive when owed
                    if k in ("usedCredit", "usedLimit", "openAmount", "inanspruchnahme") and parsed > 0:
                        parsed = -parsed
                    bal = parsed
        for v in payload.values():
            sub, sb = _collect_json_items(v)
            items.extend(sub)
            if bal is None and sb is not None:
                bal = sb
    return items, bal


def _launch(p):
    """Open the installed Chrome or Edge with a clean temporary profile; download Chromium only if neither works."""
    from playwright.sync_api import Error
    for channel in ("chrome", "msedge"):
        try:
            return p.chromium.launch(channel=channel, headless=False)
        except Error:
            pass
    if not Path(p.chromium.executable_path).exists():
        subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=True)
    return p.chromium.launch(headless=False)


def sync_interactive(conn, provider_key: str) -> dict:
    """Open an ephemeral browser window at the bank login page with a live capture HUD, wait for the user
    to log in and browse/scroll all desired months of transactions, then save everything on window close."""
    if provider_key not in PROVIDERS:
        raise ValueError(f"Unknown card provider: {provider_key}")
    if not is_installed():
        raise RuntimeError("Playwright is not installed. Run: .venv/bin/python -m pip install playwright")
    from playwright.sync_api import sync_playwright

    cfg = PROVIDERS[provider_key]
    captured_items: list[dict] = []
    captured_bal: int | None = None

    with sync_playwright() as p:
        browser = _launch(p)
        context = browser.new_context()
        context.add_init_script(_HUD_INIT_SCRIPT)
        page = context.new_page()

        def update_hud():
            rows = normalize_card_rows(captured_items)
            dates = [r["date"] for r in rows]
            rng = f" ({min(dates)} → {max(dates)})" if dates else ""
            bal_txt = " · Balance captured" if captured_bal is not None else ""
            msg = f"Spendfolio: {len(rows)} tx captured{rng}{bal_txt}. Load/scroll older months, then close window to save."
            try:
                page.evaluate("(m) => { const el = document.getElementById('__sf_hud'); if (el) el.textContent = m; }", msg)
            except Exception:
                pass

        def on_response(resp):
            nonlocal captured_bal
            if "json" not in (resp.headers.get("content-type") or "").lower():
                return
            url = resp.url.lower()
            if not any(h in url for h in cfg["api_hints"]):
                return
            try:
                data = resp.json()
            except Exception:
                return
            items, bal = _collect_json_items(data)
            changed = False
            if items:
                captured_items.extend(items)
                changed = True
            if bal is not None and captured_bal is None:
                captured_bal = bal
                changed = True
            if changed:
                update_hud()

        context.on("response", on_response)
        page.goto(cfg["login_url"])
        if provider_key == "tfbank" and _autofill_tfbank(page):
            try:
                page.evaluate(
                    "() => { const el = document.getElementById('__sf_hud'); if (el) el.textContent = "
                    "'Spendfolio: Enter your SMS code, open transactions (scroll older months), then close this window.'; }"
                )
            except Exception:
                pass
        print(f"Opened {cfg['name']}. Log in, complete 2FA, load/scroll older months, then close the browser window.")
        page.wait_for_event("close", timeout=600_000)
        browser.close()

    return store_card(conn, provider_key, captured_items, balance_cents=captured_bal)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in PROVIDERS:
        sys.exit(f"Usage: python card_sync.py ({'|'.join(PROVIDERS)})")
    res = sync_interactive(db.connect(), sys.argv[1])
    print(f"Synced {res['provider']}: {res['new']} new ({res['captured']} captured, {res['min_date']}..{res['max_date']}).")
