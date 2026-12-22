"use strict";

const byId = (id) => document.getElementById(id);
const number = (value, digits = 2) => new Intl.NumberFormat("en-US", {
  maximumFractionDigits: digits, minimumFractionDigits: digits,
}).format(value);
const money = (value) => number(value) + " USD";
const percent = (value) => number(value) + "%";
const DISPLAY_ZONE = "GMT+7";
const DISPLAY_OFFSET_MS = 7 * 60 * 60 * 1000;
const accountSelect = byId("account");
const state = {
  account: null, accounts: [], profiles: [], portfolios: [], page: "overview", selected: null, replay: null,
  live: new Map(), globalRisk: null, detectedProfile: null,
};
const LIVE_POLL_MS = 15000;
const LIVE_STALE_MS = 45000;
const DISPLAY_MAX_AGE_MS = 120000;
const LIVE_PAGES = new Set(["overview", "fills", "risk"]);
const CACHED_DISPLAY_PAGES = new Set(["overview", "fills"]);
const pendingTrades = new Set();
const BUY_SELL = { 0: "Buy", 1: "Sell" };
const ORDER_TYPES = {
  ...BUY_SELL, 2: "Buy Limit", 3: "Sell Limit", 4: "Buy Stop", 5: "Sell Stop",
  6: "Buy Stop Limit", 7: "Sell Stop Limit", 8: "Close By",
};

function displayIso(stamp) {
  const instant = typeof stamp === "string" ? stamp.replace(/^(\d{4}-\d{2}-\d{2}) /, "$1T") : stamp;
  const shifted = new Date(new Date(instant ?? NaN).getTime() + DISPLAY_OFFSET_MS);
  return Number.isFinite(shifted.getTime()) ? shifted.toISOString() : null;
}

function gmt7(stamp, seconds = false) {
  return displayIso(stamp)?.slice(0, seconds ? 19 : 16).replace("T", " ") ?? "—";
}

function displayTimeToUtc(value) {
  const stamp = new Date(/(?:Z|[+-]\d{2}:\d{2})$/i.test(value) ? value : value + "+07:00");
  if (!Number.isFinite(stamp.getTime())) throw new Error("Enter a valid date and time in GMT+7.");
  return stamp.toISOString();
}

function displayMessage(message) {
  return String(message ?? "").replace(/\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})(?: UTC\b)?/g,
    (stamp) => `${gmt7(stamp.replace(/ UTC$/, "").replace(" ", "T"), true)} ${DISPLAY_ZONE}`);
}

function mt5Money(value, currency) {
  return Number.isFinite(value) ? [number(value), currency].filter(Boolean).join(" ") : "—";
}

function mt5Number(value, digits = 2) {
  return Number.isFinite(value) ? number(value, digits) : "—";
}

function mt5Time(seconds, milliseconds, full = false) {
  const timestamp = Number(milliseconds) > 0 ? Number(milliseconds) : Number(seconds) * 1000;
  return Number.isFinite(timestamp) && timestamp > 0 && timestamp <= 8640000000000000
    ? new Date(timestamp).toISOString().slice(0, full ? 19 : 16).replace("T", " ") : "—";
}

function mt5Type(value, labels) {
  return labels[value] ?? (value == null ? "—" : "Type " + value);
}

function brokerMode(value) {
  return { real: "Real Account", demo: "MT5 Demo Account", contest: "MT5 Contest Account" }[value] ?? "MT5 Account";
}

function toMinorUnits(value, digits) {
  const [whole, fraction = "", ...rest] = String(value).split(".");
  if (rest.length || !/^[0-9]+$/.test(whole) || !/^[0-9]*$/.test(fraction) || fraction.length > digits) return null;
  return BigInt(whole + fraction.padEnd(digits, "0"));
}

function allocationTotal(profile, digits, excludedHash) {
  return (profile.allocations ?? []).filter((row) => row.sha256 !== excludedHash).reduce(
    (total, row) => total + (toMinorUnits(row.initial_budget, digits) ?? 0n), 0n,
  );
}

function balanceMinor(account, digits) {
  return Number.isFinite(account?.balance) && account.balance >= 0 ? toMinorUnits(account.balance.toFixed(digits), digits) : null;
}

function displayMinor(value, digits, currency) {
  return value == null ? "—" : number(Number(value) / (10 ** digits), digits) + " " + currency;
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function status(message, error = false) {
  const area = byId("status");
  area.textContent = displayMessage(message);
  area.classList.toggle("error", error);
  area.hidden = !message;
}

async function api(path, { data, file, headers = {} } = {}) {
  const write = data !== undefined || file !== undefined;
  const init = { headers: { ...headers } };
  if (write) {
    init.method = "POST";
    init.headers["X-Quant-Engine"] = "1";
    init.headers["Content-Type"] = file ? "application/octet-stream" : "application/json";
    init.body = file || JSON.stringify(data);
  }
  const response = await fetch(path, init);
  const body = await response.json();
  if (!response.ok) throw new Error(displayMessage(body.error || "No data received."));
  return body;
}

async function perform(control, action) {
  if (control) control.disabled = true;
  status("");
  try {
    await action();
  } catch (error) {
    status(error.message || "The operation could not be completed.", true);
  } finally {
    if (control) control.disabled = false;
  }
}

function button(text, action) {
  const result = element("button", text, "secondary");
  result.type = "button";
  result.addEventListener("click", () => perform(result, action));
  return result;
}

function closePortfolioDialog() {
  const dialog = byId("portfolio-detail");
  if (dialog.open) dialog.close();
  state.selected = null;
}

function table(headers, rows, empty = "No data available.") {
  if (!rows.length) return element("p", empty, "muted");
  const layout = element("div", undefined, "table-wrap");
  const grid = element("table");
  const heading = grid.createTHead().insertRow();
  headers.forEach((header) => {
    const cell = element("th", header);
    cell.scope = "col";
    heading.append(cell);
  });
  const body = grid.createTBody();
  rows.forEach((row) => {
    const line = body.insertRow();
    row.forEach((value) => {
      const cell = line.insertCell();
      if (value instanceof Node) cell.append(value);
      else cell.textContent = value;
    });
  });
  layout.append(grid);
  return layout;
}

function details(target, rows) {
  target.replaceChildren(...rows.map(([label, value]) => {
    const row = element("div");
    row.append(element("dt", label), element("dd", value));
    return row;
  }));
}

function metrics(target, rows) {
  target.replaceChildren(...rows.map(([label, value, note]) => {
    const card = element("div", undefined, "metric");
    card.append(element("span", label), element("strong", value, value[0] === "-" ? "negative" : ""));
    if (note) card.append(element("small", note));
    return card;
  }));
}

function accountPath(action = "") {
  return "/api/accounts/" + accountSelect.value + action;
}

function profileValue(profile) {
  return "mt5:" + profile.id;
}

function liveProfile() {
  return state.profiles.find((profile) => profileValue(profile) === accountSelect.value);
}

function accountGroup(label, options) {
  const group = element("optgroup");
  group.label = label;
  group.append(...options);
  return group;
}

function keepCurrentAccounts(current, received) {
  const previous = new Map(current.map((account) => [account.id, account]));
  return received.map((account) => previous.get(account.id)?.revision > account.revision ? previous.get(account.id) : account);
}

async function loadAccounts(wanted) {
  const selected = wanted || accountSelect.value;
  const [profiles, accounts] = await Promise.all([api("/api/mt5/profiles"), api("/api/accounts")]);
  state.profiles = keepCurrentAccounts(state.profiles, profiles);
  state.accounts = keepCurrentAccounts(state.accounts, accounts);
  const connected = profiles.filter((profile) => profile.broker_trade_mode === "real");
  const other = profiles.filter((profile) => profile.broker_trade_mode !== "real");
  const mt5 = [...connected, ...other];
  const groups = [];
  if (mt5.length) groups.push(accountGroup("MetaTrader 5", mt5.map((profile) => (
    new Option([profile.name, profile.server, profile.connection_configured === false && "Setup required"]
      .filter(Boolean).join(" · "), profileValue(profile))
  ))));
  if (accounts.length) groups.push(accountGroup("Simulation", accounts.map((account) => new Option(account.name, account.id))));
  accountSelect.replaceChildren(...groups);
  const selectionExists = Array.from(accountSelect.options).some((option) => option.value === selected);
  const defaultProfile = mt5.find((profile) => profile.connection_configured !== false);
  const defaultValue = defaultProfile ? profileValue(defaultProfile) : accounts[0]?.id ?? accountSelect.options[0]?.value;
  accountSelect.value = selectionExists ? selected : defaultValue ?? "";
  await loadDashboard();
}

async function loadDashboard() {
  const selected = accountSelect.value;
  const profile = liveProfile();
  if (profile) {
    render();
    if (LIVE_PAGES.has(state.page)) await refreshLive(profile, CACHED_DISPLAY_PAGES.has(state.page));
    if (liveProfile()?.id === profile.id && !LIVE_PAGES.has(state.page)) render();
    return;
  }
  if (!selected) return;
  if (state.account?.id !== selected) state.account = null;
  render();
  const data = await api(accountPath());
  if (selected !== accountSelect.value) return;
  updateSimulationAccount(data);
  render();
}

function refreshLive(profile, displayOnly = false) {
  const view = state.live.get(profile.id) ?? { snapshot: null, error: "", pending: false };
  if (view.pending) return view.request;
  state.live.set(profile.id, view);
  if (profile.connection_configured === false) {
    view.error = "Configure an approved terminal path and an MT5 data directory to connect this profile.";
    if (LIVE_PAGES.has(state.page)) render();
    return;
  }
  view.pending = true;
  if (liveProfile()?.id === profile.id && LIVE_PAGES.has(state.page)) render();
  const base = mt5ProfilePath(profile);
  const snapshotRequest = displayOnly ? api(base + "/display") : api(base + "/dashboard", { data: {} });
  const archiveRequest = state.page === "fills" ? api(base + "/trade-history").catch(() => null) : null;
  view.request = Promise.all([snapshotRequest, archiveRequest])
    .then(([response, history]) => {
      if (history) view.tradeArchive = history.archive;
      view.snapshot = displayOnly ? response.snapshot : response;
      view.cached = displayOnly || response.snapshot_source === "monitor_cache";
      view.connectionStatus = displayOnly ? response.connection_status : undefined;
      view.error = view.snapshot ? "" : "No MT5 snapshot is available within the last 2 minutes.";
      clearTimeout(view.expiry);
      const age = Date.now() - Date.parse(view.snapshot?.account?.observed_at);
      if (Number.isFinite(age) && age < DISPLAY_MAX_AGE_MS) {
        view.expiry = setTimeout(() => {
          if (liveProfile()?.id === profile.id && CACHED_DISPLAY_PAGES.has(state.page)) render();
        }, DISPLAY_MAX_AGE_MS - age);
      }
    })
    .catch((error) => { view.error = error.message || "No data received from MT5."; })
    .finally(() => {
      view.pending = false;
      if (liveProfile()?.id === profile.id && LIVE_PAGES.has(state.page)) render();
    });
  return view.request;
}

function displaySnapshot(view) {
  return Date.now() - Date.parse(view.snapshot?.account?.observed_at) < DISPLAY_MAX_AGE_MS ? view.snapshot : null;
}

function showLiveSource(target, view = {}, display = false) {
  const lastStamp = view.snapshot?.account?.observed_at;
  const observed = lastStamp ? `${gmt7(lastStamp)} ${DISPLAY_ZONE}` : "";
  const stale = lastStamp && Date.now() - Date.parse(lastStamp) >= (display ? DISPLAY_MAX_AGE_MS : LIVE_STALE_MS);
  const monitorStatus = view.connectionStatus;
  const unhealthy = monitorStatus && !["ok", "on_demand"].includes(monitorStatus);
  const delayed = view.error || stale || unhealthy;
  const details = view.error || (stale ? (display ? "MT5 snapshot expired after 2 minutes." : "MT5 data is more than 45 seconds old.")
    : unhealthy ? `MT5 monitor: ${monitorStatus}. Showing the last cached snapshot.` : "");
  target.classList.toggle("alert", Boolean(delayed));
  if (delayed) {
    target.textContent = observed ? details + " Last synced at " + observed + "." : details;
  } else if (observed) {
    target.textContent = (view.cached ? "Cached MT5 snapshot · " : "Live MT5 data · ") + observed;
  } else {
    target.textContent = "Connecting to MT5…";
  }
}

function liveOverview(profile, view) {
  const snapshot = displaySnapshot(view);
  const account = snapshot?.account;
  byId("live-title").textContent = profile.name;
  byId("live-identity").textContent = [account?.login ?? profile.login, account?.server ?? profile.server,
    account?.currency ?? profile.currency].filter(Boolean).join(" · ");
  byId("live-mode").textContent = brokerMode(account?.broker_trade_mode ?? profile.broker_trade_mode);
  byId("live-refresh").disabled = Boolean(view.pending);
  showLiveSource(byId("live-source"), view, true);
  const currency = account?.currency;
  const connected = account && !view.error && Date.now() - Date.parse(account.observed_at) <= LIVE_STALE_MS;
  const trading = connected && snapshot.manual_trading;
  const busy = pendingTrades.has(profile.id);
  const tradeForm = byId("live-trade-form");
  tradeForm.querySelector("button").disabled = busy || !trading?.can_open;
  byId("live-trade-status").textContent = busy ? "Waiting for the MT5 order result…" : !connected
    ? "Waiting for a current MT5 connection."
    : !trading?.can_close ? "Enable Algo Trading and Python trading in the connected real MT5 terminal."
    : trading.can_open ? "Orders are sent to the selected real account after confirmation."
    : snapshot.daily_risk?.reason ?? "New orders are blocked by the account risk policy.";
  metrics(byId("live-metrics"), [
    ["Balance", mt5Money(account?.balance, currency)],
    ["Equity", mt5Money(account?.equity, currency)],
    ["Floating P&L", mt5Money(account?.profit, currency)],
    ["Free Margin", mt5Money(account?.margin_free, currency)],
  ]);
  let peak = 0;
  const history = (snapshot?.equity_history ?? []).filter((point) => Number.isFinite(point.equity)).slice(-500)
    .map((point) => {
      peak = Math.max(peak, point.equity);
      return { ...point, drawdown: peak > 0 ? (point.equity / peak - 1) * 100 : 0 };
    });
  byId("live-chart-empty").hidden = Boolean(history.length);
  equityCharts("live-equity-chart", "live-drawdown-chart", history, currency ?? profile.currency);

  const allocations = (profile.allocations ?? []).map((row) => [
    row.portfolio_id ?? row.sha256.slice(0, 14), mt5Money(Number(row.initial_budget), currency ?? row.currency),
    row.enabled ? "Enabled" : "Disabled · Capital reserved",
  ]);
  byId("live-allocation-summary").replaceChildren(table(
    ["Portfolio", "Reserved Capital", "Allocation Status"], allocations, "This account has no capital allocations.",
  ));

  const positions = snapshot?.positions;
  const orders = snapshot?.orders;
  byId("live-position-count").hidden = !Array.isArray(positions);
  byId("live-order-count").hidden = !Array.isArray(orders);
  byId("live-position-count").textContent = positions?.length ?? "";
  byId("live-order-count").textContent = orders?.length ?? "";
  const positionRows = (positions ?? []).map((row) => {
    const close = button("Close Position", () => submitLiveOrder(profile, {
      action: "close", symbol: row.symbol, ticket: row.ticket, volume: String(row.volume),
    }));
    close.disabled = busy || !trading?.can_close || !row.ticket;
    return [
    row.ticket ?? "—", row.symbol || "—", mt5Type(row.type, BUY_SELL), mt5Number(row.volume),
    mt5Number(row.price_open, 5), mt5Number(row.price_current, 5), mt5Money(row.profit, currency),
      mt5Money(row.swap, currency), close,
    ];
  });
  byId("live-positions").replaceChildren(table(
    ["Ticket", "Symbol", "Side", "Lots", "Open Price", "Current Price", "P&L", "Swap", "Action"], positionRows,
    positions ? "No open positions." : "Open positions are unavailable.",
  ));
  const orderRows = (orders ?? []).map((row) => [
    row.ticket ?? "—", row.symbol || "—", mt5Type(row.type, ORDER_TYPES),
    mt5Number(row.volume_current ?? row.volume_initial), mt5Number(row.price_open, 5),
    gmt7(row.time_setup_utc, true),
  ]);
  byId("live-orders").replaceChildren(table(
    ["Ticket", "Symbol", "Order Type", "Lots Remaining", "Order Price", "Time (GMT+7)"], orderRows,
    orders ? "No pending orders." : "Pending orders are unavailable.",
  ));
}

async function submitLiveOrder(profile, order) {
  if (pendingTrades.has(profile.id) || liveProfile()?.id !== profile.id) return;
  const action = order.action === "close" ? `Close position #${order.ticket}` : order.action === "buy" ? "Buy" : "Sell";
  if (!window.confirm(`${action} · ${order.volume} lots · ${order.symbol}\nReal MT5 account ${profile.login} · ${profile.server}`)) return;
  const id = crypto.randomUUID().replaceAll("-", "");
  pendingTrades.add(profile.id);
  render();
  try {
    const result = await api(`/api/mt5/profiles/${profile.id}/market-orders`, { data: {
      ...order, id, revision: profile.revision, confirmed: true,
    } });
    if (result.status === "DONE" || result.status === "PARTIAL") {
      const fill = result.status === "DONE" ? "Filled" : "Partially filled";
      status(`${fill} · ${result.volume} lots · MT5 order #${result.order}`);
    } else if (result.status === "REJECTED") {
      status(result.message ?? `MT5 rejected the order (code ${result.retcode}).`, true);
    } else {
      status("The fill is unconfirmed. Check orders and trade history in MT5 before trying again.", true);
    }
  } finally {
    pendingTrades.delete(profile.id);
    await refreshLive(profile);
    render();
  }
}

byId("live-trade-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const profile = liveProfile();
  if (!profile) return;
  const fields = new FormData(event.currentTarget);
  perform(null, () => submitLiveOrder(profile, {
    action: fields.get("side"), symbol: fields.get("symbol").trim(), volume: fields.get("volume"),
  }));
});

