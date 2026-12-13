"""Enable Banking PSD2 connector (C24, Revolut multi-currency, Hanseatic if covered, and other EU banks).
Uses RS256 JWT signed via `cryptography` (no extra JWT package). App ID, private key, and 90-day sessions live in the OS keyring."""
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import secrets
import time

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
import keyring
import requests

import sync_common

API = "https://api.enablebanking.com"
SERVICE = "spendfolio"
MAX_TX_PAGES = 50
# Quick presets shown on /accounts; users can also search any Enable Banking ASPSP
PRESETS = [
    {"name": "C24", "country": "DE", "label": "C24 Bank"},
    {"name": "Revolut", "country": "DE", "label": "Revolut (multi-currency)"},
]


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _secret(key: str) -> str | None:
    try:
        return keyring.get_password(SERVICE, key)
    except Exception:
        return None


def is_configured() -> bool:
    return bool(_secret("eb_app_id") and _secret("eb_private_key"))


def configure(app_id: str, private_key_pem: str) -> None:
    app_id = app_id.strip()
    private_key_pem = private_key_pem.strip()
    # Validate the RSA PEM key before storing
    serialization.load_pem_private_key(private_key_pem.encode("utf-8"), password=None)
    keyring.set_password(SERVICE, "eb_app_id", app_id)
    keyring.set_password(SERVICE, "eb_private_key", private_key_pem)


