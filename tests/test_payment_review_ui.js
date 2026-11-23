// Run with: node tests/test_payment_review_ui.js
// Exercise the payment-review click handler with mocked dashboard and Telegram outcomes.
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
const payment = {reference: "CF-TEST", user_id: 100, plan_code: "tier2_monthly", currency: "NGN",
  claimed_amount: "250000.00", expected_amount: "250000.00", status: "reported", created_at: "2026-01-01T00:00:00Z"};
const dashboard = {
  totals: {input_tokens: 0, output_tokens: 0, cached_tokens: 0, estimated_usd: "0", runs: 0, web_search_calls: 0},
  users: [], payments: [payment], messages: [], search_usage: [], payment_settings: {}, reported_payments: 1, unread_messages: 0,
};
let notificationSent = true, failRefresh = false, lastReview;
const response = (status, body) => ({ok: status < 400, status, async json() { return body; }});
async function fetch(url, options) {
  if (url === "/api/session") return response(200, {authenticated: true, csrf: "test-csrf"});
  if (url === "/api/data") return failRefresh ? response(500, {error: "Dashboard unavailable"}) : response(200, dashboard);
  if (url === "/api/payments/review") {
    lastReview = JSON.parse(options.body);
    return response(200, {ok: true, notification_sent: notificationSent});
  }
  throw new Error("Unexpected request: " + url);
}
const context = {document, fetch, window: {confirm: () => true}, setInterval() {}, setTimeout() { return 0; }, clearTimeout() {}};
vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../src/car_finder/web/app.js"), "utf8"), context);
const settle = () => new Promise(resolve => setImmediate(resolve));

async function review(approve) {
  const button = new Element();
  button.dataset = {review: payment.reference, approve: String(approve)};
  await document.handlers.click({target: {closest: selector => selector === "[data-review]" ? button : null}});
  assert.equal(button.disabled, false);
}

(async () => {
  await settle();
  await review(true);
  assert.deepEqual(lastReview, {reference: payment.reference, approve: true});
  assert.match(element("#toast").textContent, /Payment verified and plan activated\. Customer notified\./);
  assert.equal(element("#toast").classes.get("error-toast"), false);

  notificationSent = false;
  await review(false);
  assert.deepEqual(lastReview, {reference: payment.reference, approve: false});
  assert.match(element("#toast").textContent, /Payment report rejected\. Customer notification could not be confirmed/);
  assert.match(element("#toast").textContent, /Contact them from their profile/);
  assert.equal(element("#toast").classes.get("error-toast"), true);

  failRefresh = true;
  await review(true);
  assert.match(element("#toast").textContent, /Payment verified and plan activated/);
  assert.match(element("#toast").textContent, /Customer notification could not be confirmed/);
  assert.match(element("#toast").textContent, /Refresh the page/);
  console.log("Payment review UI checks passed.");
})().catch(error => { console.error(error); process.exitCode = 1; });
