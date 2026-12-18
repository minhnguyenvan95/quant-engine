# Acceptance Matrix

The production target is continuous portfolio execution on real MT5 accounts whether the browser is open or closed. Execution and risk supervision must continue through web API restarts, with recovery after a worker or Windows restart. Current broker integration supports background account monitoring and confirmed manual orders. Automated portfolio deployment remains incomplete.

| Area | Implemented | Remaining |
|---|---|---|
| Research export | Original Python export, SHA-256 check, and sample signal consistency checks. | Compare the complete replay with the original dataset. |
| Processes | Periodic MT5 updates with separate workers and locks per terminal, data directory, and login. The monitor heartbeat comes from background checks. | A live scheduler and protection process independent of the web server, with Windows startup, supervision, and tested recovery. |
| Configuration | Versioned JSON, optimistic revisions, backups, and an SQLite audit trail. | Recovery drills for interrupted or failed configuration writes. |
| Registry | Import records the operator's authorization for the exact export hash. The registry inspects metadata statically and retains immutable export identities and the portfolio diagram. | Validate execution compatibility for additional export revisions. |
| Signals | The bundled strategy adapter validates inputs and stamps simulated targets with history fingerprints, target IDs, and expiry. | Load compatible imported exports in an isolated scheduled runtime, validate contract mappings and broker history, and calculate live targets. |
| Capital | MT5 allocations use verified balances and account currency precision. On and Off are operator settings. Simulation tracks separate NAV and P&L. | Reconcile broker fills and calculate effective capital and compounding for each live allocation. |
| Execution | Manual buy, sell, and close orders against the selected real MT5 account. Orders are checked and journaled before sending. | Automated portfolio execution and verification of actual order fills in an approved broker session. |
| Risk | The Prague day reset and verified daily loss restrict manual entries. Offline checks cover liquidation behavior against a fake broker. | FTMO program verification, active automated liquidation on MT5, and latency measurements. |
| Recovery | The order journal prevents duplicate sends. Exact matches in MT5 trade history can resolve uncertain fills. | Broader recovery drills for broker timeouts, partial fills, and host failures. |
| Web | English UI for accounts, equity, drawdown, portfolios, trade history, risk, replay, and manual orders. Portfolio cards show separate allocation and background MT5 status per account. | A per-allocation execution heartbeat with last processed bar, target, and broker reconciliation. Multiple users, emergency controls, and an exportable order journal. |
| Verification | 72 offline Python checks, including confirmed order submission, invalid inputs, and lost acknowledgments. Desktop and mobile browser smoke checks passed. The background monitor was observed updating both configured real accounts. | Broker fill verification and an unattended end-to-end run for an approved strategy. |
| Operations | [README](../README.md), example configuration, real MT5 connectivity on Windows, and a separate simulation workspace for tests. | Windows service installation and operational acceptance drills for unattended execution and recovery. |
