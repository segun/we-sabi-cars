// Run with: node tests/test_logs_ui.js
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor() { this.value = ""; this.hidden = false; this.disabled = false; this.open = false; this.textContent = ""; this.innerHTML = ""; this.handlers = {}; this.classList = {toggle() {}}; }
  addEventListener(type, handler) { this.handlers[type] = handler; }
  querySelector() { return saveButton; }
  reset() { if (this === element("#log-filter-form")) { for (const name of filters) element(name).value = ""; element("#log-service").value = "bot"; } }
  close() { this.open = false; }
}
const elements = new Map();
const element = selector => { if (!elements.has(selector)) elements.set(selector, new Element()); return elements.get(selector); };
const saveButton = new Element();
const filters = ["#log-service", "#log-filter-level", "#log-text", "#log-request-id", "#log-user-id", "#log-start", "#log-end"];
element("#log-service").value = "bot";
const document = {hidden:false, handlers:{}, querySelector:element, querySelectorAll() {return [];}, addEventListener(type, handler) {this.handlers[type] = handler;}};
const requests = [];
const response = (status, body) => ({ok:status < 400, status, async json() {return body;}});
async function fetch(url, options) {
  requests.push({url, options});
  if (url === "/api/session") return response(200, {authenticated:true, csrf:"secure-token"});
  if (url === "/api/data") return response(500, {error:"Dashboard unavailable"});
  if (url === "/api/log-settings" && options.method === "POST") return response(200, {level:JSON.parse(options.body).level});
  if (url === "/api/log-settings") return response(200, {level:"INFO"});
  if (url.startsWith("/api/logs?")) {
    const query = new URL(url, "https://admin.test").searchParams;
    if (query.has("before")) return response(200, {logs:[], next_before:null});
    return response(200, {logs:[{created_at:"2026-11-22T12:00:00Z", service:query.get("service"), level:"TRACE", message:"<script>alert(1)</script>", logger:"car_finder.agent", request_id:"telegram:123", user_id:100, details:{source:"cars.com"}}], next_before:42});
  }
  throw new Error("Unexpected request " + url);
}
const context = {document, fetch, URLSearchParams, setInterval() {}, setTimeout() {return 0;}, clearTimeout() {}};
vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../src/car_finder/web/app.js"), "utf8"), context);
const settle = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  await settle();
  const nav = {dataset:{view:"logs"}};
  await document.handlers.click({target:{closest:selector => selector === "[data-view]" ? nav : null}});
  await settle();
  assert(requests.some(request => request.url === "/api/logs?service=bot"), "bot must be the default service");
  assert.equal(element("#log-level").value, "INFO");
  assert.match(element("#logs-table").innerHTML, /&lt;script&gt;/, "entries must be escaped");
  assert(!element("#logs-table").innerHTML.includes("<script>"));
  element("#log-service").value = "website";
  element("#log-service").handlers.change();
  await settle();
  assert(requests.some(request => request.url === "/api/logs?service=website"));
  element("#log-filter-level").value = "ERROR";
  element("#log-text").value = "cars.com";
  element("#log-filter-form").handlers.submit({preventDefault() {}});
  await settle();
  assert(requests.some(request => request.url.includes("service=website&level=ERROR&text=cars.com")));
  element("#log-level").value = "TRACE";
  element("#log-level-form").handlers.submit({preventDefault() {}, currentTarget:element("#log-level-form")});
  await settle();
  const saved = requests.find(request => request.url === "/api/log-settings" && request.options.method === "POST");
  assert.equal(JSON.parse(saved.options.body).level, "TRACE");
  assert.equal(saved.options.headers["X-CSRF-Token"], "secure-token");
  await element("#log-older").handlers.click({currentTarget:element("#log-older")});
  assert.equal(element("#log-older").disabled, true);
  assert.equal(element("#log-newer").disabled, false);
  await element("#log-newer").handlers.click({currentTarget:element("#log-newer")});
  assert.equal(element("#log-newer").disabled, true);
  console.log("Application logs UI checks passed.");
})().catch(error => { console.error(error); process.exitCode = 1; });
