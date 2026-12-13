# Spendfolio

[![tests](https://github.com/qlt22/spendfolio/actions/workflows/test.yml/badge.svg)](https://github.com/qlt22/spendfolio/actions/workflows/test.yml)

A local, encrypted dashboard that combines bank accounts, credit cards and brokers, and shows what you **really** spend.

Adding up bank statements gives the wrong number: transfers between your own accounts look like spending, a credit card bill counts every purchase twice, and money you spent for someone else isn't yours. Spendfolio recognizes transfers and card bills automatically and lets you mark what you paid for others, so your statistics only contain your own spending.

![Monthly overview](docs/overview.png)

<sub>All screenshots show invented demo data.</sub>

## Try it without a bank account

Needs Python 3.12+.

```sh
git clone https://github.com/qlt22/spendfolio.git && cd spendfolio
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/python demo.py    # http://127.0.0.1:5001
```

The demo uses a temporary database and an in-memory keyring. Nothing is kept when you stop it.

## Features

- **Real spending:** internal transfers, card bills, investments and repayments stay visible but are not counted. For shared purchases, only your share counts, and the app tracks what others still owe you.
- **Auto-labeling:** pairs transfers across accounts, spots probable refunds, and suggests categories from your past choices and keyword rules. You confirm or correct, with undo and keyboard shortcuts.
- **Net worth:** balances and holdings across brokers, merged by ISIN, with daily snapshots.
- **Multi-currency:** foreign transactions are converted to EUR at ECB reference rates.

| Transactions | Net worth |
| --- | --- |
| ![Transactions](docs/transactions.png) | ![Net worth](docs/networth.png) |

## Connectors

| Type | Source | How |
| --- | --- | --- |
| Bank accounts | C24, Revolut, and other banks available through Enable Banking | PSD2 open banking through [Enable Banking](https://enablebanking.com), with 90-day consents |
| Credit cards | TF Bank, Hanseatic Bank | you log in in a browser window, and the app reads the transactions the page loads |
| Brokers | Trade Republic | [pytr](https://github.com/pytr-org/pytr), an unofficial client |
| Brokers | Scalable Capital | the official `sc` command line tool, read-only login |

## Security

- **Encrypted at rest:** the database uses SQLCipher with a random 256-bit key kept in the OS keyring.
- **Credentials stay out of files:** API keys and session cookies live in the OS keyring. Bank passwords and PINs are never stored.
- **Read-only:** no code path initiates a payment.
- **Local only:** the server listens on 127.0.0.1 and checks host and origin, so other websites can't reach it. There is no analytics, and transaction details are never logged.

## How it works

Flask, plain SQL on SQLCipher, and vanilla JavaScript, with no ORM and no build step.

- Imported bank data is never modified. Your decisions live in a separate `labels` table, so a re-sync can't overwrite them.
- One SQL view, `counted` in [`schema.sql`](schema.sql), decides what counts as spending or income. Every spending and income statistic is a query on it.
- Each connector turns its source into the same row format for [`sync_common.py`](sync_common.py), which handles deduplication, currency conversion and snapshots.

## Use it with your own accounts

```sh
.venv/bin/python -m pip install -e ".[cards]"   # only for TF Bank and Hanseatic
./run.sh    # https://127.0.0.1:5000
```

TF Bank and Hanseatic logins open in your installed Chrome or Edge. If you have neither, Spendfolio downloads Chromium the first time.

Your browser warns once about the self-signed certificate. Then open **Accounts** to connect your sources. PSD2 banks need a free Enable Banking application with `https://127.0.0.1:5000/callback` as its redirect URL.

Run `.venv/bin/python db.py` to print the database key, and keep a copy in a password manager: without it, the data can't be recovered.

## Development

```sh
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest && .venv/bin/ruff check .
```

Spendfolio is a personal project, not affiliated with any bank or broker named here. [MIT licensed](LICENSE); the bundled Geist font uses the [SIL Open Font License](static/fonts/OFL.txt).
