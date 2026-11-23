// Run with: node tests/test_payment_settings_ui.js
// Exercise the actual browser script with a small DOM and mocked HTTP responses.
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
    this.classList = {toggle() {}};
  }
  addEventListener(type, handler) { this.handlers[type] = handler; }
  querySelector() { return saveButton; }
  reset() { if (this.elements) for (const field of Object.values(this.elements)) field.value = ""; }
  close() { this.open = false; }
}

const elements = new Map();
const element = (selector) => {
  if (!elements.has(selector)) elements.set(selector, new Element());
  return elements.get(selector);
};
const form = element("#settings-form");
form.elements = Object.fromEntries([
  "payment_method", "ngn_bank", "usd_bank", "usd_tier1_weekly", "usd_tier1_monthly",
  "usd_tier2_monthly", "usd_tier3_monthly",
].map(name => [name, {value: ""}]));
const saveButton = new Element();
const document = {
  hidden: false,
  handlers: {},
  querySelector: element,
  querySelectorAll() { return []; },
  addEventListener(type, handler) { this.handlers[type] = handler; },
};

let settings = {
  payment_settings: {payment_method: "bank", ngn_bank: "Bank\nAccount 00123", usd_bank: "USD Bank",
    usd_tier1_weekly: "20.00", usd_tier1_monthly: "60.00", usd_tier2_monthly: "200.00", usd_tier3_monthly: "600.00"},
  ngn_prices: {tier1_weekly: 25000, tier1_monthly: 75000, tier2_monthly: 250000, tier3_monthly: 750000},
  star_prices: {tier1_weekly: 1000, tier1_monthly: 3000, tier2_monthly: 10000, tier3_monthly: 30000},
};
let postMode = "success", failNextSettings = false, lastPost;
const response = (status, body) => ({ok: status < 400, status, async json() { return body; }});
async function fetch(url, options) {
  if (url === "/api/session") return response(200, {authenticated: true, csrf: "test-csrf"});
  if (url === "/api/data") return response(500, {error: "Dashboard unavailable"});
  if (url === "/api/payment-settings" && options.method !== "POST") {
    if (failNextSettings) { failNextSettings = false; throw new Error("offline"); }
    return response(200, JSON.parse(JSON.stringify(settings)));
  }
  if (url === "/api/payment-settings") {
    lastPost = JSON.parse(options.body);
    if (postMode === "network") throw new Error("offline");
    if (postMode === "invalid") return response(400, {error: "Invalid price"});
    settings.payment_settings = {...settings.payment_settings, ...lastPost};
    failNextSettings = true;
    return response(200, {ok: true});
  }
  throw new Error("Unexpected request: " + url);
}
class FormData {
  constructor(value) { this.entries = Object.entries(value.elements).map(([key, field]) => [key, field.value]); }
  [Symbol.iterator]() { return this.entries[Symbol.iterator](); }
}
const context = {document, fetch, FormData, setInterval() {}, setTimeout() { return 0; }, clearTimeout() {}};
vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../src/car_finder/web/app.js"), "utf8"), context);
const settle = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  await settle();
  assert.equal(element("#app-view").hidden, false, "a dashboard error must not log the admin out");
  assert.equal(element("#toast").textContent, "Dashboard unavailable");

  const nav = {dataset: {view: "settings"}};
  await document.handlers.click({target: {closest: selector => selector === "[data-view]" ? nav : null}});
  await settle();
  assert.equal(form.hidden, false, "payment settings load independently of the dashboard");
  assert.match(element("#ngn-prices").innerHTML, /250,000/);
  assert.match(element("#star-prices").innerHTML, /10,000 Stars/);
  assert.equal(form.elements.usd_tier3_monthly.value, "600.00");

  form.elements.payment_method.value = "stars";
  form.handlers.submit({preventDefault() {}, currentTarget: form});
  await settle();
  assert.equal(lastPost.payment_method, "stars");
  assert.equal(lastPost.ngn_bank, "Bank\nAccount 00123");
  assert.equal(form.hidden, true);
  assert.match(element("#settings-status").textContent, /Settings were saved/);
  assert.equal(element("#settings-retry").hidden, false);

  element("#settings-retry").handlers.click({currentTarget: element("#settings-retry")});
  await settle();
  assert.equal(form.hidden, false);
  assert.equal(form.elements.payment_method.value, "stars");

  postMode = "invalid";
  form.handlers.submit({preventDefault() {}, currentTarget: form});
  await settle();
  assert.equal(form.hidden, false, "validation errors should leave the form editable");
  assert.equal(element("#toast").textContent, "Invalid price");

  postMode = "network";
  form.handlers.submit({preventDefault() {}, currentTarget: form});
  await settle();
  assert.equal(form.hidden, true);
  assert.match(element("#settings-status").textContent, /Could not confirm whether/);
  console.log("Payment settings UI checks passed.");
})().catch(error => { console.error(error); process.exitCode = 1; });