function liveFills(view) {
  const snapshot = displaySnapshot(view);
  const account = snapshot?.account;
  byId("fill-heading").textContent = "MT5 Trade History";
  byId("fill-time-source").textContent = "MT5 · GMT+7";
  const banner = byId("fill-source");
  banner.hidden = false;
  byId("live-fill-filters").hidden = false;
  showLiveSource(banner, view, true);
  const archiveAge = Date.now() - Date.parse(view.tradeArchive?.history_to_utc);
  const archive = archiveAge >= 0 && archiveAge < DISPLAY_MAX_AGE_MS ? view.tradeArchive : null;
  const history = archive ?? snapshot;
  const since = archive ? archive.deals.at(-1)?.time_utc : history?.history_from_utc;
  if (history?.history_to_utc) banner.textContent += (archive ? " · Full account history" : " · Recent deals") +
    (since ? ` since ${gmt7(since)} ${DISPLAY_ZONE}` : "");
  const query = byId("live-fill-search").value.trim().toLocaleLowerCase("en-US");
  const side = byId("live-fill-side").value;
  const from = byId("live-fill-start").value;
  const to = byId("live-fill-end").value;
  const deals = (history?.deals ?? []).filter((row) => {
    const date = mt5Time(row.time, row.time_msc).slice(0, 10);
    const matchesQuery = [row.symbol, row.ticket, dealPortfolio(row)].some((item) =>
      String(item ?? "").toLocaleLowerCase("en-US").includes(query));
    const matchesSide = !side || (side === "other" ? ![0, 1].includes(row.type) : String(row.type) === side);
    return matchesQuery && matchesSide && (!from || date >= from) && (!to || date <= to);
  });
  const pageSize = 100;
  const filter = JSON.stringify([query, side, from, to]);
  const totalPages = Math.max(1, Math.ceil(deals.length / pageSize));
  view.fillPage = view.fillFilter === filter ? Math.min(view.fillPage ?? 0, totalPages - 1) : 0;
  view.fillFilter = filter;
  const start = view.fillPage * pageSize;
  const rows = deals.slice(start, start + pageSize).map((row) => [
    mt5Time(row.time, row.time_msc, true), gmt7(row.time_utc, true), row.ticket ?? "—", row.symbol || "—",
    mt5Type(row.type, { ...BUY_SELL, 2: "Balance Adjustment", 3: "Credit", 4: "Fee", 7: "Commission" }),
    mt5Number(row.volume), mt5Number(row.price, 5), mt5Money(row.profit, account?.currency),
    mt5Money(row.commission, account?.currency), mt5Money(row.swap, account?.currency), mt5Money(row.fee, account?.currency),
    dealPortfolio(row),
  ]);
  byId("fill-list").replaceChildren(table(
    ["MT5 Time", "GMT+7", "Ticket", "Symbol", "Type", "Lot", "Fill Price", "P&L", "Commission", "Swap", "Other Fees", "Portfolio"], rows,
    history?.deals ? "No trades match the filters." : "Trade history is unavailable.",
  ));
  const navigation = byId("live-fill-navigation");
  const previous = button("Previous", () => { view.fillPage -= 1; liveFills(view); });
  const next = button("Next", () => { view.fillPage += 1; liveFills(view); });
  previous.disabled = view.fillPage === 0;
  next.disabled = view.fillPage + 1 >= totalPages;
  navigation.replaceChildren(previous, element("span", `${start + 1}–${Math.min(start + pageSize, deals.length)} of ${deals.length}`), next);
  navigation.hidden = deals.length <= pageSize;
}

function dealPortfolio(row) {
  const allocations = row.portfolio_allocations ?? [];
  if (!allocations.length) return row.verified_portfolio_id || "Unassigned";
  return allocations.map(({ portfolio_id, sha256, allocation_id, lots }) => {
    const name = portfolio_id || sha256?.slice(0, 12) || allocation_id;
    const volume = new Intl.NumberFormat("en-US", { maximumFractionDigits: 10 }).format(Math.abs(lots));
    return `${name} (${volume} lot)`;
  }).join(" · ");
}

function liveRisk(view) {
  const account = view.snapshot?.account;
  const currency = account?.currency;
  const risk = view.snapshot?.daily_risk;
  const readiness = view.snapshot?.execution_readiness;
  showLiveSource(byId("risk-live-source"), view);
  details(byId("live-risk-balances"), [
    ["Equity", mt5Money(account?.equity, currency)],
    ["Used Margin", mt5Money(account?.margin, currency)],
    ["Free Margin", mt5Money(account?.margin_free, currency)],
    ["Margin Level", Number.isFinite(account?.margin_level) ? percent(account.margin_level) : "—"],
  ]);
  const phase = byId("live-risk-phase");
  phase.textContent = { active: "Within Limit", paused_daily_loss: "Daily Loss Lock", paused_maximum_loss: "Maximum Loss Lock",
    blocked_unverified: "Unverified" }[risk?.phase] ?? "Unverified";
  phase.classList.toggle("alert", risk?.phase !== "active");
  details(byId("live-daily-risk"), [
    ["Risk Day", risk?.risk_day ?? "—"],
    ["Opening Balance", mt5Money(risk?.opening_balance, currency)],
    ["External Cash Flow", mt5Money(risk?.external_cash_flow, currency)],
    ["Realized P&L Today", mt5Money(risk?.net_realized, currency)],
    ["Floating P&L", mt5Money(risk?.floating, currency)],
    ["Daily Loss", mt5Money(risk?.loss, currency)],
    ["Daily Loss Limit", mt5Money(risk?.limit, currency)],
    ["Remaining", mt5Money(risk?.remaining, currency)],
    ["FTMO Daily Equity Floor", mt5Money(risk?.ftmo_equity_floors?.ftmo_daily_floor, currency)],
    ["FTMO Maximum Loss Floor", mt5Money(risk?.ftmo_equity_floors?.ftmo_maximum_floor, currency)],
    ["Broker Reconciliation", view.snapshot?.reconciliation?.reason ?? "Pending"],
  ]);
  byId("live-risk-readiness").textContent = displayMessage([risk?.reason, ...(readiness?.blockers ?? []).map((blocker) => blocker.message)]
    .filter(Boolean).join(" · ")) || "Waiting for MT5 risk data.";
  const form = byId("global-risk-form");
  form.hidden = !state.globalRisk;
  if (state.globalRisk && form.dataset.revision !== String(state.globalRisk.revision)) {
    form.elements.daily_loss_pct.value = state.globalRisk.daily_loss_pct;
    form.elements.day_timezone.value = state.globalRisk.day_timezone;
    form.dataset.revision = state.globalRisk.revision;
  }
}

function equityCharts(equityId, drawdownId, history, currency = "USD") {
  drawChart(byId(equityId), history, "equity", number, "#087661", currency);
  drawChart(byId(drawdownId), history, "drawdown", percent, "#a73b39");
}

