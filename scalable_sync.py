"""Read-only Scalable Capital sync via the official `ScalableCapital/scalable-cli` (`sc`).
Enable read-only access in Scalable Capital -> Profile -> Security -> Agentic Investing, then authenticate `sc` once.
Syncs cash balance (savings), brokerage holdings, and cash transactions into Spendfolio."""
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess

import db
import sync_common

_URL_RE = re.compile(r"(https://\S+)")
_CODE_RE = re.compile(r"user_code=([A-Z0-9-]+)")


def _sc_bin() -> str | None:
    return shutil.which("sc") or (str(p) if (p := Path.home() / ".local/bin/sc").is_file() else None)


def is_installed() -> bool:
    return _sc_bin() is not None


def is_logged_in() -> bool:
    exe = _sc_bin()
    if not exe:
        return False
    try:
        r = subprocess.run([exe, "whoami"], capture_output=True, text=True, timeout=10, check=False)
        return r.returncode == 0
    except Exception:
        return False


def start_login() -> tuple[subprocess.Popen, str, str]:
    """Start `sc login --local-read-only` and read the OAuth device-code activation URL + code."""
    exe = _sc_bin()
    if not exe:
        raise RuntimeError("`sc` (ScalableCapital/scalable-cli) is not installed.")
    proc = subprocess.Popen([exe, "login", "--local-read-only"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    url, code = "", ""
    assert proc.stdout is not None
    for _ in range(10):
        line = proc.stdout.readline()
        if not line:
            break
        if m := _URL_RE.search(line):
            url = m.group(1)
            if cm := _CODE_RE.search(url):
                code = cm.group(1)
            break
    if not url:
        proc.terminate()
        raise RuntimeError("Could not obtain Scalable login URL. Make sure Agentic Investing is enabled in your Scalable profile.")
    return proc, url, code


def _run_sc(*args: str) -> dict | list:
    exe = _sc_bin()
    if not exe:
        raise RuntimeError("`sc` (ScalableCapital/scalable-cli) is not installed on PATH.")
    res = subprocess.run([exe, *args, "--json"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=45, check=False)
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip().splitlines()[-1:] or [f"exit {res.returncode}"]
        raise RuntimeError(f"sc {' '.join(args)} failed: {err[0][:180]}")
    raw = json.loads(res.stdout) if res.stdout.strip() else {}
    return raw["data"] if isinstance(raw, dict) and raw.get("ok") is True and "data" in raw else raw


def _extract_cash(data) -> int | None:
    if not isinstance(data, dict):
        return None
    for key in ("cash", "cashBalance", "cash_balance", "availableCash", "available_cash", "availableForOrder", "balance", "totalCash", "total_cash"):
        v = data.get(key)
        if isinstance(v, dict):
            if "amount" in v or "value" in v:
                return sync_common.cents(v.get("amount", v.get("value")))
            if (nested := _extract_cash(v)) is not None:
                return nested
        if isinstance(v, (int, float, str)):
            return sync_common.cents(v)
    for v in data.values():
        if isinstance(v, dict) and (nested := _extract_cash(v)) is not None:
            return nested
    return None


def _extract_holdings(portfolio_data: dict | list) -> list[dict]:
    items = portfolio_data if isinstance(portfolio_data, list) else (
        portfolio_data.get("positions") or portfolio_data.get("holdings") or portfolio_data.get("items") or []
    )
    out = []
    for p in items:
        isin = p.get("isin") or p.get("instrumentId") or ""
        qty = float(p.get("quantity") or p.get("shares") or p.get("filledQuantity") or 0)
        if not isin or qty <= 0:
            continue
        price_raw = p.get("price") or p.get("lastPrice") or p.get("marketPrice") or 0
        if isinstance(price_raw, dict):
            price_raw = price_raw.get("amount", 0)
        val_raw = p.get("value") or p.get("marketValue") or p.get("netValue")
        if isinstance(val_raw, dict):
            val_raw = val_raw.get("amount", 0)
        cost_raw = p.get("cost") or p.get("totalCost") or p.get("buyInValue")
        if isinstance(cost_raw, dict):
            cost_raw = cost_raw.get("amount", 0)
        avg_raw = p.get("averageBuyIn") or p.get("avgPrice") or p.get("averagePrice")
        if isinstance(avg_raw, dict):
            avg_raw = avg_raw.get("amount", 0)
        price_c = sync_common.cents(price_raw)
        val_c = sync_common.cents(val_raw) if val_raw is not None else int(round(price_c * qty))
        cost_c = sync_common.cents(cost_raw) if cost_raw is not None else (
            int(round(sync_common.cents(avg_raw) * qty)) if avg_raw is not None else val_c
        )
        out.append({
            "isin": isin,
            "name": p.get("name") or p.get("title") or isin,
            "qty": qty,
            "price_cents": price_c,
            "value_cents": val_c,
            "cost_cents": cost_c,
        })
    return out


def _extract_transactions(tx_data: dict | list) -> list[dict]:
    items = tx_data if isinstance(tx_data, list) else (tx_data.get("transactions") or tx_data.get("items") or [])
    rows, seen = [], {}
    for t in items:
        amt_raw = t.get("amount") or t.get("cashAmount")
        if isinstance(amt_raw, dict):
            amt_raw = amt_raw.get("amount") or amt_raw.get("value")
        if amt_raw is None:
            continue
        amt = sync_common.cents(amt_raw)
        tx_date = str(t.get("date") or t.get("timestamp") or t.get("bookingDate") or "")[:10]
        if not tx_date:
            continue
        tx_type = str(t.get("type") or t.get("eventType") or "").upper()
        cp = str(t.get("title") or t.get("counterparty") or t.get("description") or "Scalable Capital").strip()
        purpose = str(t.get("subtitle") or t.get("purpose") or tx_type).strip()
        tid = t.get("id") or t.get("reference")
        if tid:
            dedupe = str(tid)
        else:
            fp = f"{tx_date}|{amt}|{cp}|{purpose}"
            idx = seen.get(fp, 0)
            seen[fp] = idx + 1
            dedupe = hashlib.sha256(f"{fp}|{idx}".encode()).hexdigest()[:24]
        is_trade = any(k in tx_type for k in ("BUY", "SELL", "SAVINGS_PLAN", "TRADE", "ORDER", "SECURITY"))
        rows.append({
            "dedupe_key": dedupe,
            "date": tx_date,
            "counterparty": cp,
            "purpose": purpose,
            "amount_cents": amt,
            "currency": str(t.get("currency") or "EUR").upper(),
            "bank_type": tx_type or None,
            "auto_kind": "investment" if is_trade else None,
        })
    return rows


def store(conn, portfolio_data: dict | list, tx_data: dict | list | None = None, *, cash_cents: int | None = None) -> dict:
    """Store Scalable Capital cash balance, holdings, and transactions."""
    if cash_cents is None and isinstance(portfolio_data, dict):
        cash_cents = _extract_cash(portfolio_data)
    acct_id = sync_common.upsert_account(conn, "Scalable Capital", "broker", currency="EUR", balance_cents=cash_cents, source="scalable")
    holdings = _extract_holdings(portfolio_data)
    n_holdings = sync_common.store_holdings(conn, acct_id, holdings)
    n_tx = sync_common.store_transactions(conn, acct_id, _extract_transactions(tx_data)) if tx_data is not None else 0
    return {"new": n_tx, "holdings": n_holdings, "cash_cents": cash_cents}


def sync(conn) -> dict:
    """Pull broker overview/cash, holdings, transactions, and overnight savings from the official `sc` CLI."""
    overview = _run_sc("broker", "overview")
    cash_cents = _extract_cash(overview) if isinstance(overview, dict) else None
    if cash_cents is None:
        try:
            cash_cents = _extract_cash(_run_sc("broker", "cash-breakdown"))
        except RuntimeError:
            pass
    try:
        holdings_data = _run_sc("broker", "holdings")
    except RuntimeError:
        holdings_data = overview
    tx_data = None
    try:
        tx_data = _run_sc("broker", "transactions", "--page-size", "100")
    except RuntimeError:
        pass
    res = store(conn, holdings_data, tx_data, cash_cents=cash_cents)
    # Also capture Scalable Overnight savings account if the user has one
    try:
        overnight = _run_sc("overnight")
        if (ov_cash := _extract_cash(overnight)) is not None:
            sync_common.upsert_account(conn, "Scalable Overnight", "savings", currency="EUR", balance_cents=ov_cash, source="scalable")
    except RuntimeError:
        pass
    return res


if __name__ == "__main__":
    res = sync(db.connect())
    print(f"Synced Scalable Capital: {res['new']} new transactions, {res['holdings']} holdings.")  # counts only
