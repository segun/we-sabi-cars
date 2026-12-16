// Run with: node tests/test_payment_review_ui.js
// The dashboard must expose only read-only Bachs payment history.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor() {
    this.hidden = false;
    this.disabled = false;
    this.open = false;
    this.value = "";
    this.textContent = "";
    this.innerHTML = "";
    this.handlers = {};
    this.classes = new Map();
    this.classList = {toggle: (name, active) => this.classes.set(name, active)};
  }
  addEventListener(type, handler) { this.handlers[type] = handler; }
  reset() {}
  close() { this.open = false; }
}

const elements = new Map();
const element = selector => {
  if (!elements.has(selector)) elements.set(selector, new Element());
  return elements.get(selector);
};
const document = {
  hidden: false,
  handlers: {},
  querySelector: element,
  querySelectorAll() { return []; },
  addEventListener(type, handler) { this.handlers[type] = handler; },
};
const payment = {reference:"test-reference", code:"tier2_monthly", environment:"sandbox", kind:"plan",
  user_id:100, full_name:"Customer <test>", amount:"30.00", charged_amount:"45000", charged_currency:"NGN",
  status:"paid", fee_usd:"1.90", paid_at:"2026-12-01T00:00:00Z"};
const dashboard = {
  totals: {input_tokens: 0, output_tokens: 0, cached_tokens: 0, estimated_usd: "0", runs: 0, web_search_calls: 0},
  users: [], payments: [payment], messages: [], search_usage: [], payment_settings: {}, reported_payments: 1, unread_messages: 0,
};
const response = (status, body) => ({ok: status < 400, status, async json() { return body; }});
async function fetch(url, options) {
  if (url === "/api/session") return response(200, {authenticated: true, csrf: "test-csrf"});
  if (url === "/api/data") return response(200, dashboard);
  throw new Error("Unexpected request: " + url);
}
const context = {document, fetch, window: {confirm: () => true}, setInterval() {}, setTimeout() { return 0; }, clearTimeout() {}};
vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../src/car_finder/web/app.js"), "utf8"), context);
const settle = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  await settle();
  const table = element("#payments-table").innerHTML;
  assert.match(table, /test-reference/);
  assert.match(table, /Customer &lt;test&gt;/);
  assert.match(table, /NGN 45000/);
  assert.match(table, /\$30.00/);
  assert.match(table, /\$1.90/);
  assert.doesNotMatch(table, /approve|button|reject/i);
  console.log("Read-only Bachs dashboard passed.");
})().catch(error => { console.error(error); process.exitCode = 1; });