function drawChart(canvas, history, key, format, color, unit = "", { timeScale = false, stepped = false } = {}) {
  const points = history.filter((point) => Number.isFinite(point[key]));
  const caption = canvas.previousElementSibling;
  canvas.hidden = caption.hidden = !points.length;
  if (!points.length || !canvas.clientWidth) return;
  const context = canvas.getContext("2d");
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  const density = window.devicePixelRatio || 1;
  canvas.width = width * density;
  canvas.height = height * density;
  context.scale(density, density);
  const values = points.map((row) => row[key]);
  const low = Math.min(...values);
  const high = Math.max(...values);
  const padding = Math.max((high - low) * 0.15, 0.04);
  const minimum = low - padding;
  const maximum = key === "drawdown" ? 0 : high + padding;
  const ticks = Array.from({ length: 5 }, (_, index) => maximum - (maximum - minimum) * index / 4);
  context.font = "11px Segoe UI, sans-serif";
  const labelWidth = Math.max(...ticks.map((value) => context.measureText(format(value)).width));
  const end = width - Math.ceil(labelWidth) - 14;
  const plotHeight = height - 48;
  const y = (value) => 12 + (maximum - value) / (maximum - minimum) * plotHeight;
  const offsets = points.map((point, index) => timeScale ? Date.parse(point.open_utc) : index);
  const span = offsets.at(-1) - offsets[0];
  const x = (index) => 8 + (end - 8) * (span ? (offsets[index] - offsets[0]) / span : 0.5);
  context.fillStyle = "#52676c";
  for (const value of ticks) {
    context.strokeStyle = "#e2ebe8";
    context.beginPath();
    context.moveTo(8, y(value));
    context.lineTo(end, y(value));
    context.stroke();
    context.fillText(format(value), end + 8, y(value) + 4);
  }
  context.strokeStyle = color;
  context.lineWidth = 2.4;
  context.beginPath();
  values.forEach((value, index) => {
    if (index === 0) context.moveTo(x(index), y(value));
    else {
      if (stepped) context.lineTo(x(index), y(values[index - 1]));
      context.lineTo(x(index), y(value));
    }
  });
  context.stroke();
  context.fillStyle = color;
  context.beginPath();
  context.arc(x(values.length - 1), y(values[values.length - 1]), 4, 0, Math.PI * 2);
  context.fill();
  context.fillStyle = "#52676c";
  context.fillText(gmt7(points[0].open_utc), 8, height - 12);
  if (values.length > 1 && width > 320) {
    context.textAlign = "right";
    context.fillText(`${gmt7(points.at(-1).open_utc)} ${DISPLAY_ZONE}`, end, height - 12);
  }
  const valueLabel = element("strong");
  const timeLabel = element("span", undefined, "muted");
  caption.replaceChildren(valueLabel, timeLabel);
  const last = points.length - 1;
  let selected = last;
  function showPoint(index) {
    selected = Math.max(0, Math.min(last, index));
    valueLabel.textContent = [format(values[selected]), unit].filter(Boolean).join(" ");
    timeLabel.textContent = `${gmt7(points[selected].open_utc)} ${DISPLAY_ZONE}`;
  }
  function showPointer(event) {
    const nearest = offsets.reduce((best, _, index) =>
      Math.abs(event.offsetX - x(index)) < Math.abs(event.offsetX - x(best)) ? index : best, 0);
    showPoint(nearest);
  }
  canvas.onpointermove = showPointer;
  canvas.onpointerdown = showPointer;
  canvas.onpointerleave = canvas.onblur = () => showPoint(last);
  canvas.onkeydown = (event) => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    showPoint(selected + (event.key === "ArrowLeft" ? -1 : 1));
  };
  showPoint(last);
}

function overview() {
  const account = state.account;
  const runtime = account.runtime;
  const risk = runtime.risk;
  const floating = runtime.equity - runtime.balance;
  const loss = Math.max(0, risk.day_balance - runtime.equity);
  const dailyCap = risk.day_balance * account.risk_policy.daily_loss_pct / 100;
  byId("account-title").textContent = account.name;
  const activePortfolios = (runtime.strategy_portfolios ?? []).map((portfolio) => portfolio.portfolio_id);
  byId("market-state").textContent = account.symbol + " · " +
    (runtime.open_utc ? `${gmt7(runtime.open_utc)} ${DISPLAY_ZONE} · Sample Data · Signal Portfolios ` +
      (activePortfolios.join(", ") || "None")
      : "Sample Data · Not Started");
  metrics(byId("overview-metrics"), [
    ["Balance", money(runtime.balance), "Initial equity " + money(account.initial_equity)],
    ["Account Equity", money(runtime.equity), "Floating P&L " + money(floating)],
    ["Daily P&L", money(runtime.equity - risk.day_balance), account.risk_policy.day_timezone],
    ["Drawdown from Peak", percent(100 * (runtime.equity / risk.peak_equity - 1)), "Peak " + money(risk.peak_equity)],
  ]);
  byId("lock-state").textContent = risk.drawdown_locked ? "Drawdown Lock" : risk.daily_locked ? "Daily Lock" : "Unlocked";
  byId("lock-state").classList.toggle("alert", risk.daily_locked || risk.drawdown_locked);
  byId("daily-progress").value = dailyCap > 0 ? Math.min(100, 100 * loss / dailyCap) : 100;
  details(byId("risk-overview"), [
    ["Opening Balance", money(risk.day_balance)], ["Current Loss", money(loss)],
    ["Loss Limit", money(dailyCap)], ["Remaining", money(Math.max(0, dailyCap - loss))],
    ["Net Position", number(runtime.position.lots) + " lot"],
  ]);
  const allocationRows = account.allocations.map((row) => [
    row.portfolio_id, money(row.seed_budget),
    money(row.nav_minor / 100), money(row.effective_minor / 100), money(row.deferred_minor / 100),
    row.enabled ? "Enabled" : "Disabled",
  ]);
  byId("allocation-summary").replaceChildren(table(
    ["Portfolio", "Allocated Capital", "Portfolio NAV", "Effective Capital", "Deferred Capital", "Status"], allocationRows,
  ));
  byId("chart-empty").hidden = !!account.history.length;
  const data = account.history.map((point) => ({
    ...point, drawdown: 100 * (point.equity / point.risk.peak_equity - 1),
  }));
  equityCharts("equity-chart", "drawdown-chart", data);
}

function portfolioTree(tree, edges, weights = new Map()) {
  const svgNS = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(svgNS, "svg");
  svg.classList.add("portfolio-graph");
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", "Portfolio structure diagram");
  const nodes = new Map();
  const levels = [];
  const visit = (node, depth) => {
    const level = levels[depth] ?? (levels[depth] = []);
    const entry = { node, depth, index: level.length };
    level.push(entry);
    nodes.set(node.id, entry);
    for (const child of node.children) visit(child, depth + 1);
  };
  visit(tree, 0);
  const width = Math.max(560, ...levels.map((level) => level.length * 205 + 40));
  const height = levels.length * 122 + 35;
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  const position = (entry) => ({
    x: ((entry.index + 0.5) * width) / levels[entry.depth].length,
    y: 35 + entry.depth * 122,
  });
  const line = document.createElementNS(svgNS, "path");
  const connections = [];
  for (const entry of nodes.values()) {
    const from = position(entry);
    for (const child of entry.node.children) {
      const target = position(nodes.get(child.id));
      connections.push(`M ${from.x} ${from.y + 25} V ${(from.y + target.y) / 2} H ${target.x} V ${target.y - 25}`);
    }
  }
  line.setAttribute("d", connections.join(" "));
  line.setAttribute("class", "portfolio-graph-line");
  svg.append(line);
  for (const entry of nodes.values()) {
    const { node } = entry;
    const { x, y } = position(entry);
    const width = Math.min(184, Math.max(112, (levels[entry.depth].length > 1
      ? (Math.max(560, levels[entry.depth].length * 205 + 40) / levels[entry.depth].length) - 16
      : 184)));
    const group = document.createElementNS(svgNS, "g");
    group.setAttribute("class", entry.depth === 0 ? "portfolio-graph-root" : "portfolio-graph-node");
    const rect = document.createElementNS(svgNS, "rect");
    rect.setAttribute("x", x - width / 2);
    rect.setAttribute("y", y - 25);
    rect.setAttribute("width", width);
    rect.setAttribute("height", 50);
    rect.setAttribute("rx", 7);
    const title = document.createElementNS(svgNS, "title");
    title.textContent = [node.label || node.title || node.id, node.id, edges[node.id]?.operator,
      edges[node.id]?.timeframe && `${edges[node.id].timeframe} min`].filter(Boolean).join(" · ");
    const label = document.createElementNS(svgNS, "text");
    label.setAttribute("x", x);
    label.setAttribute("y", node.children.length ? y + 4 : y - 3);
    label.textContent = node.label || node.title || node.id;
    group.append(rect, title, label);
    if (weights.has(node.id)) {
      const weight = document.createElementNS(svgNS, "text");
      weight.setAttribute("class", "portfolio-graph-weight");
      weight.setAttribute("x", x);
      weight.setAttribute("y", y + 17);
      weight.textContent = percent(weights.get(node.id) * 100);
      group.append(weight);
    }
    svg.append(group);
  }
  return svg;
}

function portfolioExportDiagram(svgText) {
  const parsed = new DOMParser().parseFromString(svgText, "image/svg+xml");
  const source = parsed.documentElement;
  if (parsed.querySelector("parsererror") || source.localName !== "svg") return null;
  const svg = document.importNode(source, true);
  svg.classList.add("portfolio-graph");
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", "Portfolio diagram from the export");
  return svg;
}

function zoomablePortfolioDiagram(svg) {
  const section = element("section", undefined, "portfolio-diagram");
  const viewport = element("div", undefined, "portfolio-diagram-viewport");
  viewport.tabIndex = 0;
  viewport.setAttribute("role", "region");
  viewport.setAttribute("aria-label", "Portfolio diagram. Drag or scroll to pan.");
  const canvas = element("div", undefined, "portfolio-diagram-canvas");
  canvas.append(svg);
  viewport.append(canvas);

  const levels = [75, 100, 125, 150, 200, 300, 400];
  let level = 1;
  const value = element("output", "100%", "portfolio-zoom-value");
  value.setAttribute("aria-live", "polite");
  const out = button("−", () => setZoom(level - 1));
  const into = button("+", () => setZoom(level + 1));
  out.setAttribute("aria-label", "Zoom out");
  into.setAttribute("aria-label", "Zoom in");
  const fit = button("Fit to Width", () => setZoom(1, true));
  const toolbar = element("div", undefined, "portfolio-zoom-toolbar");
  toolbar.append(out, value, into, fit);
  section.append(toolbar, viewport);

  let drag;
  viewport.addEventListener("pointerdown", (event) => {
    if (event.pointerType !== "mouse" || event.button !== 0
      || (viewport.scrollWidth <= viewport.clientWidth && viewport.scrollHeight <= viewport.clientHeight)) return;
    const bounds = viewport.getBoundingClientRect();
    if (event.clientX >= bounds.left + viewport.clientWidth || event.clientY >= bounds.top + viewport.clientHeight) return;
    drag = { id: event.pointerId, x: event.clientX, y: event.clientY,
      left: viewport.scrollLeft, top: viewport.scrollTop };
    viewport.setPointerCapture(event.pointerId);
    viewport.classList.add("is-dragging");
    event.preventDefault();
  });
  viewport.addEventListener("pointermove", (event) => {
    if (drag?.id !== event.pointerId) return;
    viewport.scrollLeft = drag.left + drag.x - event.clientX;
    viewport.scrollTop = drag.top + drag.y - event.clientY;
  });
  for (const name of ["pointerup", "pointercancel", "lostpointercapture"]) {
    viewport.addEventListener(name, (event) => {
      if (drag?.id !== event.pointerId) return;
      drag = null;
      viewport.classList.remove("is-dragging");
    });
  }

  function setZoom(next, reset = false) {
    if (next < 0 || next >= levels.length) return;
    const width = canvas.offsetWidth || 1;
    const height = canvas.offsetHeight || 1;
    const x = (viewport.scrollLeft + viewport.clientWidth / 2) / width;
    const y = (viewport.scrollTop + viewport.clientHeight / 2) / height;
    level = next;
    canvas.style.width = `${levels[level]}%`;
    viewport.classList.toggle("can-pan", viewport.scrollWidth > viewport.clientWidth || viewport.scrollHeight > viewport.clientHeight);
    value.textContent = `${levels[level]}%`;
    viewport.scrollLeft = reset ? 0 : x * canvas.offsetWidth - viewport.clientWidth / 2;
    viewport.scrollTop = reset ? 0 : y * canvas.offsetHeight - viewport.clientHeight / 2;
  }
  return section;
}

function researchPeriods(metadata) {
  const periods = new Map();
  const labels = { development: "Development", validation: "Validation", continuous: "Full History" };
  const stageKey = (label) => {
    const key = label.toLowerCase().trim().replace(/[^a-z0-9]+/g, "_");
    return key === "continuous_through_validation" || key === "full_history" ? "continuous" : key;
  };
  const verification = metadata.VERIFICATION?.periods;
  for (const period of Array.isArray(verification) ? verification : []) {
    if (typeof period?.period !== "string") continue;
    const key = stageKey(period.period);
    periods.set(key, [key, labels[key] ?? period.period, {
      return_pct: period.net_return_pct, max_drawdown_pct: period.max_drawdown_pct,
      sessions: period.archived_sessions || undefined,
    }]);
  }
  for (const [name, report] of Object.entries(metadata.RESEARCH_RESULTS ?? {})) {
    if (!report || !["return_pct", "cagr_pct", "max_drawdown_pct", "sharpe", "sessions"].some((key) =>
      Number.isFinite(report[key]))) continue;
    const key = stageKey(name);
    const existing = periods.get(key);
    const label = existing?.[1] ?? labels[key] ?? name.replaceAll("_", " ").replace(/^./, (letter) => letter.toUpperCase());
    periods.set(key, [key, label, { ...existing?.[2], ...report }]);
  }
  const fullHistory = periods.get("continuous");
  periods.delete("continuous");
  return fullHistory ? [...periods.values(), fullHistory] : [...periods.values()];
}

function researchPercent(value) {
  return Number.isFinite(value) ? percent(value) : "Unavailable";
}

