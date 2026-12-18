# Quant Engine

Quant Engine is a Windows application for trading on real MT5 accounts. The English web UI handles configuration and monitoring. The production target is a continuously supervised process that consumes MT5 data and manages each enabled account's portfolio orders whether the browser is open or closed. Restarting the web API must leave that trading process and its risk supervision running.

## Current execution support

| Capability | Current status |
|---|---|
| Background MT5 monitoring | The service checks configured terminals and account state without a browser. **MT5 monitor** on each portfolio card reports the latest background check. |
| Manual trading | **Overview** sends confirmed Buy, Sell, and Close Position requests to the selected real MT5 account. |
| Portfolio deployment | Import authorizes that portfolio revision for live use. Set **Allocation status** to On on each account you want it to trade. The service checks runtime readiness before it can execute. |
| Automatic portfolio trading | The service evaluates completed M1 candles for a verified US100 allocation in the background. Open **Live Execution Status** in the portfolio detail to see the checks and current worker state. |

Continuous operation means the worker stays active during session breaks and risk pauses. It resumes eligible execution after verifying the connection, account state, and risk limits. After a process or Windows restart, the supervisor must restart the worker and reconcile broker state before it can send a new order.

See the [acceptance matrix](docs/acceptance.md) for the remaining production checks and the [system specification](Quant-Engine-Codex-Prompt.md) for the target behavior.

## Run locally

```powershell
python -m pip install -r requirements.txt
python -m quant_engine
```

Open [Quant Engine](http://127.0.0.1:8765) and select an MT5 profile. A configuration supports one running instance. Use `--database PATH` for a separate ledger and `--config PATH` for another configuration directory. A new configuration defaults to simulation.

## Remote access

Point an HTTPS tunnel at `http://127.0.0.1:8877` and run the gateway with a private access key. The gateway forwards requests to the existing Quant Engine process on port 8765.

```powershell
New-Item -ItemType Directory -Force .runtime | Out-Null
python -c "from pathlib import Path; from secrets import token_urlsafe; Path('.runtime/remote-access-key.txt').write_text(token_urlsafe(32), encoding='ascii')"
python -m quant_engine.remote --origin https://your-tunnel.example --access-key-file .runtime/remote-access-key.txt --shortcut .runtime/Quant-Engine-Remote.url
```

Open the generated `Quant-Engine-Remote.url` shortcut. The browser opens a seven-day session without prompting for a username or password. Keep the shortcut private. Generate a new key and restart the gateway if you need to revoke access from an existing shortcut or browser session.

## Connect a real MT5 account

1. Sign in to the intended account in its MT5 terminal. Add the verified terminal executable to `approved_terminals` in `config/global.json`.
2. In **Accounts**, enter the terminal path and select **Detect MT5 Account**. Check the login, server, and data directory before saving. Each terminal, data directory, and login/server pair can belong to only one profile.
3. Set the workspace `mode` and the profile `execution_mode` to `live`. For manual orders, enable Algo Trading and allow trading through the external Python API in that terminal.
4. In **Overview**, enter the broker's symbol, order side, and volume in lots. Review the account and order before confirming. Use **Close Position** to close the selected ticket at market.

Quant Engine rechecks the terminal and account, checks the requested order with MT5, and records the request before transmission. The daily loss policy blocks new orders when its limit is reached or the required history is unverified. Unconfirmed order outcomes block a new request for the same symbol while the app checks matching MT5 deals. If the outcome remains unknown, check the terminal's trade history and current positions before taking further action.

## Portfolio deployment and verification

- Open **Portfolios** to import a strategy export, inspect its composition, and configure capital per account. Both On and Off allocations reserve capital. Their total must remain below the verified MT5 balance. MT5 monitoring, the operator's allocation setting, and portfolio execution each have their own status.
- **Historical Replay** defaults to the local file `data/US100.cash_M1_202101212200_202612112349.csv`. Keep the file in the repository's `data/` directory to replay the bundled strategy. You can also upload an MT5 M1 export or select broker history. **Research Results** shows the backtest evidence supplied by the export. Projected profit on a card uses the validation return and the configured allocation.
- **MT5 Terminal History** requests missing M1 candles in UTC calendar-month slices and saves completed downloads in `replay-m1.sqlite3` in the configuration directory. A retry reuses downloaded history for the same profile and symbol. The terminal still needs to provide uncached history within its **Max. bars in chart** setting.
- Account equity charts use observations collected while the service is running. The connected observation database is separate from the simulation ledger. **Risk Management** tracks daily loss using the opening balance at the Prague reset and separates realized from floating P&L.
- In simulation, each allocated portfolio has its own NAV and P&L. If aggregate NAV exceeds capacity, effective budgets are reduced proportionally and deferred capital is shown. The simulator keeps a daily lock through the next valid reset.
- Python exports are identified by SHA-256. Import is the operator's authorization for that exact revision, and the account allocation sets where it may trade. Compatible frozen exports use the installed declarative signal interpreter. The app extracts metadata and signals without executing uploaded Python.
- For live US100, record the FTMO account terms and reviewed trading windows, then attach a complete broker M1 archive under **Verify M1 Archive** for each enabled portfolio. The engine reserves each portfolio's funded capital before applying compounding and tracks NAV and virtual holdings separately. It sums the signed targets on each USD hedging account and rounds the combined lots once. Orders show `QE-P…` for a single portfolio or `QE-M…` for a combined order. **Live Execution Status** shows the portfolio tag, and the order journal records the portfolios and lots assigned to each order.
- **Trading Blackouts** pauses automated portfolio orders across accounts around manually entered events. For verified Challenge and Verification profiles without reviewed session windows, **Use manual schedule** lets the operator manage these pauses, subject to the live MT5 and risk checks. Protective liquidation is evaluated separately.

## MT5 Usage

The **MT5 Usage** page measures calls made by this engine. It shows per-account `order_send` attempts against the FTMO CFD daily request reference, with separate counts for reads, connection calls, validation, and observed return codes. Daily totals use the displayed workspace time zone. The rolling 24-hour view uses UTC minute buckets. The broker's counter, orders sent outside this engine, and activity before recording started are outside this measurement. The meter never throttles or blocks trading.

**Overview** and **Trade History** use the latest displayed account snapshot for up to 120 seconds. When that copy expires, the display waits for a newer snapshot. The background monitor cadence and the freshness checks used for allocations, risk, and order submission are separate.

## Verification

```powershell
python -m unittest discover -s tests -v
node tests/browser-smoke.mjs "C:\Program Files\Google\Chrome\Application\chrome.exe" python
```

The automated checks use temporary databases and simulated MT5 responses. Browser checks require Chromium and Node.js 22 or later.
