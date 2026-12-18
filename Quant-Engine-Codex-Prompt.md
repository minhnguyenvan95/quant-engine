# Build a web-managed, multi-account Quant Live Trading Engine for MetaTrader 5

Build and operate a real MT5 trading system with an English web interface. Enabled portfolios that meet execution prerequisites run continuously against real MT5 accounts in a supervised Windows process while the browser is open, closed, or disconnected. The browser is used for configuration and observation. Historical replay, export evidence, and simulated brokers support verification of the trading system.

This document defines the production requirements. The [acceptance matrix](docs/acceptance.md) records what the current implementation can do. At present the application monitors MT5 in the background and can send confirmed manual orders. The unattended portfolio signal-to-order loop is still required for production acceptance.

The owner has approved implementation. Two decisions supersede every earlier design note, PDF, prototype or sample config.

1. **Flatten and pause.** When an account reaches its effective daily loss trigger, immediately prevent new risk, cancel engine-owned working orders, and close every engine-managed position on that account across all symbols. Verify the outcome and keep the account paused for the rest of the risk day. Never intentionally close manual or foreign positions.
2. **Automatic reinvestment.** A portfolio allocation is initial capital. Each account–portfolio allocation subsequently compounds its own attributable net P&L. Losses reduce its capital. Never reset it to the original budget every minute or at midnight.

Run automated tests on temporary data and a deterministic fake broker. Verify the real MT5 adapter separately in a controlled Windows broker session. A new configuration defaults to simulation for development. In a live workspace the operator authorizes the exact revision by importing it and selects accounts by setting their funded allocations to On. The execution worker verifies runtime prerequisites before sending orders.

## 1. Context and inputs

The existing research and backtest platform supplies versioned Python strategy exports. Quant Engine owns deployment, market data, capital allocation, risk, execution, recovery, and audit for real MT5 accounts. Keep the export contract versioned and verify parity with the original calculations.

The bundled reference is `trading_portfolio.py`, with SHA-256 `d10da9143e72c869abee819dec8d31d4e214191bdba0ad947b53c5d501dca0ba`. Verify the exact hash when integrating its adapter. Record the hash of each imported revision and keep the original export unchanged. If available, use `Quant-Engine-MT5.pdf` and `Quant-Engine-UI.html` as secondary references, with prototype account data confined to offline fixtures.

If the export is missing, continue implementing the independent components against a clearly labeled synthetic fixture, request the file and identify the blocked acceptance tests. Never fabricate parity results.

Target two separate MT5 terminals on one Windows machine initially. Design for additional accounts, symbols and tens to hundreds of modules, subject to measured resource limits. Prefer Python, the official MetaTrader5 package, FastAPI, typed validation, SQLite on local disk, and a modern TypeScript UI. Reuse suitable existing repository conventions. Keep the Windows integration isolated so Linux CI and offline development do not require MT5. Avoid mandatory Redis, Kafka, Kubernetes or cloud infrastructure.

## 2. Runtime and responsibility boundaries

- Run continuous portfolio scheduling and account protection in a supervised Windows process independent of the web API. Browser state, lost UI connectivity, and API restarts must have no effect on the scheduling cadence or account protection. Have the supervisor restart the worker after a crash or host restart. Gate new orders on reconnection, reconciliation, a fresh signal, and current risk permission. Keep supervision active during market closures and risk pauses.
- Use a supervised master scheduler, a bounded signal computation pool, and one dedicated MT5 worker process per terminal/account. An account worker is the sole writer of trading requests for its account. Serialize access to each MT5 session. Enforce exclusive ownership by canonical terminal path, terminal data directory and server/login. Prevent split-brain on restart.
- Centralize signal computation only when inputs match. Cache by artifact hash, canonical instrument, feed identity, calendar, data revision/history fingerprint, completed-bar timestamp and runtime version. Share ratios across accounts only for verified budget-linear modules with identical inputs. Each worker independently validates feed, price, spread, lot sizing, currency conversion, margin, positions and risk.
- Maintain an independent, prioritized risk loop using account and market snapshots. Never wait for the next M1 bar, CPU-heavy Alpha evaluation or a browser request to trigger protection. Measure loop age and trigger-to-request latency. Detect stuck MT5 calls with a watchdog. If the master stops, forbid new exposure, keep local protection active where possible, and escalate failures externally through configurable alerts.
- Coordinate group exposure and cross-account no-hedging using canonical instrument IDs, current positions, pending orders and outstanding reservations. Serialize conflicting increases. Deny increases when group state is stale. Never make protective reductions depend on obtaining a fresh risk-increase reservation. Do not mirror orders or reverse one account just because another failed.