function projectedDrawdown(capital, rate, currency) {
  if (!Number.isFinite(capital) || capital < 0 || !Number.isFinite(rate)) return "Unavailable";
  const drawdown = capital * (rate / 100);
  return mt5Money(drawdown === 0 ? 0 : drawdown, currency);
}

function portfolioAccounts() {
  return [
    ...state.profiles.map((account) => ({ account, mt5: true })),
    ...state.accounts.map((account) => ({ account, mt5: false })),
  ];
}

function allocationFor(account, portfolio) {
  return (account.allocations ?? []).find((row) => row.sha256 === portfolio.sha256);
}

function updateSimulationAccount(account) {
  state.accounts = state.accounts.map((item) => item.id === account.id ? { ...item, ...account } : item);
  if (accountSelect.value === account.id) state.account = account;
}

function updateConnectedAccount(account) {
  state.profiles = state.profiles.map((item) => item.id === account.id ? { ...item, ...account } : item);
}

function mt5ProfilePath(profile) {
  return "/api/mt5/profiles/" + encodeURIComponent(profile.id);
}

async function savePortfolioAllocation({ account, mt5 }, portfolio, budget, enabled) {
  const common = { sha256: portfolio.sha256, enabled, revision: account.revision };
  if (mt5) {
    const result = await api(mt5ProfilePath(account) + "/allocations", {
      data: { ...common, initial_budget: String(budget) },
    });
    const updated = { ...account, ...(result.profile ?? result) };
    updateConnectedAccount(updated);
    return updated;
  }
  const updated = await api("/api/accounts/" + encodeURIComponent(account.id) + "/allocations", {
    data: { ...common, seed_budget: Number(budget) },
  });
  updateSimulationAccount(updated);
  return updated;
}

function allocationSwitch(account, enabled) {
  const toggle = element("button", undefined, "allocation-switch");
  toggle.type = "button";
  toggle.setAttribute("role", "switch");
  toggle.setAttribute("aria-label", "Enable allocation for " + account.name);
  const track = element("span", undefined, "allocation-switch-track");
  const text = element("span", undefined, "allocation-switch-text");
  track.setAttribute("aria-hidden", "true");
  text.setAttribute("aria-hidden", "true");
  toggle.append(track, text);
  setAllocationSwitch(toggle, enabled);
  return toggle;
}

function setAllocationSwitch(toggle, enabled) {
  toggle.setAttribute("aria-checked", String(Boolean(enabled)));
  toggle.lastElementChild.textContent = enabled ? "On" : "Off";
}

function accountIdentity(account, mt5) {
  const identity = element("div", undefined, "portfolio-account-identity");
  identity.append(element("strong", account.name));
  identity.append(element("small", mt5 ? [account.login, account.server].filter(Boolean).join(" / ") || "MT5" : "Simulation"));
  return identity;
}

function updateMonitorBeat(target, heartbeat) {
  const label = {
    ok: "Active", busy: "Terminal busy", error: "Connection failed", stale: "Stale",
    stopped: "Stopped", starting: "Waiting for first check", not_configured: "Setup required",
  }[heartbeat?.status] ?? "Unavailable";
  const checked = heartbeat?.checked_at;
  target.textContent = "MT5 monitor: " + label + (checked ? ` / ${gmt7(checked, true).slice(11)} ${DISPLAY_ZONE}` : "");
  target.dataset.status = heartbeat?.status ?? "unknown";
}

function portfolioAccountStatus(account, mt5, allocation, portfolio) {
  const status = element("small", undefined, "portfolio-account-status");
  const runtime = !allocation ? "No allocation" : !allocation.enabled ? "Off"
    : mt5 ? ({ unavailable: "Automation unavailable", blocked: "Waiting for live checks",
      calculating: "Calculating M1 signal", waiting: "Waiting for execution window",
      paused: "Paused by blackout", tracking: "Live tracking" }[account.portfolio_runtime?.status] ?? "No execution heartbeat")
    : portfolio.executable ? "Manual simulation" : "Simulation unavailable";
  status.append(element("span", "Portfolio: " + runtime));
  if (mt5) {
    const beat = element("span", undefined, "portfolio-monitor-beat");
    beat.dataset.profileId = account.id;
    updateMonitorBeat(beat, account.monitor_heartbeat);
    status.append(beat);
  }
  return status;
}

function ftmoAccountForm(account, onSave) {
  const wrapper = element("details", undefined, "funding-preview");
  wrapper.append(element("summary", "FTMO 2-Step Standard Account Terms"));
  const form = element("form", undefined, "allocation-form");
  const stage = element("select");
  stage.name = "stage";
  stage.required = true;
  stage.append(new Option("Select stage", ""), new Option("Challenge", "challenge"),
    new Option("Verification", "verification"), new Option("FTMO Account", "ftmo_account"));
  if (account.stage !== "unverified") stage.value = account.stage;
  const capital = element("input");
  capital.name = "original_capital";
  capital.inputMode = "decimal";
  capital.value = account.original_capital ?? "";
  capital.required = true;
  const reference = element("input");
  reference.name = "evidence_reference";
  reference.value = account.program_terms?.evidence_reference ?? "";
  reference.maxLength = 250;
  reference.required = true;
  const calendar = element("input");
  calendar.name = "calendar_source";
  calendar.value = account.program_terms?.calendar_source ?? "";
  calendar.maxLength = 250;
  const windows = element("textarea");
  windows.name = "execution_windows_utc";
  windows.rows = 3;
  windows.placeholder = "Start and end in GMT+7 on each line, e.g. 2026-12-23T08:30 2026-12-23T19:00";
  windows.value = (account.program_terms?.execution_windows_utc ?? [])
    .map((window) => window.map((value) => displayIso(value)?.replace("Z", "+07:00") ?? value).join(" ")).join("\n");
  for (const [name, input] of [["Account stage", stage], [`Original capital (${account.currency})`, capital],
    ["FTMO Client Area reference", reference], ["Reviewed trading calendar reference", calendar],
    ["Allowed US100 execution windows · GMT+7", windows]]) {
    const label = element("label", name);
    label.append(input);
    form.append(label);
  }
  const button = element("button", "Confirm and Save", "secondary");
  button.type = "submit";
  form.append(button);
  const feedback = element("p", "Confirm the stage and original capital shown for this account in FTMO.", "muted");
  feedback.setAttribute("role", "status");
  wrapper.append(form, feedback);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    button.disabled = true;
    try {
      const data = { ...Object.fromEntries(new FormData(form)), currency: account.currency, revision: account.revision,
        attested: true };
      if (data.execution_windows_utc.trim()) {
        data.execution_windows_utc = data.execution_windows_utc.trim().split(/\r?\n/).map((line) => {
          const times = line.trim().split(/\s+/);
          if (times.length !== 2) throw new Error("Enter a start and end time on each line.");
          return times.map(displayTimeToUtc).join(" ");
        }).join("\n");
      }
      onSave(await api(mt5ProfilePath(account) + "/ftmo-account", { data }));
    } catch (error) {
      feedback.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
  return wrapper;
}

function portfolioExecutionChecks(account, portfolio, onAccountSaved) {
  const panel = element("details", undefined, "funding-preview");
  panel.append(element("summary", "Live Execution Status"));
  if (portfolio.metadata?.FROZEN_PLAN?.live_supported === false) {
    panel.append(element("p", portfolio.replay_compatible
      ? "This revision is for research. Use Historical Replay to run its backtest."
      : "This revision is for research and uses its standalone backtest.", "muted"));
    if (portfolio.replay_compatible && hasSavedArchive(account)) {
      panel.append(button("Replay Saved Archive", () => {
        closePortfolioDialog();
        state.replayPortfolio = portfolio.sha256;
        byId("replay-source").value = "saved-archive";
        showPage("replay");
        configureReplay("saved-archive", account.id);
      }));
    }
    return panel;
  }
  const blockers = element("ul");
  if (!(portfolio.signal_compatible ?? portfolio.executable)) {
    blockers.append(element("li", "The export is not compatible with the installed frozen signal adapter."));
  }
  panel.append(blockers);
  const runtime = element("ul");
  runtime.dataset.portfolioBlockers = account.id;
  const allocation = allocationFor(account, portfolio);
  runtime.dataset.allocationId = allocation?.allocation_id ?? "";
  if (allocation?.mt5_tag) panel.append(element("p", "MT5 order tag " + allocation.mt5_tag, "muted"));
  renderPortfolioBlockers(runtime, account.portfolio_runtime);
  panel.append(runtime);
  if (typeof portfolio.signal_compatible !== "boolean") return panel;
  const result = element("p", undefined, "muted");
  result.setAttribute("role", "status");
  const check = button("Check US100 in MT5", async () => {
    result.textContent = "Reading the MT5 instrument…";
    try {
      const data = await api(mt5ProfilePath(account) + "/instrument-check", { data: {} });
      const spec = data.contract;
      result.textContent = [
        data.symbol, data.contract_observed ? "Contract available" : "Contract data incomplete",
        `Contract size ${spec.trade_contract_size ?? "—"}`, `Tick size ${spec.trade_tick_size ?? "—"}`,
        `Volume step ${spec.volume_step ?? "—"} lots`,
        data.quote ? `Bid ${data.quote.bid} / Ask ${data.quote.ask}${data.quote.current ? "" : " (last quote)"}` : "Quote unavailable",
        "Historical feed parity pending",
      ].join(" · ");
    } catch (error) {
      result.textContent = error.message;
    }
  });
  panel.append(check, result);
  if (account.server?.toLowerCase().startsWith("ftmo-")) panel.append(ftmoAccountForm(account, onAccountSaved));
  if (account.live_feed_upload) panel.append(liveArchiveForm(account, portfolio, onAccountSaved));
  return panel;
}

function hasSavedArchive(account) {
  const mapping = account.mappings?.US100;
  return mapping?.feed_verified === true && !!mapping.archive_digest;
}

function liveArchiveForm(account, portfolio, onAccountSaved) {
  const section = element("details", undefined, "funding-preview");
  section.append(element("summary", "Verify M1 Archive"));
  const form = element("form", undefined, "allocation-form");
  const archive = element("input");
  archive.type = "file";
  archive.accept = ".tsv,.csv,.txt";
  archive.required = true;
  const reference = element("input");
  reference.required = true;
  reference.maxLength = 250;
  const mapping = account.mappings?.US100;
  const portfolioFeed = mapping?.portfolio_sha === portfolio.sha256 ? mapping : mapping?.portfolio_feeds?.[portfolio.sha256];
  reference.value = portfolioFeed?.evidence_reference ?? "";
  for (const [title, control] of [["Full MT5 M1 archive", archive], ["Archive source reference", reference]]) {
    const label = element("label", title);
    label.append(control);
    form.append(label);
  }
  const submit = element("button", "Verify and Attach", "secondary");
  submit.type = "submit";
  form.append(submit);
  const reuse = element("button", "Verify and Reuse Saved Archive", "secondary");
  reuse.type = "button";
  reuse.hidden = !hasSavedArchive(account);
  const start = portfolio.metadata?.RESEARCH_ENVIRONMENT?.boundaries_utc?.data_start;
  const note = element("p", portfolioFeed?.feed_verified ? "A verified M1 archive is attached to this revision." :
    start ? `Archive start ${gmt7(start)} ${DISPLAY_ZONE}` : "Use the full history specified by this portfolio.", "muted");
  note.setAttribute("role", "status");
  section.append(reuse, form, note);
  async function verify(attachment) {
    submit.disabled = reuse.disabled = true;
    note.textContent = "Checking historical coverage, contract specifications and broker M1 overlap…";
    try {
      const updated = await attachment();
      onAccountSaved(updated, "The verified M1 archive was attached.");
    } catch (error) {
      note.textContent = error.message;
    } finally {
      submit.disabled = reuse.disabled = false;
    }
  }
  reuse.addEventListener("click", () => verify(() => api(mt5ProfilePath(account) + "/reuse-live-feed", {
    data: { revision: account.revision, sha256: portfolio.sha256 },
  })));
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    verify(() => api(mt5ProfilePath(account) + "/live-feed", {
      file: archive.files[0],
      headers: { "X-Profile-Revision": String(account.revision), "X-Portfolio-Revision": portfolio.sha256,
        "X-Feed-Reference": encodeURIComponent(reference.value.trim()) },
    }));
  });
  return section;
}

function renderPortfolioBlockers(target, runtime) {
  const messages = (runtime?.blockers ?? []).map((blocker) => element("li", displayMessage(blocker.message)));
  const member = target.dataset.allocationId;
  const sizing = runtime?.allocations?.[member] ?? (member && runtime?.allocation_id === member ? runtime : null);
  if (sizing) {
    if (sizing.effective_capital != null) {
      messages.push(element("li", `Portfolio NAV ${money(Number(sizing.allocation_nav))} · Effective capital ${money(Number(sizing.effective_capital))}`));
    }
    messages.push(element("li", `Portfolio holds ${sizing.held_lots} lots · Target ${sizing.target_lots} lots`));
    if (runtime.allocations) {
      messages.push(element("li", `MT5 net position ${runtime.held_lots} lots · Net target ${runtime.target_lots} lots`));
    }
  }
  target.replaceChildren(...messages);
  target.hidden = !messages.length;
}

