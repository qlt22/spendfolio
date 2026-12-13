"""Read-only Trade Republic sync via pytr's login: fetches transactions, cash balance, and live portfolio holdings.
PIN is kept in memory only for the login request and never written anywhere. Session cookies live only in the OS keyring.
Works both via in-app login (/accounts) and CLI (`.venv/bin/python tr_sync.py`)."""
import asyncio
from decimal import Decimal
import getpass
import json
import secrets
import sys
import time

import keyring
import requests
from pytr.api import TradeRepublicApi
from pytr.tickers import fetch_instrument_details, fetch_tickers

import db
import sync_common

SERVICE = "spendfolio"
TRADE_TYPES = ("TRADE", "ORDER_EXECUTED", "SAVINGS_PLAN", "SAVINGSPLAN", "SPARE_CHANGE")  # fund/stock purchases
_pending_logins: dict[str, tuple[float, TradeRepublicApi, str]] = {}  # token -> (created_ts, api, phone)


def _secret(key: str) -> str | None:
    try:
        return keyring.get_password(SERVICE, key)
    except Exception:
        return None


def saved_phone() -> str:
    return _secret("tr_phone") or ""


def has_session() -> bool:
    return bool(_secret("tr_session"))


def _save_session(tr: TradeRepublicApi, phone: str) -> None:
    cookies = [
        {"name": c.name, "value": c.value, "domain": c.domain, "path": c.path, "secure": bool(c.secure)}
        for c in tr._websession.cookies
    ]
    keyring.set_password(SERVICE, "tr_phone", phone)
    if cookies:
        keyring.set_password(SERVICE, "tr_session", json.dumps(cookies))


def clear_session() -> None:
    try:
        keyring.delete_password(SERVICE, "tr_session")
    except Exception:
        pass


def _restore_session() -> TradeRepublicApi | None:
    raw = _secret("tr_session")
    phone = saved_phone()
    if not raw or not phone:
        return None
    try:
        cookies = json.loads(raw)
    except ValueError:
        clear_session()
        return None
    # pytr requires a non-empty pin string in __init__ even when resuming from cookies; wipe it immediately
    tr = TradeRepublicApi(phone_no=phone, pin="_", use_v2_login=True, save_cookies=False)
    tr.pin = ""
    for c in cookies:
        tr._websession.cookies.set(c["name"], c["value"], domain=c.get("domain", ""), path=c.get("path", "/"))
    try:
        tr.settings()
        return tr
    except (requests.ConnectionError, requests.Timeout):
        raise  # offline: the session may still be valid, so keep it
    except Exception:
        clear_session()
        return None


def _prune_pending() -> None:
    cutoff = time.time() - 300
    for k in [k for k, (ts, _, _) in _pending_logins.items() if ts < cutoff]:
        _pending_logins.pop(k, None)


def start_web_login(phone: str, pin: str) -> dict:
    """Start in-app Trade Republic login. PIN is discarded immediately after initiating 2FA."""
    _prune_pending()
    phone = phone.strip()
    if not (phone.startswith("+") and phone[1:].isdigit()):
        raise ValueError("Phone number must be in international format, e.g. +49176...")
    if not pin.strip():
        raise ValueError("PIN is required.")
    tr = TradeRepublicApi(phone_no=phone, pin=pin.strip(), use_v2_login=True, save_cookies=False)
    try:
        tr.initiate_weblogin()
    except requests.HTTPError as e:
        try:
            detail = e.response.json().get("errors")
        except ValueError:
            detail = None
        raise RuntimeError(f"Trade Republic login rejected (HTTP {e.response.status_code}): {detail}") from None
    finally:
        tr.pin = ""  # never retain PIN in memory after the auth initiation request
    token = secrets.token_urlsafe(20)
    _pending_logins[token] = (time.time(), tr, phone)
    return {"token": token, "needs_code": bool(tr.weblogin_needs_authenticator)}


def finish_web_login(token: str, code: str | None, conn) -> dict:
    """Complete 2FA for an in-app login, save session cookies to OS keyring, and sync transactions + portfolio."""
    _prune_pending()
    entry = _pending_logins.pop(token, None)
    if not entry:
        raise RuntimeError("Login session expired. Please start again.")
    _, tr, phone = entry
    if tr.weblogin_needs_authenticator:
        if not (code and code.strip()):
            raise ValueError("Authenticator code is required.")
        tr.complete_weblogin(code.strip())
    else:
        tr.complete_weblogin()
    _save_session(tr, phone)
    events, cash_cents, positions = asyncio.run(fetch(tr))
    new, skipped = store(conn, events, cash_cents=cash_cents, positions=positions)
    return {"new": new, "skipped": skipped, "holdings": len(positions or [])}


def sync_saved_session(conn) -> dict | None:
    """Try syncing using the keyring-stored TR session without prompting. Returns None if session expired/absent."""
    tr = _restore_session()
    if tr is None:
        return None
    events, cash_cents, positions = asyncio.run(fetch(tr))
    _save_session(tr, saved_phone())
    new, skipped = store(conn, events, cash_cents=cash_cents, positions=positions)
    return {"new": new, "skipped": skipped, "holdings": len(positions or [])}