## 3. Data ownership and durable configuration

MT5 is authoritative for login/server, account currency, balance, equity, margin, ticks, symbol specifications, positions, pending orders, broker orders, deals, commissions, fees and swaps. A failed query or None is not an empty position list. Reconcile inconsistencies before permitting risk increases.

Store user configuration in human-readable, schema-versioned JSON files. Provide `config/global.json`, one file per profile under `config/profiles/`, validated examples and migrations. Provide a single writer, optimistic revision checks, atomic replacement, backup, audit history, worker acknowledgement and rollback. Reject stale concurrent edits. Never store plaintext passwords in JSON, logs or the UI. Prefer an already authenticated terminal or Windows-protected secret storage.

A profile pins a unique ID, name, approved terminal executable path on the Windows host, data path, expected server/login, currency, account mode, program and stage, original account capital, risk policy version, canonical-to-broker symbol mappings, execution mode and allocations. Each allocation pins its own stable allocation ID, artifact hash, initial budget, operator On or Off setting, and compounding policy. On makes the allocation eligible for execution when the worker and its prerequisites are ready. Compatibility, runtime health, and risk permission are backend checks. A strategy upgrade requires an explicit capital migration.

Use SQLite with transactions, durability, foreign keys, uniqueness constraints and migrations for derived or operational state. Include artifacts, import history, account/equity samples, risk-day baselines, high-water marks, persistent locks, request counters, targets, execution intents, broker orders and deals, contribution links, virtual portfolio positions, capital transfers, P&L ledger, reconciliation watermarks and audit events. Never treat SQLite as a substitute for reading current MT5 state. Use UTC internally, exact money/volume arithmetic and explicit rounding. Document backup and restore.

## 4. Frozen portfolio registry and contract

Support uploading multiple Python exports through the UI. Import is the operator's authorization for the exact version being uploaded. Store immutable originals by content hash outside the web root. Identical hashes are idempotent. A new hash creates a separate version and retains its own allocation settings. Archive anything referenced by positions or history.

For metadata previews, statically parse Python AST in a resource-limited low-privilege process. Extract only supported literal assignments and literal JSON strings passed to json.loads. Never import, eval or execute uploaded Python in the web server. Validate types, sizes, tree depth, IDs, graph edges, weights and metric ranges. Sanitize all text and diagram markup. The import records user intent. Lead the artifact through compatibility validation and load it only in an isolated signal worker with no trading credentials or MT5 access. A subprocess with the same OS privileges does not provide that isolation. Report missing compatibility or isolation as a technical execution blocker.

Read FROZEN_PLAN, ACCOUNT_CONFIG, ACCOUNT_LIMITS, RESEARCH_RESULTS, RESEARCH_ENVIRONMENT, PORTFOLIO_TREE, PORTFOLIO_DIAGRAM_SVG, EDGE_FUNCTIONS and VERIFICATION where present. Cross-check child calls and graph metadata. Render expandable nodes with ID, label, weight, operator, timeframe, parents and reused edges. Use an explicit verified broker instrument and feed mapping for each deployment.

Reference acceptance checks for the supplied export:

- ID `p_e8c496f237fcec520c91`. Five top-level branches at 20% each, target exposure 1×, rebalance every_open. Nine unique leaf signals, four OR composites and one nested vote. One leaf is reused. The EDGE_FUNCTIONS dictionary alone omits two directly called children.
- Development return about +69.901%, max DD −7.875%. Validation return +9.095%, max DD −6.987%, 302 sessions. Continuous through Validation +85.354%, max DD −7.875%.
- Show all stages supplied by the export, including Development, Validation, and Full History where present. Add separate historical results when the export supplies them or verification reproduces them. Label missing values **Unavailable**. Keep export metrics, reproduced backtest results, and actual broker fills distinct.

Define a versioned manifest and an adapter for this legacy export. Include dependency lock, dataset identity, instrument, source timezone, data fields, warm-up origin, spread units, calendar, allowed gaps, decision clock, signal expiry, budget linearity, exposure limits, evidence and validation fixtures.

## 5. Market data and signal calculation

Call the frozen interface exactly as designed.

```python
result = module.portfolio_entrypoint(completed_m1, as_of_open=T, allocated_equity=B)
```

Input is a sorted, unique, timezone-aware UTC DataFrame indexed by M1 bar open time, strictly before T. Columns are open, high, low, close, tickvol, vol, spread. Map MT5 tick_volume and real_volume correctly. Check finite values, OHLC consistency, valid units, duplicate timestamps, market sessions, freshness and missing bars. Exclude the current forming bar. The module creates its own marker. Do not add one twice or shift timestamps twice.

Validate open_utc, allocated_equity, net_target, gross_target and target_notional. For this export require finite values, abs(net) ≤ gross ≤ 1 within tolerance, and notional equal to B × net. Preserve flat component weights. A calculation failure is never a zero target. Stamp outputs with target ID, account scope, sequence, expiry, config revision, feed hash and artifact hash. Reject stale, duplicate, incomplete or mismatched batches.

Keep full-history calculation as the reference. This export includes long lookbacks and recursive indicators. Do not truncate to an arbitrary number of bars. Confirm sufficient MT5 history or a verified compatible archive, backfill gaps and check parity. Cache immutable input frames. Benchmark before introducing incremental calculation, shared memory or indicator caching. Require golden parity including restarts and corrected bars before enabling an optimization.

Use replay() as the frozen research reference, not the live account ledger. Read its actual output columns and cost model. The export's drawdown stop, margin model and unconfirmed financing assumptions do not define live broker rules.

## 6. Capital allocation and automatic compounding

Maintain an independent virtual investment account for each (profile_id, allocation_id). Its initial budget is funded once. Store immutable, idempotent cash-flow and P&L events.

```text
funded_capital = initial_budget + explicit_topups - explicit_withdrawals
book_capital = funded_capital + cumulative_realized_net_pnl
virtual_NAV = book_capital + current_attributed_unrealized_net_pnl
desired_budget = max(0, virtual_NAV)
target_notional = effective_budget * net_target
```

Default to mark-to-market compounding at each valid decision open to approximate the research equity-based sizing. Include attributable commissions, fees, swaps and financing exactly once. Replace current floating P&L on each valuation, never accumulate snapshots. When a position closes, transfer the realized result and clear the corresponding unrealized amount without double counting. Preserve P&L through restart, pause, re-enable and midnight. Make any alternative realized-only policy explicit, separately tested and disabled by default.

Example with no other funding or capacity constraints: 20,000 USD initial capital, +2,000 net realized P&L, no floating P&L gives a 22,000 budget. At 0.60 net target the target notional is 13,200. A subsequent 1,000 net loss leaves 21,000. Portfolio B does not receive portfolio A's profits. Never use total account growth as every portfolio's growth rate.

Enforce the owner's strict rule **sum of effective reserved budgets < latest MT5 balance**, including OFF allocations that retain a reservation. Check in the backend on create, edit, toggle, funding transfer, compounding, reconnection and immediately before any risk increase. Validate in integer currency units using currency_digits. Reject manual allocations at or above balance. Allow reductions that resolve an existing breach. OFF stops signal participation but keeps reserved capital by default. Releasing funds is a separate audited action after exposure and unresolved intents have been reconciled.

