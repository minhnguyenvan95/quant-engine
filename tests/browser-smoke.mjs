import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, readFile, realpath, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { basename, dirname, join } from "node:path";
import { setTimeout } from "node:timers/promises";

const [browserPath, python = "python", ...browserOptions] = process.argv.slice(2);
if (!browserPath) throw new Error("Pass a Chromium or Edge executable as the first argument.");
const work = await mkdtemp(join(tmpdir(), "quant-engine-browser-"));
const profile = join(work, "profile");
const children = [];
let socket;
let browserOutput = "";

function start(command, args) {
  const child = spawn(command, args, { windowsHide: true, stdio: ["ignore", "pipe", "pipe"] });
  children.push(child);
  child.stderr.on("data", () => {});
  return child;
}

async function until(check, attempts = 150) {
  for (let attempt = 0; attempt < attempts; attempt++) {
    const result = await check();
    if (result) return result;
    await setTimeout(100);
  }
  throw new Error("Timed out waiting for the browser or application.");
}

try {
  const app = start(python, ["-m", "quant_engine", "--port", "0", "--database", join(work, "smoke.sqlite3")]);
  let appOutput = "";
  app.stdout.on("data", (chunk) => { appOutput += chunk.toString(); });
  const address = await until(() => appOutput.match(/http:\/\/127\.0\.0\.1:\d+/)?.[0]);
  const browser = start(browserPath, [
    "--headless=new", "--disable-gpu", "--no-first-run", "--disable-background-networking",
    "--remote-debugging-port=0", "--user-data-dir=" + profile, ...browserOptions, "about:blank",
  ]);
  browser.stderr.on("data", (chunk) => { browserOutput = (browserOutput + chunk.toString()).slice(-3000); });
  const port = await until(async () => {
    try {
      return Number((await readFile(join(profile, "DevToolsActivePort"), "utf8")).split("\n")[0]);
    } catch {
      return null;
    }
  });
  const targets = await (await fetch("http://127.0.0.1:" + port + "/json/list", {
    signal: AbortSignal.timeout(8000),
  })).json();
  socket = new WebSocket(targets.find((target) => target.type === "page").webSocketDebuggerUrl);
  await once(socket, "open", { signal: AbortSignal.timeout(8000) });
  const pending = new Map();
  const errors = [];
  let serial = 0;
  socket.addEventListener("message", ({ data }) => {
    const response = JSON.parse(data);
    if (response.method === "Runtime.exceptionThrown") errors.push(response.params.exceptionDetails.text);
    const handler = pending.get(response.id);
    if (handler) {
      pending.delete(response.id);
      if (response.error) handler.reject(new Error(response.error.message));
      else handler.resolve(response.result);
    }
  });
  function send(method, params = {}) {
    return new Promise((resolve, reject) => {
      const id = ++serial;
      setTimeout(8000, undefined, { ref: false }).then(() => {
        if (pending.delete(id)) reject(new Error("Browser command timed out: " + method));
      });
      pending.set(id, { resolve, reject });
      socket.send(JSON.stringify({ id, method, params }));
    });
  }
  async function evaluate(expression) {
    const result = await send("Runtime.evaluate", { expression, returnByValue: true });
    if (result.exceptionDetails) throw new Error(result.exceptionDetails.text);
    return result.result.value;
  }
  await send("Runtime.enable");
  const apiPost = async (path, data) => {
    const response = await fetch(address + path, { method: "POST",
      headers: { "X-Quant-Engine": "1", "Content-Type": "application/json" }, body: JSON.stringify(data),
    });
    assert.ok(response.ok);
    return response.json();
  };
  const second = await apiPost("/api/accounts", { name: "Second simulation", initial_equity: 100_000, symbol: "US100.cash" });
  const [portfolio] = await (await fetch(address + "/api/portfolios")).json();
  await apiPost(`/api/accounts/${second.id}/allocations`, {
    sha256: portfolio.sha256, seed_budget: 1500, enabled: true, revision: 1,
  });
  await send("Page.navigate", { url: address });
  await until(() => evaluate("document.querySelector('#account-title')?.textContent"));
  assert.equal(await evaluate("document.documentElement.lang"), "en");
  await evaluate("document.querySelector('#advance-one').click()");
  await until(() => evaluate("!document.querySelector('#equity-chart').hidden && document.querySelector('#market-state').textContent.includes('GMT+7')"));
  assert.match(await evaluate("document.querySelector('#equity-chart').previousElementSibling.textContent"), /USD/);
  assert.match(await evaluate("document.querySelector('#drawdown-chart:not([hidden])').previousElementSibling.textContent"), /%/);
  await evaluate("document.querySelector('[data-page=fills]').click()");
  await until(() => evaluate("Boolean(document.querySelector('#fill-list tbody tr'))"));
  assert.match(await evaluate("document.querySelector('#fill-list tbody tr').textContent"), /p_e8c496f237fcec520c91.*lot/);
  assert.deepEqual(await evaluate(`(() => {
    liveFills({ snapshot: { account: { currency: "USD", observed_at: new Date().toISOString() }, deals: [{
      time_msc: Date.parse("2026-12-22T23:05:04Z"), time_utc: "2026-12-22T21:05:04+00:00", ticket: "123", type: 0,
    }] } });
    return Array.from(document.querySelector('#fill-list tbody tr').cells, cell => cell.textContent).slice(0, 2);
  })()`), ["2026-12-22 23:05:04", "2026-12-23 04:05:04"]);
  await evaluate("document.querySelector('[data-page=portfolios]').click()");
  assert.equal(await evaluate("document.querySelector('.account-select').hidden"), true);
  await until(() => evaluate("document.querySelector('#manual-portfolio-result').textContent.includes('No target set')"));
  assert.match(await evaluate("document.querySelector('#manual-portfolio-result').textContent"), /2,500\.00 USD/);
  assert.equal(await evaluate("document.querySelector('#manual-portfolio-form button').textContent"), "Submit");
  await evaluate(`(() => {
    const form = document.querySelector('#manual-portfolio-form');
    form.elements.net_target.value = '-0.4';
    form.requestSubmit();
  })()`);
  await until(() => evaluate("document.querySelector('#manual-portfolio-result').textContent.includes('Short')"));
  assert.match(await evaluate("document.querySelector('#manual-portfolio-result').textContent"), /-1,000\.00 USD/);
  await evaluate(`(() => {
    const form = document.querySelector('#manual-portfolio-form');
    form.elements.net_target.value = '0';
    form.requestSubmit();
  })()`);
  await until(() => evaluate("document.querySelector('#manual-portfolio-result').textContent.includes('Flat')"));
  await until(() => evaluate("document.querySelectorAll('.portfolio-account-row').length === 2"));
  assert.equal(await evaluate("document.querySelector('.portfolio-card .portfolio-revision').textContent"),
    `Revision ${portfolio.sha256.slice(0, 12)}`);
  const secondRow = `.portfolio-account-row[data-account-id="${second.id}"]`;
  assert.match(await evaluate(`document.querySelector(${JSON.stringify(secondRow)}).textContent`), /1,500\.00 USD/);
  assert.match(await evaluate("document.querySelector('[data-profit-portfolio]').textContent"), /Simulation Net Profit .*USD/);
  assert.match(await evaluate("document.querySelector('.portfolio-card-stats').textContent"), /Full History Max Drawdown · -7\.87%/);
  assert.match(await evaluate(`document.querySelector(${JSON.stringify(secondRow)}).textContent`), /Est\. Max Drawdown · -118\.12 USD/);
  const secondSwitch = `${secondRow} [role="switch"]`;
  await evaluate(`document.querySelector(${JSON.stringify(secondSwitch)}).click()`);
  await until(() => evaluate(`document.querySelector(${JSON.stringify(secondSwitch)}).getAttribute('aria-checked') === 'false'`));
  assert.equal(await evaluate(`document.querySelector('.portfolio-account-row [role="switch"]').getAttribute('aria-checked')`), "true");
  await evaluate(`Array.from(document.querySelectorAll('#portfolio-list button'))
    .find((control) => control.textContent === 'View Portfolio').click()`);
  await until(() => evaluate("document.querySelector('#portfolio-detail').open"));
  assert.equal(await evaluate("document.querySelector('#portfolio-detail .portfolio-revision').textContent"),
    `Revision ${portfolio.sha256.slice(0, 12)}`);
  await until(() => evaluate("document.querySelectorAll('.portfolio-performance canvas:not([hidden])').length === 3"));
  assert.match(await evaluate("document.querySelector('.portfolio-performance .portfolio-live-figures').textContent"), /Net Profit .*USD/);
  await send("Input.dispatchMouseEvent", { type: "mousePressed", x: 2, y: 2, button: "left", clickCount: 1 });
  await send("Input.dispatchMouseEvent", { type: "mouseReleased", x: 2, y: 2, button: "left", clickCount: 1 });
  assert.equal(await evaluate("document.querySelector('#portfolio-detail').open"), true);
  assert.equal(await evaluate("document.querySelector('#portfolio-detail svg.portfolio-graph').getAttribute('role')"), "img");
  assert.equal(await evaluate("document.querySelector('#portfolio-detail form select') === null"), true);
  await evaluate(`{
    const originalFetch = window.fetch;
    const account = { id: "a".repeat(32), revision: 8, mappings: { US100: { feed_verified: true, archive_digest: "b".repeat(64) } } };
    const form = liveArchiveForm(account, { sha256: ${JSON.stringify(portfolio.sha256)} }, (updated) => {
      window.reusedArchive = updated.revision;
      form.remove();
    });
    window.fetch = (path, init) => {
      if (!path.endsWith("/reuse-live-feed")) return originalFetch(path, init);
      window.fetch = originalFetch;
      window.reuseRequest = JSON.parse(init.body);
      return Promise.resolve(new Response(JSON.stringify({ revision: 9 })));
    };
    document.querySelector("#portfolio-detail").append(form);
    form.open = true;
    form.querySelector("button").click();
  }`);
  await until(() => evaluate("window.reusedArchive === 9"));
  assert.deepEqual(await evaluate("window.reuseRequest"), { revision: 8, sha256: portfolio.sha256 });
  assert.equal(await evaluate("document.querySelectorAll('#portfolio-detail [role=switch]').length"), 2);
  assert.equal(await evaluate("document.querySelectorAll('#portfolio-detail input[type=checkbox]').length"), 0);
  assert.equal(await evaluate("document.querySelector('#portfolio-detail').textContent.includes('SHA-256')"), false);
  assert.deepEqual(await evaluate(`Array.from(document.querySelectorAll('#portfolio-detail tbody tr'),
    (row) => row.cells[0].textContent)`), ["Development", "Validation", "Full History"]);
  assert.equal(await evaluate("document.querySelector('#portfolio-list .portfolio-card').getAttribute('role')"), "button");
  await evaluate(`document.querySelector('[aria-label="Zoom in"]').click()`);
  assert.equal(await evaluate("document.querySelector('.portfolio-zoom-value').textContent"), "125%");
  assert.equal(await evaluate(`(() => {
    const viewport = document.querySelector('.portfolio-diagram-viewport');
    return viewport.scrollWidth > viewport.clientWidth;
  })()`), true);
  const drag = await evaluate(`(() => {
    const viewport = document.querySelector('.portfolio-diagram-viewport');
    viewport.scrollIntoView({ block: 'center', behavior: 'instant' });
    viewport.scrollLeft = 0;
    const bounds = viewport.getBoundingClientRect();
    const x = Math.floor(bounds.left + Math.min(180, viewport.clientWidth / 2));
    const y = Math.max(12, Math.floor(bounds.top + Math.min(30, viewport.clientHeight / 2)));
    if (!viewport.contains(document.elementFromPoint(x, y))) throw new Error("Diagram is outside the pointer viewport");
    return { x, y,
      left: viewport.scrollLeft };
  })()`);
  await send("Input.dispatchMouseEvent", { type: "mouseMoved", x: drag.x, y: drag.y });
  await send("Input.dispatchMouseEvent", { type: "mousePressed", x: drag.x, y: drag.y, button: "left", buttons: 1, clickCount: 1 });
  await until(() => evaluate("document.querySelector('.portfolio-diagram-viewport').classList.contains('is-dragging')"));
  await send("Input.dispatchMouseEvent", { type: "mouseMoved", x: drag.x - 45, y: drag.y, buttons: 1 });
  await send("Input.dispatchMouseEvent", { type: "mouseReleased", x: drag.x - 45, y: drag.y, button: "left", clickCount: 1 });
  await until(() => evaluate(`document.querySelector('.portfolio-diagram-viewport').scrollLeft > ${drag.left}`));
  await evaluate(`Array.from(document.querySelectorAll('.portfolio-zoom-toolbar button'))
    .find((control) => control.textContent === 'Fit to Width').click()`);
  assert.equal(await evaluate("document.querySelector('.portfolio-zoom-value').textContent"), "100%");
  const secondEditor = `.portfolio-allocation-editor[data-account-id="${second.id}"]`;
  assert.match(await evaluate(`(() => {
    const editor = document.querySelector(${JSON.stringify(secondEditor)});
    const amount = editor.querySelector('input[type=number]');
    amount.value = '3000';
    amount.dispatchEvent(new Event('input', { bubbles: true }));
    return editor.querySelector('output').textContent;
  })()`), /Estimated Max Drawdown \(Full History\) · -236\.25 USD/);
  await evaluate(`document.querySelector(${JSON.stringify(secondEditor)}).querySelector('form').requestSubmit()`);
  await until(() => evaluate(`document.querySelector(${JSON.stringify(secondEditor)}).textContent.includes('Allocation saved.')`));
  assert.match(await evaluate(`document.querySelector(${JSON.stringify(secondRow)}).textContent`), /Est\. Max Drawdown · -236\.25 USD/);
  await evaluate(`{
    document.querySelector('#portfolio-detail .panel-heading button').click();
    const confirm = window.confirm;
    window.confirm = () => true;
    Array.from(document.querySelectorAll('.portfolio-card button'))
      .find((control) => control.textContent === 'Delete Portfolio').click();
    window.confirm = confirm;
  }`);
  await until(() => evaluate("document.querySelector('#status').textContent.includes('Portfolio deleted')"));
  assert.deepEqual(await (await fetch(address + "/api/portfolios")).json(), []);
  await evaluate("document.querySelector('[data-page=accounts]').click()");
  assert.equal(await evaluate("document.querySelector('.account-select').hidden"), true);
  await evaluate("document.querySelector('[data-page=usage]').click()");
  await until(() => evaluate("document.querySelector('#usage-metrics').textContent.includes('Trade Attempts Today')"));
  assert.equal(await evaluate("document.querySelectorAll('#usage-chart [role=meter]').length"), 25);
  assert.equal(await evaluate(`(() => {
    const chart = document.querySelector('#usage-chart');
    const bounds = chart.getBoundingClientRect();
    return Array.from(chart.querySelectorAll('.usage-bar-track, .usage-bar span'))
      .every((item) => item.getBoundingClientRect().bottom <= bounds.bottom);
  })()`), true);
  const blockedOrder = await fetch(address + "/api/mt5/profiles/" + "a".repeat(32) + "/market-orders", {
    method: "POST", headers: { "X-Quant-Engine": "1", "Content-Type": "application/json" },
    body: JSON.stringify({ confirmed: false }),
  });
  assert.equal(blockedOrder.status, 400);
  await evaluate("document.querySelector('[data-page=error-logs]').click()");
  await until(() => evaluate("document.querySelector('#error-logs-list').textContent.includes('Manual MT5 order')"));
  await evaluate(`(() => {
    const confirm = window.confirm;
    window.confirm = () => true;
    document.querySelector('#error-logs-clear').click();
    window.confirm = confirm;
  })()`);
  await until(() => evaluate("document.querySelector('#error-logs-list').textContent.includes('No errors recorded')"));
  assert.equal(await evaluate("document.querySelector('#error-logs-clear').disabled"), true);
  await evaluate("document.querySelector('[data-page=risk]').click(); document.querySelector('#risk-form button').click()");
  await until(() => evaluate("document.querySelector('#status').textContent.includes('Risk limits saved')"));
  await evaluate("document.querySelector('[data-page=replay]').click()");
  assert.equal(await evaluate("document.querySelector('.account-select').hidden"), true);
  assert.equal(await evaluate("document.querySelector('#replay-source').value"), "archive");
  assert.equal(await evaluate("document.querySelector('#replay-portfolio').value"), "");
  const registered = await fetch(address + "/api/portfolios", { method: "POST", headers: { "X-Quant-Engine": "1" },
    body: await readFile(new URL("../trading_portfolio.py", import.meta.url)) });
  assert.equal(registered.status, 201);
  await evaluate("document.querySelector('[data-page=replay]').click()");
  const selectedRevision = await until(() => evaluate("document.querySelector('#replay-portfolio').value"));
  assert.match(selectedRevision, /^[a-f0-9]{64}$/);
  assert.equal(await evaluate(`(() => {
    const run = document.querySelector('#replay-form button');
    run.click();
    return run.disabled && !document.querySelector('#replay-progress').hidden;
  })()`), true);
  await until(() => evaluate("!document.querySelector('#replay-result').hidden || !document.querySelector('#status').hidden"), 450);
  if (await evaluate("document.querySelector('#replay-result').hidden")) {
    assert.match(await evaluate("document.querySelector('#status').textContent"), /Local history is missing/);
    await evaluate("configureReplay('demo'); document.querySelector('#replay-form button').click()");
    await until(() => evaluate("!document.querySelector('#replay-result').hidden"));
  } else {
    assert.match(await evaluate("document.querySelector('#replay-detail').textContent"), /US100\.cash_M1_202101212200_202612112349\.csv/);
  }
  assert.match(await evaluate("document.querySelector('#replay-metrics').textContent"), /Final Equity/);
  assert.match(await evaluate("document.querySelector('#replay-chart:not([hidden])').previousElementSibling.textContent"), /USD/);
  assert.match(await evaluate("document.querySelector('#replay-drawdown-chart:not([hidden])').previousElementSibling.textContent"), /%/);
  await send("Emulation.setTimezoneOverride", { timezoneId: "America/Los_Angeles" });
  await evaluate(`{
    const fetchOriginal = window.fetch;
    window.fetch = (url, init) => {
      if (url !== "/api/replay/profile") return fetchOriginal(url, init);
      window.fetch = fetchOriginal;
      window.replayRequest = JSON.parse(init.body);
      return Promise.resolve(new Response(JSON.stringify({
        ...state.replay,
        archive: undefined,
        mt5_history: { symbol: "US100.cash", cached_bars: 20, downloaded_bars: 10 },
      })));
    };
    state.profiles = [{ id: "replay-test", name: "MT5" }];
    configureReplay("profile", "replay-test");
    const form = document.querySelector('#replay-form');
    form.elements.start_local.value = "2026-12-01T22:26";
    form.elements.end_local.value = "2026-12-17T22:26";
    form.requestSubmit(form.querySelector('button'));
  }`);
  const replayRequest = await until(() => evaluate("window.replayRequest"));
  assert.equal(replayRequest.portfolio_sha256, selectedRevision);
  assert.equal(replayRequest.start_utc, "2026-12-01T15:26:00.000Z");
  assert.equal(replayRequest.end_utc, "2026-12-17T15:26:00.000Z");
  await until(() => evaluate("document.querySelector('#replay-detail').textContent.includes('Candles from Local Cache')"));
  await send("Emulation.setDeviceMetricsOverride", { width: 390, height: 844, deviceScaleFactor: 1, mobile: true });
  await evaluate("document.querySelector('[data-page=overview]').click()");
  assert.equal(await evaluate("document.documentElement.scrollWidth <= innerWidth"), true);
  assert.deepEqual(errors, []);
  console.log("English UI smoke test passed.");
} catch (error) {
  if (browserOutput) console.error(browserOutput);
  throw error;
} finally {
  socket?.close();
  for (const child of children.reverse()) {
    if (child.exitCode === null) {
      const exited = once(child, "exit");
      child.kill();
      await Promise.race([exited, setTimeout(2000)]);
    }
  }
  const resolved = await realpath(work);
  if (dirname(resolved) === await realpath(tmpdir()) && basename(resolved).startsWith("quant-engine-browser-")) {
    await rm(resolved, { force: true, recursive: true, maxRetries: 2 }).catch(() => {});
  }
}