function portfolioAllocationEditor(entry, portfolio) {
  const { account, mt5 } = entry;
  const existing = allocationFor(account, portfolio);
  const currency = mt5 ? account.currency ?? "USD" : "USD";
  const rawDigits = mt5 ? account.currency_digits ?? 2 : 2;
  const digits = Number.isInteger(rawDigits) && rawDigits >= 0 && rawDigits <= 8 ? rawDigits : 2;
  const section = element("section", undefined, "portfolio-allocation-editor");
  section.dataset.accountId = account.id;
  const form = element("form", undefined, "allocation-form");
  const budgetLabel = element("label", "Initial allocation (" + currency + ")");
  const amount = element("input");
  amount.type = "number";
  amount.min = "0";
  amount.step = digits ? "0." + "0".repeat(digits - 1) + "1" : "1";
  amount.value = mt5 ? existing?.initial_budget ?? "0" : existing?.seed_budget ?? "0";
  amount.required = true;
  budgetLabel.append(amount);

  let enabled = Boolean(existing?.enabled);
  const toggle = allocationSwitch(account, enabled);
  toggle.disabled = !mt5 && !portfolio.executable && !enabled;
  const switchField = element("div", undefined, "allocation-switch-field");
  switchField.append(element("span", "Allocation status"), toggle);
  const save = element("button", "Save Allocation");
  save.type = "submit";
  const feedback = element("p", undefined, "muted allocation-feedback");
  feedback.setAttribute("role", "status");
  const preview = element("dl", undefined, "details");
  const metrics = element("details", undefined, "funding-preview");
  metrics.append(element("summary", "Funding and historical estimates"), preview);
  const report = researchPeriods(portfolio.metadata).find(([key]) => key === "continuous")?.[2];
  const drawdown = element("output", undefined, "muted");

  form.append(budgetLabel, switchField, save);
  section.append(accountIdentity(account, mt5), portfolioAccountStatus(account, mt5, existing, portfolio),
    form, drawdown, feedback);
  if (mt5) {
    const remove = button("Remove Allocation", async () => {
      await applyChanges(async () => {
        const updated = await api(mt5ProfilePath(account), { data: {
          ...account, allocations: (account.allocations ?? []).filter((row) => row.sha256 !== portfolio.sha256),
        } });
        const current = { ...account, ...updated };
        updateConnectedAccount(current);
        return current;
      }, "Allocation removed.");
    });
    remove.classList.add("danger");
    remove.disabled = !existing;
    form.append(remove);
    section.append(metrics, portfolioExecutionChecks(account, portfolio, (updated, feedback = "FTMO account terms saved.") => {
      updateConnectedAccount(updated);
      const account = state.profiles.find((item) => item.id === updated.id);
      const editor = portfolioAllocationEditor({ account, mt5 }, portfolio);
      section.replaceWith(editor);
      editor.querySelector(".allocation-feedback").textContent = feedback;
    }));
  }

  function refresh() {
    const requested = toMinorUnits(amount.value, digits);
    const numeric = requested == null ? null : Number(requested) / (10 ** digits);
    drawdown.textContent = "Estimated Max Drawdown (Full History) · " +
      projectedDrawdown(numeric, report?.max_drawdown_pct, currency);
    let error = "";
    if (requested == null) error = "Enter a valid amount in the account currency.";
    else if (enabled && requested === 0n) error = "Enter a positive allocation to enable this portfolio.";
    if (mt5) {
      const view = state.live.get(account.id);
      const available = view?.error ? null : balanceMinor(view?.snapshot?.account, digits);
      const others = allocationTotal(account, digits, portfolio.sha256);
      const proposed = requested == null ? null : others + requested;
      const disabling = existing?.enabled && !enabled && requested === toMinorUnits(existing.initial_budget, digits);
      if (!error && available == null && !disabling) {
        error = view?.pending ? "Checking the MT5 balance..." : view?.error || "A verified MT5 balance is required.";
      }
      if (!error && available != null && proposed >= available && !disabling) {
        error = "Total reserved capital must be below the MT5 balance.";
      }
      const estimate = (percentage) => numeric == null || !Number.isFinite(percentage)
        ? "Unavailable" : mt5Money(numeric * percentage / 100, currency);
      details(preview, [
        ["Latest MT5 Balance", displayMinor(available, digits, currency)],
        ["Current Reserved Capital", displayMinor(allocationTotal(account, digits), digits, currency)],
        ["Reserved Capital After Change", displayMinor(proposed, digits, currency)],
        ["Estimated Historical Profit", estimate(report?.return_pct)],
      ]);
    }
    feedback.textContent = error;
    save.disabled = Boolean(error);
  }

  async function applyChanges(action, message) {
    const controls = Array.from(form.elements);
    const disabled = controls.map((control) => control.disabled);
    controls.forEach((control) => { control.disabled = true; });
    try {
      const updated = await action();
      const next = portfolioAllocationEditor({ account: updated, mt5 }, portfolio);
      section.replaceWith(next);
      next.querySelector(".allocation-feedback").textContent = message;
      portfolios();
    } catch (error) {
      feedback.textContent = error.message;
      controls.forEach((control, index) => { control.disabled = disabled[index]; });
    }
  }

  toggle.addEventListener("click", () => {
    enabled = !enabled;
    setAllocationSwitch(toggle, enabled);
    if (!mt5 && !portfolio.executable && !enabled) toggle.disabled = true;
    refresh();
  });
  amount.addEventListener("input", refresh);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (save.disabled) return;
    const budget = amount.value;
    applyChanges(() => savePortfolioAllocation(entry, portfolio, budget, enabled), "Allocation saved.");
  });
  const recent = state.live.get(account.id);
  if (mt5 && (!recent?.snapshot || recent.error || Date.now() - Date.parse(recent.snapshot.account.observed_at) > LIVE_STALE_MS)) {
    Promise.resolve(refreshLive(account)).then(() => { if (section.isConnected) refresh(); });
  }
  refresh();
  return section;
}

function portfolioAllocationRow(entry, portfolio, validationReturn, fullHistoryDrawdown) {
  const { account, mt5 } = entry;
  const allocation = allocationFor(account, portfolio);
  const currency = mt5 ? account.currency ?? "USD" : "USD";
  const budget = mt5 ? allocation?.initial_budget : allocation?.seed_budget;
  const amount = Number(budget);
  const row = element("li", undefined, "portfolio-account-row");
  row.dataset.accountId = account.id;
  const figures = element("div", undefined, "portfolio-account-figures");
  figures.append(
    element("strong", allocation ? mt5Money(amount, currency) : "Unallocated"),
    element("small", allocation && Number.isFinite(validationReturn)
      ? "Projected: " + mt5Money(amount * validationReturn / 100, currency) : ""),
  );
  if (allocation) {
    figures.append(element("small", "Est. Max Drawdown · " + projectedDrawdown(amount, fullHistoryDrawdown, currency)));
    const summary = element("div", undefined, "portfolio-live-figures");
    summary.dataset.performancePortfolio = portfolio.sha256;
    portfolioPerformanceFigures(summary, allocation.performance, currency);
    figures.append(summary);
  }
  const toggle = allocationSwitch(account, allocation?.enabled);
  toggle.disabled = !mt5 && !portfolio.executable && !allocation?.enabled;
  toggle.addEventListener("click", () => {
    if (!allocation?.enabled && !(amount > 0)) {
      state.selected = portfolio.sha256;
      portfolioDetail(portfolio);
      const editors = byId("portfolio-detail").querySelectorAll(".portfolio-allocation-editor");
      Array.from(editors).find((editor) => editor.dataset.accountId === account.id)?.querySelector("input").focus();
      return;
    }
    const focused = document.activeElement === toggle;
    perform(toggle, async () => {
      await savePortfolioAllocation(entry, portfolio, budget, !allocation.enabled);
      if (state.page === "portfolios") {
        portfolios();
        if (focused) document.querySelector(`[data-portfolio="${portfolio.sha256}"] ` +
          `[data-account-id="${CSS.escape(account.id)}"] [role="switch"]`)?.focus();
      }
      status("Allocation updated for " + account.name + ".");
    });
  });
  const identity = accountIdentity(account, mt5);
  identity.append(portfolioAccountStatus(account, mt5, allocation, portfolio));
  row.append(identity, figures, toggle);
  return row;
}

function portfolioPerformanceFigures(target, stats, currency) {
  const targetValue = Number.isFinite(stats?.net_target) ? percent(100 * stats.net_target) : "Unavailable";
  const profit = Number.isFinite(stats?.net_profit) ? mt5Money(stats.net_profit, currency) : "Unavailable";
  const signalTime = stats?.signal_at ? ` · ${gmt7(stats.signal_at)} ${DISPLAY_ZONE}` : "";
  const profitTime = stats?.profit_at ? ` · ${gmt7(stats.profit_at)} ${DISPLAY_ZONE}` : "";
  target.replaceChildren(element("small", `Latest Net Target ${targetValue}${signalTime}`),
    element("small", `Net Profit ${profit}${profitTime}`));
}

function portfolioProfitTotals(target, portfolio, accounts) {
  const totals = new Map();
  for (const { account, mt5 } of accounts) {
    const allocation = allocationFor(account, portfolio);
    if (!allocation) continue;
    const currency = account.currency ?? "USD";
    const group = `${mt5}:${currency}`;
    const total = totals.get(group) ?? { currency, mt5, count: 0, reported: 0, profit: 0 };
    total.count += 1;
    if (Number.isFinite(allocation.performance?.net_profit)) {
      total.profit += allocation.performance.net_profit;
      total.reported += 1;
    }
    totals.set(group, total);
  }
  target.replaceChildren(...Array.from(totals.values()).filter((total) => total.count > 1).map((total) => {
    const label = total.mt5 ? "MT5 Net Profit" : "Simulation Net Profit";
    const amount = total.reported === total.count ? mt5Money(total.profit, total.currency) : "Awaiting account data";
    return element("strong", `${label} · ${amount}`);
  }));
  target.hidden = !target.childElementCount;
}

function portfolioPerformancePanel(portfolio) {
  const section = element("section", undefined, "portfolio-performance");
  const chooser = element("label", "Performance account");
  const select = element("select");
  chooser.append(select);
  const figures = element("div", undefined, "portfolio-live-figures");
  const message = element("p", "Loading portfolio history…", "muted");
  const grid = element("div", undefined, "chart-grid portfolio-chart-grid");
  const charts = ["Net Target", "Price", "Equity Curve"].map((title) => {
    const chart = element("article", undefined, "panel");
    const heading = element("h4", title);
    const canvas = element("canvas");
    canvas.hidden = true;
    canvas.setAttribute("aria-label", title + " history");
    canvas.setAttribute("role", "img");
    canvas.tabIndex = 0;
    const empty = element("p", "No samples yet.", "muted");
    chart.append(heading, empty, element("p", undefined, "chart-value"), canvas);
    grid.append(chart);
    return { canvas, empty, heading };
  });
  section.append(element("h3", "Portfolio Performance"), chooser, figures, message, grid);
  chooser.hidden = figures.hidden = grid.hidden = true;
  let accounts = [], signature, pending = false;
  function show() {
    const account = accounts.find((item) => item.id === select.value);
    grid.hidden = figures.hidden = !account;
    if (!account) return;
    portfolioPerformanceFigures(figures, account, account.currency);
    charts[1].heading.textContent = `${account.symbol} Price at Signal`;
    const options = { timeScale: true };
    const datasets = [
      [account.signals, "net_target", (value) => percent(value * 100), "#087661", "", { ...options, stepped: true }],
      [account.signals, "price", number, "#3567a0", "", options],
      [account.equity_history, "equity", number, "#087661", account.currency, options],
    ];
    charts.forEach(({ canvas, empty }, index) => {
      drawChart(canvas, ...datasets[index]);
      empty.hidden = !canvas.hidden;
    });
  }
  select.addEventListener("change", show);
  async function refresh() {
    if (pending) return;
    pending = true;
    try {
      const result = await api(`/api/portfolios/${portfolio.sha256}/performance`);
      if (!section.isConnected) return;
      const received = JSON.stringify(result.accounts);
      if (received !== signature) {
        const previous = select.value || accountSelect.value.replace(/^mt5:/, "");
        accounts = result.accounts;
        select.replaceChildren(...accounts.map((item) => new Option(item.name, item.id)));
        if (accounts.some((item) => item.id === previous)) select.value = previous;
        signature = received;
        show();
      }
      chooser.hidden = !accounts.length;
      message.hidden = !!accounts.length;
      message.textContent = "Allocate this portfolio to an account to view its performance.";
    } catch (error) {
      message.hidden = false;
      message.textContent = error.message;
    } finally {
      pending = false;
    }
  }
  section.refreshPerformance = refresh;
  return section;
}

function portfolioRevision(portfolio) {
  const revision = element("small", `Revision ${portfolio.sha256.slice(0, 12)}`, "portfolio-revision");
  revision.title = portfolio.sha256;
  return revision;
}