def login() -> TradeRepublicApi:
    """Interactive CLI login (reuses keyring session if still valid)."""
    if tr := _restore_session():
        return tr
    phone = saved_phone() or input("Trade Republic phone number (+49...): ").strip()
    if not (phone.startswith("+") and phone[1:].isdigit()):
        sys.exit("Phone number must be in international format, e.g. +49176...")
    tr = TradeRepublicApi(phone_no=phone, pin=getpass.getpass("PIN (hidden): "), use_v2_login=True, save_cookies=False)
    try:
        tr.initiate_weblogin()
    except requests.HTTPError as e:  # show the server's error codes, never the request (it holds the PIN)
        try:
            detail = e.response.json().get("errors")
        except ValueError:
            detail = None
        sys.exit(f"Login rejected (HTTP {e.response.status_code}): {detail}")
    finally:
        tr.pin = ""
    if tr.weblogin_needs_authenticator:
        tr.complete_weblogin(input("Authenticator code: ").strip())
    else:
        print("Confirm the login in your Trade Republic app...")
        tr.complete_weblogin()
    _save_session(tr, phone)
    return tr


async def fetch(tr) -> tuple[list[dict], int | None, list[dict] | None]:
    """Fetch timeline transactions, cash balance (EUR cents), and live portfolio positions in one session."""
    events, after, seen_after = [], None, set()
    cash_cents: int | None = None
    positions: list[dict] | None = None
    raw_positions: list[dict] = []
    got_portfolio = False
    try:
        while True:
            await tr.timeline_transactions(after)
            _, _, page = await tr.recv()
            events += page["items"]
            after = page["cursors"].get("after")
            if not after or after in seen_after:
                break
            seen_after.add(after)

        await tr.cash()
        await tr.compact_portfolio()
        pending = 2
        while pending > 0:
            sub_id, sub, resp = await tr.recv()
            if sub.get("type") == "cash":
                pending -= 1
                if isinstance(resp, list) and resp:
                    cash_cents = sync_common.cents(resp[0].get("amount", 0))
            elif sub.get("type") == "compactPortfolioByType":
                pending -= 1
                got_portfolio = True
                for cat in resp.get("categories", []):
                    for pos in cat.get("positions", []):
                        if "isin" in pos and "instrumentId" not in pos:
                            pos["instrumentId"] = pos["isin"]
                        raw_positions.append(pos)
            await tr.unsubscribe(sub_id)
        if got_portfolio:
            positive = [p for p in raw_positions if Decimal(str(p.get("netSize", 0))) > 0]
            if not positive:
                positions = []
            else:
                await fetch_instrument_details(tr, positive)
                await fetch_tickers(tr, positive)
                resolved = [p for p in positive if "price" in p]
                # Never overwrite stored holdings with partial/empty results if ticker prices failed to resolve
                positions = resolved if len(resolved) == len(positive) else None
    finally:
        await tr.close()
    return events, cash_cents, positions


def store(conn, events, *, cash_cents: int | None = None, positions: list[dict] | None = None) -> tuple[int, int]:
    """Insert new transactions and optionally update cash balance & holdings. Existing labels are never touched.
    Returns (new_transactions, skipped_events)."""
    acct = sync_common.upsert_account(conn, "Trade Republic", "broker", currency="EUR", balance_cents=cash_cents, source="tr")
    rows, skipped = [], 0
    for e in events:
        try:
            amt = sync_common.cents(e["amount"]["value"])
        except (KeyError, TypeError, ArithmeticError):  # no cash amount, or unexpected shape
            skipped += 1
            continue
        if str(e.get("status", "")).lower() == "canceled":
            skipped += 1
            continue
        bank_type = str(e.get("eventType", "")).upper()
        rows.append({
            "dedupe_key": e["id"],
            "date": e["timestamp"][:10],
            "counterparty": e.get("title") or "",
            "purpose": e.get("body") or "",
            "amount_cents": amt,
            "currency": (e.get("amount", {}).get("currency") or "EUR").upper(),
            "bank_type": bank_type,
            "auto_kind": "investment" if any(t in bank_type for t in TRADE_TYPES) else None,
        })
    new = sync_common.store_transactions(conn, acct, rows)
    if positions is not None:
        holdings = []
        for p in positions:
            qty = Decimal(str(p.get("netSize", 0)))
            price = Decimal(str(p.get("price", 0)))
            avg = Decimal(str(p.get("averageBuyIn", price)))
            holdings.append({
                "isin": p.get("instrumentId") or p.get("isin") or "",
                "name": p.get("name") or p.get("instrumentId") or "Unknown",
                "qty": float(qty),
                "price_cents": sync_common.cents(price),
                "value_cents": sync_common.cents(price * qty),
                "cost_cents": sync_common.cents(avg * qty),
            })
        sync_common.store_holdings(conn, acct, holdings)
    return new, skipped


if __name__ == "__main__":
    events, cash_cents, positions = asyncio.run(fetch(login()))
    new, skipped = store(db.connect(), events, cash_cents=cash_cents, positions=positions)
    print(f"Synced Trade Republic: {new} new transactions ({skipped} skipped), {len(positions or [])} holdings.")  # counts only