Handle the conflict between compounding and balance explicitly. Floating profit can increase virtual NAV without increasing broker balance. Preserve the ledger and uncapped NAV. Set capacity to fresh balance minus at least one currency unit of minimum precision and any configured additional reserve. If automatic growth exceeds capacity, proportionally cap effective budgets, round down and record deferred capital. Show the cap and reason. Restore capacity only after fresh checks. Never silently rewrite investment history. Block increased exposure on insufficient or uncertain capital, nonpositive NAV, stale balance, invalid FX or margin. Budget is a sizing input, not a guaranteed maximum loss.

The funding modal must show current NAV, capital transfers, actual and proposed effective budget, total reserved, remaining capacity, and applied cap. Show full-history evidence by default and list all supplied stages in **Research Results**. Where the Validation period is used for an estimate, label it explicitly. For 20,000 USD with this Validation period show approximately +1,819.01 USD and −1,397.48 USD. State that historical drawdown is measured from a peak. Calculate combined drawdown from a combined equity series.

## 7. Netting, portfolio attribution and execution

For each account and canonical symbol, aggregate signed portfolio notionals before rounding. Monitor both net exposure and gross contribution measures. Use verified instrument-specific contract size, price convention, account FX, tick value, volume minimum, maximum, step, volume limit, margin and supported filling mode. Use broker profit and margin calculations as cross-checks. Reject unknown instrument economics. Round toward zero where appropriate and explicitly track residuals.

Implement a deterministic virtual subledger for attribution. Record the pre-trade virtual holdings, proposed targets, internally offset deltas, residual external demand and actual fills. Match offsetting changes at a documented common mark, record paired internal transfers with zero net quantity, and allocate real fills among remaining same-side demands proportionally with deterministic rounding. Do not allocate unfilled quantities as broker executions. Allocate trading costs and overnight costs by a documented, reconcilable policy. Maintain an explicit unassigned/residual bucket and block new risk on unexplained discrepancies.

Example from flat: A targets +0.60 lot, B targets −0.20 lot. Only +0.40 lot is externally required. The log must link both contributions to the one actual broker deal, identify the 0.20 internal offset, and never invent a broker sell deal. Account-level broker P&L remains authoritative. Per-portfolio P&L is a derived attribution, clearly labeled. Verify conservation of virtual quantities, P&L, fees, cash and unallocated capital through partial fills, internal crosses, liquidation and restarts.

Follow position-driven reconciliation:

```text
compute target -> read actual positions and outstanding orders -> assess risk
-> compute executable delta -> journal intent -> send once -> observe MT5 -> reconcile
```

- Same direction increases are allowed after risk checks. Reduce by partial or full close, never by creating an opposite hedge. On hedging accounts identify the correct position ticket on every close. Respect FIFO and broker volume rules. On reversals close, verify flat with no conflicting pending requests, then revalidate the newest target and limits before opening the other side.
- Support netting and hedging account modes explicitly. Default to exclusive engine ownership of managed symbols. In a netting account, manual and automated positions in the same symbol may be inseparable. Detect mixed ownership, freeze increases and alert. Never guess or blindly flatten the whole account. Do not use magic/comment alone as proof of ownership.
- Disabling one portfolio removes its contribution and recomputes aggregate demand. This can increase net risk if it was offsetting another portfolio. Show a preview, run all limits, journal the transition and reconcile. Never close tickets merely because a portfolio toggle changed.
- No synthetic ticket splitting. No mandatory per-Alpha stop-loss or take-profit. Optional server-side emergency stops must be separately configured, tested and audited. Manual exits or protective-stop exits must not trigger immediate automatic reopening.

## 8. Account-level daily-loss protection

Global Config defaults to 4.5% of the account's start-of-day balance. The default risk timezone is Europe/Prague, with daylight saving time. Do not use a fixed UTC offset, local PC date or research data timezone as the risk clock. Apply independently to each account, not to each portfolio.

Let B0 be verified broker balance at the risk-day boundary, E current MT5 equity, and C verified net external non-trading cash flows since the boundary. For the internal rule:

```text
daily_net_pnl = E - B0 - C
daily_loss = max(0, -daily_net_pnl)
trigger = daily_loss >= B0 * 0.045
```

Use the configured rate rather than a hardcoded constant. Reconcile against all account activity, including manual trades, signed realized results, commissions, fees, swap and current floating P&L on all open positions, including overnight positions. Do not add floating P&L to equity again. Verify credit, payouts and exceptional adjustments separately. Do not infer intraday safety from incomplete history. Recover baselines and locks durably or fail closed.

Build separate versioned account-program rules. Confirm current applicable FTMO CFD terms from official sources for the actual product, account stage and exceptions. Distinguish original capital, midnight balance, daily equity floor, static or trailing maximum loss, reset rules, trading restrictions, market breaks, news windows and request limits. Do not assume every account has the same loss limit. Expose formula, source, version, effective date and safety buffer. Use the strictest applicable equity floor including configured buffers. Never let the internal 4.5% weaken a stricter contract rule. Missing verified rules must block live arming.

At or beyond the effective trigger, implement this persistent, account-scoped sequence:

1. Atomically latch DAILY_LOCK with account, risk date, snapshot, threshold, reason and policy version. Invalidate old targets and risk-increase permissions. All normal requests must recheck the lock immediately before sending.
2. Enter FLATTENING. Cancel all engine-owned working orders, including pending entries. Reconcile in-flight requests and watch for late fills. Prioritize closing known managed exposure across every symbol using actual tickets and valid broker operations. Do not wait for another Alpha cycle. Do not use a new opposite position as a substitute for closing.
3. Re-read positions, active orders and deal history after each outcome. Handle partial closes, market closure, disconnection, prohibition windows, rejects, unknown results, dust and late fills. Use bounded backoff with continuous supervision, reserve emergency request capacity and raise persistent alerts. Do not send duplicate close requests or reverse an already closed position. Never bypass broker or program restrictions.
4. Enter PAUSED_UNTIL_RESET only when all managed positions and working orders are verified gone and nothing unresolved can reintroduce exposure. Otherwise stay visibly locked in FLATTENING or RECOVERY_REQUIRED, show remaining quantities and keep attempting safe reconciliation. Never display “flat” on an API error. Report any remaining external risk separately.
5. Preserve the user's ON/OFF settings. Recovery of equity, restarting the app, editing global settings or toggling a portfolio must not clear the day's lock. A different account continues subject to its own limits and group constraints.
6. At the next valid risk-day boundary, re-establish B0, verify completion of liquidation, remaining floating P&L, program floors, connection, identity, data freshness, ownership, budget, group limits, other locks and the newest target. Automatically resume only previously enabled portfolios if all checks pass. Do not replay missed trades. Never clear manual kill switches, unresolved liquidation, permanent program breaches or ownership conflicts automatically.

Enforce account drawdown and portfolio drawdown limits with defined high-water marks and cash-flow handling, account and group gross/net exposure caps, per-symbol and per-allocation limits, margin and free-margin guards, spread and market-data age limits, trade-request budgets and emergency reserves. Track rejected, modified and canceled trade requests as well as fills. Explain which limits block increases, which require reduction and which require a persistent lock. Rebalance thresholds must not prevent protective liquidation. Show per-rule decisions and test simultaneous triggers.

Add separate controls for pause increases, flatten managed exposure, account kill switch and global emergency stop. Require explicit authenticated confirmation for manual destructive actions. The preconfigured automatic daily protection must never wait for a browser confirmation. Explain that gaps, latency, outages and execution restrictions can cause losses beyond the trigger.

## 9. Execution integrity, failures and restart

Use a small durable intent journal, not a per-strategy order state machine. Persist intent ID, account, symbol, pre-send actual, desired, signed delta, revision, target ID, timestamps, ownership and risk decision before sending. Record broker request/order/deal references, retcodes and observed results. Enforce at most one unresolved conflicting mutation per account/symbol. A PREPARED record after a crash may already have been sent.