function portfolioDetail(portfolio) {
  const panel = byId("portfolio-detail");
  const metadata = portfolio.metadata;
  panel.hidden = false;
  const heading = element("div");
  heading.append(element("h2", portfolio.portfolio_id), portfolioRevision(portfolio));
  const editors = element("div", undefined, "portfolio-allocation-editors");
  const accounts = portfolioAccounts();
  editors.append(...accounts.map((entry) => portfolioAllocationEditor(entry, portfolio)));
  if (!accounts.length) editors.append(element("p", "No accounts available.", "muted"));
  const rows = researchPeriods(metadata).map(([, label, report]) => [
    label, Number.isFinite(report.sessions) ? number(report.sessions, 0) : "Unavailable",
    researchPercent(report.return_pct), researchPercent(report.cagr_pct),
    researchPercent(report.max_drawdown_pct), mt5Number(report.sharpe),
  ]);
  const plan = metadata.FROZEN_PLAN;
  const weights = new Map(plan.run_ids.map((id, index) => [id, plan.weights[index]]));
  const diagram = metadata.PORTFOLIO_DIAGRAM_SVG ? portfolioExportDiagram(metadata.PORTFOLIO_DIAGRAM_SVG) : null;
  const verification = metadata.VERIFICATION;
  const verified = verification?.passed === true ? "Export Verification Passed" :
    verification?.passed === false ? "Export Verification Failed" : "No Export Verification Results";
  const close = button("Close", () => {
    closePortfolioDialog();
  });
  const header = element("div", undefined, "panel-heading");
  header.append(heading, close);
  const performance = portfolioPerformancePanel(portfolio);
  panel.replaceChildren(header, element("p", verified, "muted"), performance,
    element("h3", "Account Allocations"), editors,
    element("h3", "Research Results"),
    table(["Period", "Sessions", "Return", "CAGR", "Maximum Drawdown", "Sharpe"], rows),
    element("p", "Projected profit uses the validation return. Estimated max drawdown uses the Full History drawdown rate multiplied by the initial allocation.", "muted"),
    element("h3", "Portfolio Structure"),
    zoomablePortfolioDiagram(diagram ?? portfolioTree(metadata.PORTFOLIO_TREE, metadata.EDGE_GRAPH?.nodes ?? {}, weights)),
  );
  if (!panel.open) panel.showModal();
  performance.refreshPerformance();
}

function portfolioCard(item) {
  const card = element("article", undefined, "portfolio-card");
  card.dataset.portfolio = item.sha256;
  const heading = element("div");
  heading.append(element("h3", item.portfolio_id), portfolioRevision(item));
  const metadata = item.metadata;
  const result = researchPeriods(metadata).find(([key]) => key === "continuous")?.[2];
  const validation = metadata.RESEARCH_RESULTS?.validation;
  const stats = element("div", undefined, "portfolio-card-stats");
  for (const [label, value] of [
    ["Full History Max Drawdown", researchPercent(result?.max_drawdown_pct)],
    ["Projection Basis · Validation Return", researchPercent(validation?.return_pct)],
  ]) stats.append(element("span", `${label} · ${value ?? "Unavailable"}`));
  const detail = button("View Portfolio", () => {
    state.selected = item.sha256;
    portfolioDetail(item);
  });
  const accounts = portfolioAccounts();
  const totals = element("div", undefined, "portfolio-live-figures");
  totals.dataset.profitPortfolio = item.sha256;
  portfolioProfitTotals(totals, item, accounts);
  const rows = element("ul", undefined, "portfolio-account-rows");
  rows.append(...accounts.map((entry) => portfolioAllocationRow(entry, item, validation?.return_pct, result?.max_drawdown_pct)));
  const remove = button("Delete Portfolio", async () => {
    if (!window.confirm(`Delete ${item.portfolio_id} and remove its capital allocations?`)) return;
    await api("/api/portfolios/" + encodeURIComponent(item.sha256), { data: {} });
    state.portfolios = state.portfolios.filter((row) => row.sha256 !== item.sha256);
    if (state.selected === item.sha256) {
      closePortfolioDialog();
    }
    portfolios();
    await loadAccounts();
    status("Portfolio deleted.");
  });
  remove.classList.add("danger");
  const actions = element("div", undefined, "portfolio-card-actions");
  actions.append(detail, remove);
  card.append(heading, totals, stats,
    accounts.length ? rows : element("p", "No accounts available.", "muted"),
    actions);
  card.addEventListener("click", (event) => {
    if (event.target.closest("button")) return;
    detail.click();
  });
  card.addEventListener("keydown", (event) => {
    if (event.target !== card || !["Enter", " "].includes(event.key)) return;
    event.preventDefault();
    detail.click();
  });
  card.tabIndex = 0;
  card.setAttribute("role", "button");
  card.setAttribute("aria-label", `View Portfolio ${item.portfolio_id}, revision ${item.sha256.slice(0, 12)}`);
  return card;
}

function portfolios() {
  const list = byId("portfolio-list");
  list.classList.add("portfolio-list");
  list.replaceChildren(...(state.portfolios.length ? state.portfolios.map(portfolioCard)
    : [element("p", "No portfolios. Import a Python file to add one.", "muted")]));
}

function renderManualPortfolio(sample) {
  const result = byId("manual-portfolio-result");
  const orders = byId("manual-portfolio-orders");
  const capital = `Sample capital ${money(sample.allocated_equity)} per account`;
  orders.replaceChildren();
  orders.hidden = !sample.accounts?.length;
  if (sample.net_target === null) {
    result.textContent = `No target set. ${capital}.`;
    return;
  }
  const direction = sample.net_target > 0 ? "Long" : sample.net_target < 0 ? "Short" : "Flat";
  const summary = `${direction} · Net target ${percent(100 * sample.net_target)} · Target notional ${money(sample.target_notional)}`;
  const mode = sample.mode === "simulation" ? "Simulation" :
    sample.mode === "live" && !sample.accounts.length ? "No MT5 accounts with an allocation On" : "";
  result.textContent = [capital, summary, mode].filter(Boolean).join(" · ");
  const labels = {
    PENDING: "Awaiting result", AT_TARGET: "At target", FILLED: "Filled", BLOCKED: "Blocked",
    BELOW_MINIMUM: "Below minimum lot", REJECTED: "Rejected", PARTIAL: "Partially filled",
    UNKNOWN: "Outcome unknown. Check MT5 before retrying", AWAITING_RECONCILIATION: "Awaiting MT5 reconciliation", ERROR: "Error",
  };
  for (const account of sample.accounts ?? []) {
    const trades = account.orders.map((order) => {
      const action = order.action[0].toUpperCase() + order.action.slice(1);
      const volume = order.volume || order.requested_volume;
      return [`${action} ${volume} lots`, order.message, order.retcode && `MT5 code ${order.retcode}`]
        .filter(Boolean).join(" · ");
    });
    orders.append(element("li", [account.name, labels[account.status] ?? account.status, account.message, ...trades]
      .filter(Boolean).join(" · ")));
  }
}

async function loadManualPortfolio() {
  const form = byId("manual-portfolio-form");
  const input = form.elements.net_target;
  const submit = form.querySelector("button");
  if (submit.disabled) return;
  submit.disabled = true;
  try {
    const sample = await api("/api/portfolios/manual-sample");
    if (document.activeElement !== input) input.value = sample.net_target ?? "";
    renderManualPortfolio(sample);
  } catch (error) {
    byId("manual-portfolio-result").textContent = error.message;
  } finally {
    submit.disabled = false;
  }
}

byId("portfolio-detail").addEventListener("cancel", (event) => event.preventDefault());
byId("portfolio-detail").addEventListener("close", () => { state.selected = null; });

async function profiles() {
  const list = await api("/api/mt5/profiles");
  const rows = list.map((profile) => [
    profile.name, profile.login, profile.server, profile.terminal_path, brokerMode(profile.broker_trade_mode),
    profile.last_check ? (profile.last_check.status === "verified" ? "Verified · " : "Connection Failed · ") +
      `${gmt7(profile.last_check.checked_at)} ${DISPLAY_ZONE}` : "Not Checked",
    button("Open MT5 Dashboard", async () => {
      showPage("overview");
      await loadAccounts(profileValue(profile));
    }),
  ]);
  byId("profiles-list").replaceChildren(table(
    ["Name", "Login", "Server", "Path", "Mode", "Last Check", ""], rows,
  ));
}

function fills() {
  byId("fill-heading").textContent = "Simulated Fills";
  byId("fill-time-source").textContent = DISPLAY_ZONE;
  byId("fill-source").hidden = true;
  byId("live-fill-navigation").hidden = true;
  byId("live-fill-filters").hidden = true;
  const rows = state.account.fills.map((fill) => {
    const portfolios = element("div", dealPortfolio(fill));
    if (fill.contributions?.length) {
      const signals = element("details");
      signals.append(element("summary", "Target notionals"));
      for (const item of fill.contributions) {
        const name = state.portfolios.find((portfolio) => portfolio.sha256 === item.sha256)?.portfolio_id;
        signals.append(element("p", `${name || item.sha256.slice(0, 14)} · ${money(item.target_notional)}`));
      }
      portfolios.append(signals);
    }
    return [gmt7(fill.open_utc), fill.leg, fill.lots > 0 ? "Buy" : "Sell", number(Math.abs(fill.lots)),
      number(fill.price), money(fill.realized), money(fill.cost), portfolios];
  });
  byId("fill-list").replaceChildren(table(
    ["Time (GMT+7)", "Fill", "Side", "Lot", "Price", "Realized P&L", "Commission", "Portfolio"], rows,
  ));
}

function riskForm() {
  const fields = byId("risk-form").elements;
  for (const [key, value] of Object.entries(state.account.risk_policy)) {
    fields[key].value = ["initial_margin", "margin_budget"].includes(key) ? +(value * 100).toFixed(6) : value;
  }
}

function replayResult() {
  if (!state.replay) return;
  byId("replay-result").hidden = false;
  const { summary, history, archive, mt5_history, strategy_portfolio } = state.replay;
  metrics(byId("replay-metrics"), [
    ["Final Equity", money(summary.final_equity)],
    ["Return", percent(summary.return_pct)],
    ["Maximum Drawdown", percent(summary.max_drawdown_pct)],
    ["Trading Costs", money(summary.trading_cost)],
  ]);
  equityCharts("replay-chart", "replay-drawdown-chart",
    history.map((point) => ({ ...point, drawdown: point.drawdown * 100 })));
  const facts = element("dl", undefined, "details");
  details(facts, [
    ...(strategy_portfolio ? [
      ["Replay Portfolio", strategy_portfolio.portfolio_id],
      ["Portfolio Revision", strategy_portfolio.sha256.slice(0, 12)],
    ] : []),
    ...(archive ? [
      archive.profile_name ? ["Saved MT5 Archive", archive.profile_name] : ["Data File", archive.filename],
      ["Data Range (GMT+7)", `${gmt7(archive.start_utc)} – ${gmt7(archive.end_utc)}`],
      ["Data Time Zone", archive.source_timezone],
    ] : []),
    ...(mt5_history ? [
      ["MT5 Symbol", mt5_history.symbol],
      ["Candles from Local Cache", number(mt5_history.cached_bars, 0)],
      ["Candles Downloaded from MT5", number(mt5_history.downloaded_bars, 0)],
      ...(mt5_history.empty_ranges ? [["Ranges with No MT5 Candles", number(mt5_history.empty_ranges, 0)]] : []),
    ] : []),
    ["Replay Range (GMT+7)", `${gmt7(summary.start_utc)} – ${gmt7(summary.end_utc)}`],
    ["M1 Bars Used", number(summary.bars, 0)], ["Starting Equity", money(summary.initial_equity)],
    ["Financing Cost", money(summary.financing)], ["Turnover", money(summary.turnover)],
  ]);
  byId("replay-detail").replaceChildren(facts);
}

let usageData;
let usagePending = false;

let errorLogEntries = [];
let errorLogBefore = null;
let errorLogPending = false;
let viewingOlderErrors = false;

async function updateErrorLogs(action = "refresh") {
  if (errorLogPending || (action === "older" && errorLogBefore === null)) return;
  if (action === "clear" && !window.confirm("Clear the error log for this workspace?")) return;
  const refresh = byId("error-logs-refresh");
  const clear = byId("error-logs-clear");
  const older = byId("error-logs-older");
  const feedback = byId("error-logs-status");
  errorLogPending = true;
  refresh.disabled = clear.disabled = older.disabled = true;
  try {
    if (action === "clear") {
      await api("/api/error-logs/clear", { data: {} });
      errorLogEntries = [];
      errorLogBefore = null;
    } else {
      const query = action === "older" ? `?before=${errorLogBefore}` : "";
      const result = await api("/api/error-logs" + query);
      errorLogEntries = action === "older" ? errorLogEntries.concat(result.entries) : result.entries;
      errorLogBefore = result.next_before;
    }
    viewingOlderErrors = action === "older";
    const profiles = new Map(state.profiles.map((profile) => [profile.id, profile.name]));
    const rows = errorLogEntries.map((row) => [
      gmt7(row.occurred_at, true), row.source,
      profiles.get(row.profile_id) ?? row.profile_id ?? "—", row.symbol ?? "—", displayMessage(row.message),
    ]);
    byId("error-logs-list").replaceChildren(table(
      ["Time (GMT+7)", "Source", "Account", "Symbol", "Message"], rows, "No errors recorded.",
    ));
    feedback.textContent = action === "clear" ? "Error log cleared."
      : rows.length ? `${rows.length} ${rows.length === 1 ? "entry" : "entries"}` : "";
    older.hidden = errorLogBefore === null;
  } catch (error) {
    feedback.textContent = error.message || "Could not update the error log.";
  } finally {
    refresh.disabled = older.disabled = false;
    clear.disabled = !errorLogEntries.length;
    errorLogPending = false;
  }
}