def _jwt() -> str:
    app_id = _secret("eb_app_id")
    pem = _secret("eb_private_key")
    if not app_id or not pem:
        raise RuntimeError("Enable Banking credentials are not configured yet.")
    now = int(time.time())
    header = _b64u(json.dumps({"typ": "JWT", "alg": "RS256", "kid": app_id}, separators=(",", ":")).encode())
    payload = _b64u(json.dumps({"iss": "enablebanking.com", "aud": "api.enablebanking.com", "iat": now, "exp": now + 3600}, separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}".encode("ascii")
    key = serialization.load_pem_private_key(pem.encode("utf-8"), password=None)
    sig = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{payload}.{_b64u(sig)}"


def _req(method: str, path: str, **kwargs) -> dict:
    headers = {"Authorization": f"Bearer {_jwt()}", "Accept": "application/json", **kwargs.pop("headers", {})}
    r = requests.request(method, f"{API}{path}", headers=headers, timeout=20, **kwargs)
    r.raise_for_status()
    return r.json() if r.content else {}


def _load_sessions() -> list[dict]:
    raw = _secret("eb_sessions")
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except ValueError:
        return []


def _save_sessions(sessions: list[dict]) -> None:
    keyring.set_password(SERVICE, "eb_sessions", json.dumps(sessions))


def account_aspsps() -> dict[str, tuple[str, str]]:
    """Map account external_id (uid) -> (aspsp_name, country) from stored PSD2 sessions."""
    out: dict[str, tuple[str, str]] = {}
    for s in _load_sessions():
        aspsp = s.get("aspsp") or ""
        country = (s.get("country") or "DE").upper()
        for a in s.get("accounts", []):
            if uid := a.get("uid"):
                out[uid] = (aspsp, country)
    return out


def remove_account(external_id: str | None) -> None:
    """Remove an unlinked/deleted account UID from stored PSD2 sessions so future syncs never re-import it."""
    if not external_id:
        return
    sessions = _load_sessions()
    updated = []
    for s in sessions:
        accts = [a for a in s.get("accounts", []) if a.get("uid") != external_id]
        if accts:
            updated.append({**s, "accounts": accts})
    if updated != sessions:
        _save_sessions(updated)


def list_aspsps(country: str = "DE") -> list[dict]:
    """Return available PSD2 banks for `country` from Enable Banking."""
    data = _req("GET", "/aspsps", params={"country": country})
    return [{"name": a["name"], "country": a.get("country", country)} for a in data.get("aspsps", [])]


def start_auth(aspsp_name: str, aspsp_country: str, redirect_url: str) -> tuple[str, str]:
    """Initiate a 90-day read-only PSD2 authorization. Returns (bank_login_url, csrf_state)."""
    state = secrets.token_urlsafe(24)
    valid_until = (datetime.now(timezone.utc) + timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    body = {
        "access": {"valid_until": valid_until},
        "aspsp": {"name": aspsp_name, "country": aspsp_country},
        "state": state,
        "redirect_url": redirect_url,
        "psu_type": "personal",
    }
    resp = _req("POST", "/auth", json=body)
    return resp["url"], state


def _acct_type(eb_acct: dict) -> str:
    usage = " ".join(str(eb_acct.get(k) or "") for k in ("cash_account_type", "product", "details")).upper()
    if "CARD" in usage or ("CACC" not in usage and "CREDIT" in usage):
        return "credit_card"
    if any(w in usage for w in ("SVGS", "SAVING", "TAGESGELD", "POCKETZINS")):
        return "savings"
    return "checking"


def _acct_name(aspsp_name: str, eb_acct: dict, multi: bool) -> str:
    """Build a human-friendly account name: prefer bank product/pocket label over account-holder name."""
    cur = (eb_acct.get("currency") or "EUR").upper()
    product = (eb_acct.get("product") or eb_acct.get("details") or "").strip()
    if multi and cur != "EUR":
        return f"{aspsp_name} {cur}"
    if product:
        base = product if aspsp_name.lower() in product.lower() else f"{aspsp_name} {product}"
        return f"{base} ({cur})" if cur != "EUR" else base
    return f"{aspsp_name} {cur}" if multi else aspsp_name


def exchange_code(code: str, conn) -> dict:
    """Exchange the OAuth callback code for a 90-day session and save accounts immediately (fast, <1s)."""
    session = _req("POST", "/sessions", json={"code": code})
    aspsp_obj = session.get("aspsp") or {}
    aspsp = aspsp_obj.get("name", "Bank")
    country = (aspsp_obj.get("country") or "DE").upper()
    valid_until = (session.get("access", {}).get("valid_until") or "")[:10]
    accts = session.get("accounts", [])
    multi = len(accts) > 1
    sessions = _load_sessions()
    # Re-authorizing replaces the older session of the same bank, so stale duplicates are never left behind
    replaced = [s for s in sessions if s.get("session_id") == session["session_id"]
                or (s.get("aspsp") == aspsp and (s.get("country") or "DE").upper() == country)]
    old_accts = [a for s in replaced for a in s.get("accounts", [])]
    saved_accts, seen_names = [], {}
    for a in accts:
        uid = a["uid"]
        cur = (a.get("currency") or "EUR").upper()
        base = _acct_name(aspsp, a, multi)
        seen_names[base] = seen_names.get(base, 0) + 1
        name = base if seen_names[base] == 1 else f"{base} #{seen_names[base]}"
        atype, id_hash = _acct_type(a), a.get("identification_hash")
        # uids change with every consent: move the stored account to its new uid, or a renewal would import and count it twice
        old = next((o for o in old_accts if (o["hash"] == id_hash if o.get("hash") and id_hash else o.get("name") == name)), None)
        if old:
            old_accts.remove(old)
            name = old.get("name") or name
            conn.execute("UPDATE accounts SET external_id = ? WHERE external_id = ?", (uid, old["uid"]))
        sync_common.upsert_account(conn, name, atype, currency=cur, source="enable_banking", external_id=uid, consent_expires_at=valid_until or None)
        saved_accts.append({"uid": uid, "name": name, "type": atype, "currency": cur, "hash": id_hash})
    entry = {"session_id": session["session_id"], "aspsp": aspsp, "country": country, "valid_until": valid_until, "accounts": saved_accts}
    _save_sessions([s for s in sessions if s not in replaced] + [entry])
    return entry


def parse_balance(balances_resp: dict, acct_type: str) -> tuple[int | None, str]:
    """Extract the most relevant balance in cents + currency from an Enable Banking /balances payload."""
    items = balances_resp.get("balances", [])
    if not items:
        return None, "EUR"
    pref = ("CLBD", "ITBD", "XPCD", "PRCD", "OTHR")
    items.sort(key=lambda b: pref.index(b.get("balance_type")) if b.get("balance_type") in pref else 99)
    b = items[0]
    amt_obj = b.get("balance_amount") or {}
    val = sync_common.cents(amt_obj.get("amount", 0))
    if b.get("credit_debit_indicator") == "DBIT" and val > 0:
        val = -val
    if acct_type == "credit_card" and val > 0 and b.get("credit_debit_indicator") != "CRDT":
        val = -val
    return val, (amt_obj.get("currency") or "EUR").upper()


def parse_transactions(eb_txs: list[dict], default_currency: str = "EUR") -> list[dict]:
    """Normalize Enable Banking transaction payloads into sync_common row dicts."""
    rows, seen_fp = [], {}
    for t in eb_txs:
        if str(t.get("status", "BOOK")).upper() not in ("BOOK", "BOOKED", ""):
            continue
        amt_obj = t.get("transaction_amount") or {}
        if "amount" not in amt_obj:
            continue
        val = sync_common.cents(amt_obj["amount"])
        if t.get("credit_debit_indicator") == "DBIT" and val > 0:
            val = -val
        elif t.get("credit_debit_indicator") == "CRDT" and val < 0:
            val = abs(val)
        cur = (amt_obj.get("currency") or default_currency).upper()
        tx_date = (t.get("booking_date") or t.get("value_date") or "")[:10]
        if not tx_date:
            continue
        counterparty = (
            (t.get("creditor") or {}).get("name") if val < 0 else (t.get("debtor") or {}).get("name")
        ) or (t.get("creditor") or {}).get("name") or (t.get("debtor") or {}).get("name") or ""
        remit = t.get("remittance_information") or []
        purpose = " ".join(str(x) for x in remit if x is not None) if isinstance(remit, list) else str(remit)
        ref = t.get("entry_reference")  # never transaction_id: it may change between fetches, which would import duplicates
        if ref:
            dedupe = str(ref)
        else:
            fp = f"{tx_date}|{val}|{cur}|{counterparty}|{purpose}"
            idx = seen_fp.get(fp, 0)
            seen_fp[fp] = idx + 1
            dedupe = hashlib.sha256(f"{fp}|{idx}".encode()).hexdigest()[:24]
        rows.append({
            "dedupe_key": dedupe,
            "date": tx_date,
            "counterparty": counterparty.strip(),
            "purpose": purpose.strip(),
            "amount_cents": val,
            "currency": cur,
            "bank_type": t.get("bank_transaction_code", {}).get("description") if isinstance(t.get("bank_transaction_code"), dict) else None,
        })
    return rows


def _fetch_transactions(uid: str, full_history: bool = False) -> list[dict]:
    """Fetch booked transactions via Enable Banking. Uses `strategy=longest` right after fresh SCA
    (when EU PSD2 allows banks to return >90 days of history) and `strategy=default` for routine syncs."""
    txs, cont, seen_cont = [], None, set()
    for _ in range(MAX_TX_PAGES):
        params = {"transaction_status": "BOOK", "strategy": "longest" if full_history else "default"}
        if cont:
            params["continuation_key"] = cont
        page = _req("GET", f"/accounts/{uid}/transactions", params=params)
        txs += page.get("transactions", [])
        cont = page.get("continuation_key")
        if not cont or cont in seen_cont:
            return txs
        seen_cont.add(cont)
    return txs


_SAFE_EB_CODES = {
    "ACCESS_EXCEEDED", "RATE_LIMIT_EXCEEDED", "EXPIRED_SESSION", "INVALID_SESSION",
    "UNAUTHORIZED", "FORBIDDEN", "ASPSP_ERROR", "SERVICE_UNAVAILABLE", "BAD_REQUEST", "NOT_FOUND",
}


def _http_err_label(exc: Exception) -> str:
    """Return a concise, privacy-safe error label (status code + allowlisted code only, never response bodies)."""
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        code = exc.response.status_code
        eb_code = None
        try:
            raw = exc.response.json().get("error")
            if isinstance(raw, str) and raw in _SAFE_EB_CODES:
                eb_code = raw
        except Exception:
            pass
        if code == 429 or eb_code in ("ACCESS_EXCEEDED", "RATE_LIMIT_EXCEEDED"):
            return f"HTTP {code} (PSD2 daily limit reached — try again later)"
        if code in (401, 403) or eb_code in ("EXPIRED_SESSION", "INVALID_SESSION"):
            return f"HTTP {code} (session/consent expired — reconnect bank)"
        if 500 <= code < 600:
            return f"HTTP {code} (bank API unavailable)"
        return f"HTTP {code} ({eb_code})" if eb_code else f"HTTP {code}"
    return type(exc).__name__


def sync_session(conn, session: dict, *, full_history: bool = False) -> dict:
    """Sync balances and booked transactions for all accounts in a single Enable Banking session.
    Errors on one account never block the remaining accounts in the same session."""
    synced, total_new, errors = 0, 0, []
    for a in session.get("accounts", []):
        uid = a["uid"]
        try:
            bal_cents, bal_cur = parse_balance(_req("GET", f"/accounts/{uid}/balances"), a["type"])
            acct_id = sync_common.upsert_account(
                conn, a["name"], a["type"],
                currency=bal_cur or a.get("currency", "EUR"),
                balance_cents=bal_cents,
                source="enable_banking",
                external_id=uid,
                consent_expires_at=session.get("valid_until") or None,
            )
            txs = _fetch_transactions(uid, full_history=full_history)
            total_new += sync_common.store_transactions(conn, acct_id, parse_transactions(txs, a.get("currency", "EUR")))
            synced += 1
        except Exception as e:
            errors.append(f"{a.get('name') or session.get('aspsp', 'Bank')}: {_http_err_label(e)}")
    return {"aspsp": session.get("aspsp"), "accounts": synced, "new": total_new, "errors": errors}


def sync_all(conn, *, full_history: bool = False) -> dict:
    """Sync every stored Enable Banking session. Returns summary counts and per-account errors (never details)."""
    sessions = _load_sessions()
    synced, new_total, errors = 0, 0, []
    for s in sessions:
        try:
            res = sync_session(conn, s, full_history=full_history)
            synced += res["accounts"]
            new_total += res["new"]
            errors.extend(res.get("errors", []))
        except Exception as e:
            errors.append(f"{s.get('aspsp', 'Bank')}: {_http_err_label(e)}")
    return {"sessions": len(sessions), "accounts": synced, "new": new_total, "errors": errors}