A missing response is not a rejection. For timeout, partial fill, placed-but-not-filled, disconnect or crash, inspect positions, active orders, historical orders and deals with an overlapping time window and deduplication. Never retry an old trade blindly. Block conflicting new actions until evidence resolves the ambiguity or an operator reconciles it. Handle requotes, insufficient margin, unsupported filling, market closure and throttling by category. No exactly-once claims.

On startup restore durable locks and capital first, verify identity, reconcile unknown intents and ledger, synchronize data, discard stale targets, calculate the latest valid target, then consider trading. Design recovery for disk full, database failures, hung terminals, independent worker crashes, master restart and whole-machine reboot. Provide a documented emergency procedure when automation cannot act.

## 10. Web administration in English

Build a responsive operator interface with readable financial tables, searchable filters, clear units, and keyboard-accessible controls. Show the account type, connection status, server/login, source timestamps, allocation On or Off setting, execution state, and current lock reason. Use the workspace account selector on account-scoped views. Portfolios, Accounts, and Historical Replay have their own page context. Historical Replay binds data to the terminal chosen in its source form.

1. **Overview** — account selector, all-account overview, balance, equity, floating and realized P&L, free margin, margin level, daily loss used/remaining, current and max drawdown, reserved capital and active portfolios. Interactive equity and drawdown charts with date filters and tooltips. Persist observed MT5 equity samples and high-water marks. Mark data gaps and cash-flow events. Label reconstructed balance series separately from sampled equity.
2. **Accounts** — add and edit a Windows terminal path. Detect the account in a dedicated worker, confirm expected server/login, configure program rules and mappings, test the connection, and show worker health. Reject duplicates, unexpected account changes and arbitrary executable paths. Account detection sends no orders.
3. **Portfolios** — import, validate, inspect, version, compare, archive and view deployment usage. Show each account on the card and in the detail dialog with its capital, allocation switch, monitor heartbeat, and execution status. Include verification evidence for all stages and a zoomable, draggable diagram. Close the detail dialog through its Close button.
4. **Capital Allocation** — per-account assignments, On or Off switch, funding modal, historical scenarios, initial capital, cumulative and floating P&L, current NAV, reserved/effective/deferred budgets, percentages, remaining balance and target/actual/delta preview. Explain disabled allocations, compounding and lock reasons.
5. **Trade History** — filter by account, portfolio, artifact, symbol, date, direction, status and ticket. Drill from actual deal to intent, portfolio contributions, internal offsets, target, actual before/after, lot, price, slippage, commission, fee, swap, P&L and retcode. Separate rejected/unknown intents, manual activity and internal transfers from actual executions. Provide CSV export.
6. **Global Config & Risk** — default daily percentage, timezone, program-specific overrides, exposure, margin, drawdown, stale-data thresholds, request budgets, rebalance thresholds, alerts and emergency controls. Show the effective formula and binding limit for each account, lock history, residual exposure and next eligible reset. Add an isolated what-if calculator that never changes live equity.
7. **System Health** — separate the terminal monitor heartbeat from the per-account, per-portfolio execution heartbeat. Report the last checked terminal state, last processed bar and target, latency, missing history, unresolved requests, reconciliation drift, and configuration acknowledgement.

Use authenticated backend APIs with documented schemas and revision handling. Provide real-time updates via SSE or WebSockets with reconnect and full-state refresh. Bind to loopback by default. Protect write endpoints, sessions, file paths and uploads. Use appropriate authorization, CSRF protection and audit logs. Do not expose MT5 credentials, arbitrary code execution or privileged filesystem browsing. Keep simulation and real account data in separate storage namespaces.

## 11. Execution backtest, performance and verification

Build an offline execution simulator that reuses the production allocation, risk, sizing, attribution and reconciliation logic with a replaceable clock and broker. Keep it distinct from frozen research replay. Model lot rounding, spread, fees, financing, slippage, delays, partial fills, outages, risk locks and rebalance thresholds. Report return, max DD, turnover, request count, time out of target, tracking error and reasons for divergence. Do not claim M1-only tests establish intraminute risk safety.