async function loadUsage() {
  if (usagePending) return;
  usagePending = true;
  const refresh = byId("usage-refresh");
  refresh.disabled = true;
  try {
    usageData = await api("/api/mt5/usage");
    renderUsage();
  } catch (error) {
    byId("usage-period").textContent = "Usage refresh failed. " + error.message;
  } finally {
    usagePending = false;
    refresh.disabled = false;
  }
}

function renderUsage() {
  const data = usageData;
  if (!data) return;
  const stamp = (value) => `${gmt7(value, true)} ${DISPLAY_ZONE}`;
  const labels = new Map(data.accounts.map((account) => [account.key, `${account.name} (${account.login})`]));
  const keys = new Set([...labels.keys(), ...data.methods.map((row) => row.account)]);
  const name = (key) => labels.get(key) ?? (key ? "Previous MT5 account" : "Terminal probe (unassigned)");
  const select = byId("usage-account");
  const selected = select.value;
  select.replaceChildren(new Option("All accounts", "all"), ...Array.from(keys, (key) => new Option(name(key), key)));
  select.value = keys.has(selected) ? selected : "all";
  const matches = (row) => select.value === "all" || row.account === select.value;
  const sum = (rows, field) => rows.reduce((total, row) => total + row[field], 0);
  const rows = data.methods.filter(matches);
  const trading = rows.filter((row) => row.group === "trade");
  const retcodes = data.retcodes.filter(matches);
  const connections = rows.filter((row) => row.group === "connection");
  const rolling = data.hourly.filter(matches);
  const count = (value) => value == null ? "Unavailable" : number(value, 0);
  byId("usage-period").textContent = `Today: ${data.date} (${data.day_timezone}) · Updated ${stamp(data.as_of)} · ` +
    `Recording since ${stamp(data.started_at)}. The FTMO request reset time is unverified.` +
    (data.incomplete ? " Some samples could not be recorded." : "");
  metrics(byId("usage-metrics"), [
    ["Trade Attempts Today", count(sum(trading, "today")), "Calls to order_send"],
    ["Read Calls Today", count(sum(rows.filter((row) => row.group === "read"), "today"))],
    ["Connection Calls Today", count(sum(connections, "today")), "Initialize, shutdown, and login"],
    ["Throttled Responses Today", count(sum(retcodes.filter((row) => row.code === 10024), "today")), "MT5 code 10024"],
  ]);

  const accountRows = data.accounts.map((account) => {
    const attempts = data.methods.filter((row) => row.account === account.key && row.group === "trade");
    const sent = sum(attempts, "today");
    const reference = data.trade_request_reference;
    const usage = element("span", `${count(sent)} / ${count(reference)} (${number(sent / reference * 100, 1)}%)`,
      sent >= reference ? "usage-attention" : undefined);
    return [name(account.key), account.server, usage, count(sum(attempts, "rolling_24h")),
      account.pending_orders == null ? "Unavailable" : `${count(account.pending_orders)} / 200`,
      account.opening_position_ids == null ? "Unavailable" : `${count(account.opening_position_ids)} / 2,000`,
      account.observed_at ? stamp(account.observed_at) : "Unavailable",
      Number.isFinite(account.snapshot_age_seconds) ? `${number(account.snapshot_age_seconds, 1)} s` : "Unavailable",
      [account.worker_status, account.connection_mode].filter(Boolean).join(" · ")];
  });
  byId("usage-accounts").replaceChildren(table(
    ["Account", "Server", "Daily Trade Attempts", "Trade Attempts / 24h", "Pending Orders",
      "Opening Position IDs Today", "Snapshot Time", "Snapshot Age", "Worker Status"], accountRows, "No configured MT5 accounts.",
  ));
  const ordered = [...rows].sort((left, right) => right.today - left.today || left.method.localeCompare(right.method));
  byId("usage-methods").replaceChildren(table(["Account", "Operation", "API Function", "Group", "Today", "Last 24h"],
    ordered.map((row) => [name(row.account), row.operation, row.method, row.group, count(row.today), count(row.rolling_24h)]),
    "No calls recorded for this selection."));
  const responseCodes = new Map(retcodes.map((row) => [JSON.stringify([row.account, row.code]), row]));
  for (const row of (data.retcodes_rolling_24h ?? []).filter(matches)) {
    const key = JSON.stringify([row.account, row.code]);
    responseCodes.set(key, { ...responseCodes.get(key), ...row });
  }
  byId("usage-retcodes").replaceChildren(table(["Account", "Code", "Today", "Last 24h"],
    Array.from(responseCodes.values(), (row) => [name(row.account), row.code, count(row.today ?? 0), count(row.rolling_24h)]),
    "No trade return codes recorded."));
  const eventName = { cache_hit: "Cache hits", cache_miss: "Cache misses", reconnect_attempt: "Reconnect attempts",
    trade_failed: "Failed or unconfirmed trade attempts", trade_rejected: "Rejected trade attempts",
    order_modification: "Order modification attempts", order_cancellation: "Order cancellation attempts" };
  const formatStat = (period, latency) => latency
    ? period.samples ? `${number(period.total / period.samples / 1000, 2)} ms avg · ${number(period.peak / 1000, 2)} ms peak` : "—"
    : count(period.total);
  byId("usage-infrastructure").replaceChildren(table(["Account", "Operation", "Metric", "Today", "Last 24h"],
    (data.metrics ?? []).filter(matches).map((row) => {
      const latency = row.metric.startsWith("latency:");
      return [name(row.account), row.operation, latency ? row.metric.slice(8) + " latency" : eventName[row.metric] ?? row.metric,
        formatStat(row.today, latency), formatStat(row.rolling_24h, latency)];
    }), "No worker metrics recorded for this selection."));

  const totals = new Map();
  for (const row of rolling) {
    const existing = totals.get(row.hour) ?? { total: 0, trade: 0 };
    totals.set(row.hour, { total: existing.total + row.total, trade: existing.trade + row.trade });
  }
  const maximum = Math.max(1, ...Array.from(totals.values(), (row) => row.total));
  const nowHour = Math.floor(Date.parse(data.as_of) / 3600000) * 3600;
  byId("usage-chart").replaceChildren(...Array.from({ length: 25 }, (_, index) => {
    const hour = nowHour - (24 - index) * 3600;
    const { total, trade } = totals.get(hour) ?? { total: 0, trade: 0 };
    const label = displayIso(hour * 1000).slice(11, 13);
    const bar = element("div", undefined, "usage-bar");
    const track = element("div", undefined, "usage-bar-track");
    const fill = element("div", undefined, "usage-bar-fill");
    fill.style.height = `${100 * total / maximum}%`;
    const description = `${stamp(hour * 1000)} · ${count(total)} API calls · ${count(trade)} trade attempts`;
    track.title = description;
    track.setAttribute("role", "meter");
    track.setAttribute("aria-label", description);
    track.setAttribute("aria-valuemin", "0");
    track.setAttribute("aria-valuemax", String(maximum));
    track.setAttribute("aria-valuenow", String(total));
    track.append(fill);
    bar.append(track, element("span", index % 6 === 0 ? label + "h" : ""));
    return bar;
  }));
}

function render() {
  const profile = liveProfile();
  const connectedOnly = state.globalRisk?.mode === "live";
  const page = profile && ["overview", "risk"].includes(state.page) ? "live-" + state.page : state.page;
  for (const section of document.querySelectorAll(".page")) section.hidden = section.id !== page;
  const accountScoped = LIVE_PAGES.has(state.page);
  accountSelect.closest("label").hidden = !accountScoped;
  byId("workspace-mode").textContent = connectedOnly || (accountScoped && profile) ? "MT5 Trading" : "Simulation Mode";
  byId("account-form").hidden = connectedOnly;
  byId("account-forms").classList.toggle("profile-only", byId("account-form").hidden);
  const sampleSource = byId("replay-source").querySelector('[value="demo"]');
  sampleSource.hidden = sampleSource.disabled = connectedOnly;
  if (state.page === "portfolios") portfolios();
  if (state.page === "replay") {
    const source = byId("replay-source").value;
    configureReplay(connectedOnly && source === "demo" ? "archive" : source);
    replayResult();
  }
  if (profile) {
    const view = state.live.get(profile.id) ?? {};
    if (state.page === "overview") liveOverview(profile, view);
    if (state.page === "fills") liveFills(view);
    if (state.page === "risk") liveRisk(view);
  } else if (state.account) {
    if (state.page === "overview") overview();
    if (state.page === "fills") fills();
    if (state.page === "risk") riskForm();
  }
}

function showPage(page) {
  state.page = page;
  for (const item of document.querySelectorAll("nav [data-page]")) {
    if (item.dataset.page === page) {
      item.setAttribute("aria-current", "page");
      byId("page-title").textContent = item.textContent;
    } else item.removeAttribute("aria-current");
  }
  status("");
  if (page === "accounts") perform(null, profiles);
  if (page === "portfolios") {
    loadManualPortfolio();
    perform(null, async () => {
      const [profiles, accounts] = await Promise.all([api("/api/mt5/profiles"), api("/api/accounts")]);
      state.profiles = keepCurrentAccounts(state.profiles, profiles);
      state.accounts = keepCurrentAccounts(state.accounts, accounts);
      if (state.page === "portfolios") portfolios();
    });
  }
  if (page === "replay") perform(null, async () => {
    const [portfolios, profiles] = await Promise.all([api("/api/portfolios"), api("/api/mt5/profiles")]);
    state.portfolios = portfolios;
    state.profiles = keepCurrentAccounts(state.profiles, profiles);
    if (state.page === "replay") render();
  });
  if (page === "risk" && liveProfile()) perform(null, loadGlobalRisk);
  if (page === "usage") loadUsage();
  if (page === "error-logs") updateErrorLogs();
  if (page === "blackouts") perform(null, loadBlackouts);
  if (CACHED_DISPLAY_PAGES.has(page) && liveProfile()) refreshLive(liveProfile(), true);
  render();
}

function bindForm(id, submit) {
  byId(id).addEventListener("submit", (event) => {
    event.preventDefault();
    perform(event.submitter, () => submit(Object.fromEntries(new FormData(event.currentTarget))));
  });
}

const manualPortfolioForm = byId("manual-portfolio-form");
let manualPortfolioRequest;
manualPortfolioForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const submit = manualPortfolioForm.querySelector("button");
  if (submit.disabled) return;
  const target = manualPortfolioForm.elements.net_target.valueAsNumber;
  perform(submit, async () => {
    if (manualPortfolioRequest?.net_target !== target) {
      manualPortfolioRequest = { id: crypto.randomUUID().replaceAll("-", ""), net_target: target };
    }
    const sample = await api("/api/portfolios/manual-sample", { data: manualPortfolioRequest });
    manualPortfolioRequest = undefined;
    renderManualPortfolio(sample);
  });
});

let blackouts;
let editingBlackout = null;
const blackoutForm = byId("blackout-form");
byId("blackout-timezone").textContent = "(" + DISPLAY_ZONE + ")";

function resetBlackoutForm() {
  editingBlackout = null;
  blackoutForm.reset();
  byId("blackout-save").textContent = "Add blackout";
  byId("blackout-cancel").hidden = true;
}

function renderBlackouts(data) {
  blackouts = data;
  const mode = byId("blackout-mode");
  mode.setAttribute("aria-checked", String(data.enabled));
  mode.textContent = data.enabled ? "Manual schedule on" : "Manual schedule off";
  byId("blackout-status").textContent = data.active_until
    ? `Automated portfolio orders paused until ${gmt7(data.active_until)} ${DISPLAY_ZONE}.`
    : "No blackout is active.";
  const rows = data.events.map((entry) => {
    const event = new Date(entry.event_utc);
    const start = new Date(+event - entry.before_minutes * 60000);
    const end = new Date(+event + entry.after_minutes * 60000);
    const action = element("div", undefined, "button-row");
    const edit = element("button", "Edit", "secondary");
    edit.addEventListener("click", () => {
      editingBlackout = entry.id;
      blackoutForm.elements.label.value = entry.label;
      blackoutForm.elements.event.value = displayIso(event).slice(0, 16);
      blackoutForm.elements.before_minutes.value = entry.before_minutes;
      blackoutForm.elements.after_minutes.value = entry.after_minutes;
      byId("blackout-save").textContent = "Save changes";
      byId("blackout-cancel").hidden = false;
      blackoutForm.elements.event.focus();
    });
    const remove = element("button", "Delete", "secondary");
    remove.addEventListener("click", () => perform(remove, async () => {
      await changeBlackouts({ action: "delete", id: entry.id });
      if (editingBlackout === entry.id) resetBlackoutForm();
    }));
    action.append(edit, remove);
    return [entry.label || "Blackout", gmt7(event), gmt7(start), gmt7(end), action];
  });
  byId("blackout-list").replaceChildren(table(
    ["Event", "Event time (GMT+7)", "Pause starts (GMT+7)", "Pause ends (GMT+7)", "Actions"], rows, "No blackout events.",
  ));
}