Provide repeatable automated tests for at least these cases:

- Supplied metadata, graph and metrics. Duplicate hash, same ID/new version, malformed or oversized upload, malicious top-level Python and unsafe SVG. Upload must never execute Python.
- Signal prefix parity against replay at many timestamps, exact completed-candle timing, timezone/DST, gaps, corrections, warm-up, restart and full-history vs optimized output. Check original archived results only if the real dataset and fixtures exist. Never invent missing evidence.
- Two profiles with independent login, budgets, costs, contract sizes and feeds. Duplicate path/login, accidental account switch, stale snapshot and concurrent UI writes.
- Strict budget boundary with 100,000 balance. At two decimals allow 99,999.99 if no extra reserve, reject 100,000 and above. Include reserved OFF portfolios. Recheck after balance declines and compounding. Test floating gains above capacity, explicit deposits/withdrawals, duplicate broker events and restart without double counting.
- Capital reinvestment, realized/unrealized transition, shared-symbol offsets, same-direction fills, partial closes, attribution conservation, foreign positions, netting/hedging modes, lot residuals and close-before-reverse.
- B0 = 100,000, realized net = −1,800 and floating = −2,699.99. No internal lock yet. At −2,700 trigger exactly, cancel pending, close all managed symbols, verify flat, preserve manual positions, keep account B unaffected and reject new exposure for the rest of the day. Use an example policy with no earlier binding floor. Separately test a stricter program floor triggering first.
- Crash before/after send, lost ACK after successful fill, partial liquidation, market closure, late fill after cancellation, failed history query, restart mid-flatten, equity recovery before midnight and a new day while still unresolved. No duplicate execution, premature re-entry or false success. Verify DST resets, overnight loss, manual kill switch persistence and successful automatic next-day resumption.
- UI end-to-end flows from profile creation through upload, graph inspection, budget validation, toggles, logs and simulated emergency liquidation. Include desktop and mobile layouts. Run browser tests when available.
- Benchmark 1, 10, 50 and 100 modules where feasible. Report actual hardware, workload, memory, CPU, p50/p95/p99 latency, missed deadlines and risk-loop responsiveness. Clearly distinguish measured results from estimates. No arbitrary warm-up reduction to meet a speed target.

## 12. Implementation sequence and definition of done

Work in reviewable increments. After each milestone run the relevant checks and continue to the next milestone without waiting for routine confirmation.

1. Inspect inputs, document architecture and interfaces, add config, migrations, fake broker, clock and reproducible development setup.
2. Implement real MT5 connectivity, process supervision, account snapshots, health, profiles and dashboard.
3. Implement static portfolio registry, versioning, evidence viewer, graph and the signal adapter contract.
4. Implement compounding, attribution, allocation, risk rules and persistent emergency liquidation against the simulator.
5. Connect the verified live feed to the scheduled portfolio adapter, sizing, risk guard and MT5 execution worker. Reconcile broker orders and deals, publish per-allocation heartbeats, and verify execution and recovery with broker fixtures and fault injection.
6. Complete the operator UI, API security, audit, alerts, automated tests, benchmarks and Windows runbooks.

Deliver source, pinned dependencies, example JSON, database migrations, offline test fixtures, Windows PowerShell setup/start/stop scripts, test commands and an English README. Document MT5 terminal preparation, service/session requirements, profile onboarding, import and compatibility validation, monitoring, safe shutdown, recovery, rollback and manual intervention.

Production acceptance requires continuous portfolio cycles while the browser is open and closed, and through a web API restart. Verify supervised recovery after a worker crash or host restart before accepting new orders. Acceptance also requires a verified MT5 feed, a processed portfolio target, an attributed and reconciled broker fill, and a working risk lock and recovery test. Record the evidence in the acceptance matrix. Use an explicitly approved account and test order for broker execution validation. Keep unattended automation disarmed while required evidence is missing.