async function loadBlackouts() {
  renderBlackouts(await api("/api/trading-blackouts"));
}

async function changeBlackouts(data) {
  renderBlackouts(await api("/api/trading-blackouts", { data }));
}

bindForm("blackout-form", async (fields) => {
  await changeBlackouts({
    action: editingBlackout === null ? "add" : "edit", id: editingBlackout,
    label: fields.label, event_utc: displayTimeToUtc(fields.event),
    before_minutes: Number(fields.before_minutes), after_minutes: Number(fields.after_minutes),
  });
  resetBlackoutForm();
});
byId("blackout-cancel").addEventListener("click", resetBlackoutForm);
byId("blackout-mode").addEventListener("click", (event) => {
  if (blackouts) perform(event.currentTarget, () => changeBlackouts({ action: "mode", enabled: !blackouts.enabled }));
});

function advance(control, count) {
  return perform(control, async () => {
    await api(accountPath("/advance"), { data: { count } });
    await loadDashboard();
  });
}

for (const item of document.querySelectorAll("[data-page]")) {
  item.addEventListener("click", () => showPage(item.dataset.page));
}
accountSelect.addEventListener("change", () => perform(null, loadDashboard));
byId("usage-refresh").addEventListener("click", loadUsage);
byId("usage-account").addEventListener("change", renderUsage);
byId("error-logs-refresh").addEventListener("click", () => updateErrorLogs());
byId("error-logs-older").addEventListener("click", () => updateErrorLogs("older"));
byId("error-logs-clear").addEventListener("click", () => updateErrorLogs("clear"));
byId("advance-one").addEventListener("click", (event) => advance(event.currentTarget, 1));
byId("advance-many").addEventListener("click", (event) => advance(event.currentTarget, 15));
byId("live-refresh").addEventListener("click", () => {
  const profile = liveProfile();
  if (profile) refreshLive(profile);
});
byId("live-fill-filters").addEventListener("input", () => {
  const profile = liveProfile();
  if (profile) liveFills(state.live.get(profile.id) ?? {});
});
byId("portfolio-import").addEventListener("change", (event) => {
  const input = event.currentTarget;
  const file = input.files[0];
  if (!file) return;
  perform(input, async () => {
    const result = await api("/api/portfolios", { file });
    state.portfolios = await api("/api/portfolios");
    state.selected = result.sha256;
    portfolios();
    input.value = "";
    status("Portfolio revision saved.");
  });
});

bindForm("account-form", async (data) => {
  const account = await api("/api/accounts", { data });
  await loadAccounts(account.id);
  showPage("overview");
  status("Simulation account created.");
});
bindForm("profile-form", async (data) => {
  const detected = state.detectedProfile;
  const verified = detected && detected.terminal_path === data.terminal_path.trim()
    && detected.data_path === data.data_path.trim() && detected.login === Number(data.login)
    && detected.server === data.server.trim();
  const fields = { ...data, login: Number(data.login) };
  if (verified) {
    for (const key of ["account_mode", "broker_trade_mode", "currency", "currency_digits"]) {
      if (detected[key] != null) fields[key] = detected[key];
    }
  }
  const profile = await api("/api/mt5/profiles", { data: fields });
  state.detectedProfile = null;
  await loadAccounts(profileValue(profile));
  await profiles();
  status("MT5 profile saved.");
});
byId("profile-probe").addEventListener("click", () => {
  const button = byId("profile-probe");
  perform(button, async () => {
    const fields = byId("profile-form").elements;
    const terminalPath = fields.terminal_path.value.trim();
    if (!terminalPath) throw new Error("Enter the MT5 terminal path.");
    const probe = await api("/api/mt5/probe", { data: { terminal_path: terminalPath } });
    const account = probe.account ?? probe;
    const identity = { ...probe, ...account, terminal_path: terminalPath };
    state.detectedProfile = identity;
    for (const key of ["terminal_path", "data_path", "login", "server"]) {
      if (identity[key] != null) fields[key].value = identity[key];
    }
    status("MT5 account detected " + account.login + " · " + account.server + " · " +
      mt5Money(account.balance, account.currency) + ".");
  });
});
bindForm("risk-form", async (data) => {
  for (const name of Object.keys(data)) if (name !== "day_timezone") data[name] = Number(data[name]);
  data.initial_margin /= 100;
  data.margin_budget /= 100;
  data.revision = state.account.revision;
  await api(accountPath("/risk"), { data });
  await loadDashboard();
  status("Risk limits saved.");
});
bindForm("global-risk-form", async (data) => {
  if (!state.globalRisk) return;
  const result = await api("/api/config/risk", { data: {
    daily_loss_pct: Number(data.daily_loss_pct), day_timezone: data.day_timezone.trim(),
    revision: state.globalRisk.revision,
  } });
  state.globalRisk = result;
  const profile = liveProfile();
  if (profile) await refreshLive(profile);
  status("Daily loss policy saved.");
});
bindForm("replay-form", async (data) => {
  const progress = byId("replay-progress");
  const replaySettings = { initial_equity: data.initial_equity, portfolio_sha256: data.portfolio_sha256 };
  progress.textContent = {
    archive: "Running replay on the local US100.cash M1 history…",
    "saved-archive": "Running replay on the saved MT5 M1 archive…",
    profile: "Loading M1 history from disk and requesting missing months from MT5…",
  }[data.source] ?? "Running replay…";
  progress.hidden = false;
  try {
    let replay;
    if (data.source === "archive") {
      replay = await api("/api/replay/archive", { data: replaySettings });
    } else if (data.source === "saved-archive") {
      if (!data.profile_id) throw new Error("Select an MT5 profile with a saved M1 archive.");
      replay = await api("/api/replay/saved-archive", { data: { ...replaySettings, profile_id: data.profile_id } });
    } else if (data.source === "upload") {
      if (!data.data.size) throw new Error("Select an M1 data file.");
      const timezone = data.timezone.trim();
      replay = await api("/api/replay/mt5", {
        file: data.data,
        headers: { "X-Initial-Equity": data.initial_equity, "X-Portfolio-Revision": data.portfolio_sha256,
          ...(timezone ? { "X-Source-Timezone": timezone } : {}) },
      });
    } else if (data.source === "profile") {
      if (!data.profile_id || !data.start_local || !data.end_local || !data.symbol) {
        throw new Error("Select an MT5 profile, symbol, and time range.");
      }
      replay = await api("/api/replay/profile", { data: {
        ...replaySettings, profile_id: data.profile_id, symbol: data.symbol,
        start_utc: displayTimeToUtc(data.start_local), end_utc: displayTimeToUtc(data.end_local),
      } });
    } else {
      replay = await api("/api/replay/demo", { data: replaySettings });
    }
    if (replay.strategy_portfolio?.sha256 !== replaySettings.portfolio_sha256) {
      throw new Error("The server returned a replay for a different portfolio revision.");
    }
    state.replay = replay;
    if (state.page === "replay") replayResult();
  } finally {
    progress.hidden = true;
  }
});

function configureReplay(source, profileId) {
  byId("replay-source").value = source;
  byId("replay-upload").hidden = source !== "upload";
  byId("replay-form").elements.timezone.disabled = source !== "upload";
  const usesProfile = source === "profile" || source === "saved-archive";
  byId("replay-profile").hidden = !usesProfile;
  byId("replay-profile-range").hidden = source !== "profile";
  if (usesProfile) {
    const select = byId("replay-profile-select");
    const current = profileId ?? select.value;
    const accounts = source === "saved-archive" ? state.profiles.filter(hasSavedArchive) : state.profiles;
    select.replaceChildren(...accounts.map((item) => new Option(item.name, item.id)));
    if (accounts.some((item) => item.id === current)) select.value = current;
  }
  const profiles = usesProfile
    ? state.profiles.filter((item) => item.id === byId("replay-profile-select").value) : state.profiles;
  const enabled = new Set(profiles.flatMap((item) => (item.allocations ?? [])
    .filter((allocation) => allocation.enabled).map((allocation) => allocation.sha256)));
  const choices = state.portfolios.filter((item) => (item.replay_compatible ?? item.signal_compatible) &&
    (source !== "demo" || item.signal_compatible));
  const active = choices.filter((item) => enabled.has(item.sha256));
  const select = byId("replay-portfolio");
  select.replaceChildren(new Option(choices.length ? "Select a portfolio revision" : "Import a compatible portfolio first", ""), ...choices.map((item) =>
    new Option(item.portfolio_id + " / " + item.sha256.slice(0, 12), item.sha256)));
  select.value = choices.some((item) => item.sha256 === state.replayPortfolio) ? state.replayPortfolio
    : (enabled.size === 1 && active.length === 1 ? active[0].sha256
      : enabled.size === 0 && choices.length === 1 ? choices[0].sha256 : "");
  updateReplayFields(select.value);
}

function updateReplayFields(sha256) {
  const portfolio = state.portfolios.find((item) => item.sha256 === sha256);
  byId("replay-form").elements.timezone.placeholder = portfolio?.metadata?.ACCOUNT_CONFIG?.source_timezone ?? "";
  const rules = byId("replay-rules");
  rules.hidden = !portfolio?.signal_compatible;
  rules.textContent = "Replay exits positions 30 minutes before the weekly market close and blocks entries until the next trading week. Portfolio export schedules include early-close exceptions.";
}

async function loadGlobalRisk() {
  state.globalRisk = await api("/api/config/risk");
  render();
}

byId("replay-source").addEventListener("change", (event) => {
  configureReplay(event.currentTarget.value);
});
byId("replay-profile-select").addEventListener("change", (event) => {
  configureReplay(byId("replay-source").value, event.currentTarget.value);
});
byId("replay-portfolio").addEventListener("change", (event) => {
  state.replayPortfolio = event.currentTarget.value;
  updateReplayFields(state.replayPortfolio);
});

window.addEventListener("resize", () => {
  if (state.page === "overview") {
    const profile = liveProfile();
    if (profile) liveOverview(profile, state.live.get(profile.id) ?? {});
    else if (state.account) overview();
  }
  if (state.page === "replay") replayResult();
});
setInterval(async () => {
  if (document.hidden) return;
  if (state.page === "usage") {
    await loadUsage();
    return;
  }
  if (state.page === "error-logs") {
    if (!viewingOlderErrors) await updateErrorLogs();
    return;
  }
  if (state.page === "blackouts") {
    await loadBlackouts().catch(() => {});
    return;
  }
  if (state.page === "portfolios") {
    document.querySelector("#portfolio-detail[open] .portfolio-performance")?.refreshPerformance();
    let observed;
    try {
      const [profiles, accounts] = await Promise.all([api("/api/mt5/profiles"), api("/api/accounts")]);
      state.accounts = keepCurrentAccounts(state.accounts, accounts);
      observed = new Map(profiles.map((profile) => [profile.id, profile]));
    } catch {
      observed = new Map();
    }
    state.profiles = state.profiles.map((profile) => ({
      ...profile, monitor_heartbeat: observed.get(profile.id)?.monitor_heartbeat,
      portfolio_runtime: observed.get(profile.id)?.portfolio_runtime ?? profile.portfolio_runtime,
      allocations: observed.get(profile.id)?.revision === profile.revision ? observed.get(profile.id).allocations : profile.allocations,
    }));
    const entries = portfolioAccounts();
    const accounts = new Map(entries.map(({ account }) => [account.id, account]));
    for (const target of document.querySelectorAll("[data-performance-portfolio]")) {
      const account = accounts.get(target.closest("[data-account-id]").dataset.accountId);
      const allocation = account?.allocations?.find((row) => row.sha256 === target.dataset.performancePortfolio);
      portfolioPerformanceFigures(target, allocation?.performance, account?.currency ?? "USD");
    }
    for (const target of document.querySelectorAll("[data-profit-portfolio]")) {
      portfolioProfitTotals(target, { sha256: target.dataset.profitPortfolio }, entries);
    }
    for (const target of document.querySelectorAll(".portfolio-monitor-beat")) {
      updateMonitorBeat(target, observed.get(target.dataset.profileId)?.monitor_heartbeat);
    }
    for (const target of document.querySelectorAll("[data-portfolio-blockers]")) {
      const profile = observed.get(target.dataset.portfolioBlockers);
      if (profile) renderPortfolioBlockers(target, profile.portfolio_runtime);
    }
    return;
  }
  const profile = liveProfile();
  if (profile && LIVE_PAGES.has(state.page)) refreshLive(profile, CACHED_DISPLAY_PAGES.has(state.page));
}, LIVE_POLL_MS);

perform(null, async () => {
  await Promise.all([
    loadAccounts(),
    api("/api/portfolios").then((portfolios) => { state.portfolios = portfolios; render(); }),
    loadGlobalRisk().catch(() => {}),
  ]);
});
