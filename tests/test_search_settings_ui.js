// Run with: node tests/test_search_settings_ui.js
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor() { this.value = ""; this.hidden = false; this.disabled = false; this.open = false; this.textContent = ""; this.innerHTML = ""; this.handlers = {}; this.classList = {toggle() {}}; }
  addEventListener(type, handler) { this.handlers[type] = handler; }
  querySelector() { return saveButton; }
  reset() {}
  close() { this.open = false; }
}
const elements = new Map();
const element = selector => { if (!elements.has(selector)) elements.set(selector, new Element()); return elements.get(selector); };
const saveButton = new Element();
const document = {hidden: false, handlers: {}, querySelector: element, querySelectorAll() {return [];}, addEventListener(type, handler) {this.handlers[type] = handler;}};
const dashboard = {totals:{input_tokens:0, output_tokens:0, runs:0}, users:[], payments:[], messages:[], search_usage:[], agent_usage:[], payment_settings:{}, reported_payments:0, unread_messages:0};
let sites = ["jiji.ng"], failLoad = true;
const requests = [];
async function fetch(url, options) {
  requests.push({url, options});
  let body;
  if (url === "/api/session") body = {authenticated:true, csrf:"csrf-test"};
  else if (url === "/api/data") body = dashboard;
  else if (url === "/api/search-settings") {
    if (options.method === "POST") sites = JSON.parse(options.body).blocked_sites;
    else if (failLoad) { failLoad = false; throw new Error("offline"); }
    body = {blocked_sites: sites};
  } else throw new Error("Unexpected request " + url);
  return {ok:true, status:200, async json() {return body;}};
}
vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../src/car_finder/web/app.js"), "utf8"),
  {document, fetch, setInterval() {}, setTimeout() {return 0;}, clearTimeout() {}});
const settle = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  await settle();
  await document.handlers.click({target:{closest:selector => selector === "[data-view]" ? {dataset:{view:"search-settings"}} : null}});
  await settle();
  assert.equal(element("#search-settings-form").hidden, true);
  assert.equal(element("#search-settings-retry").hidden, false);
  element("#search-settings-retry").handlers.click({currentTarget:element("#search-settings-retry")});
  await settle();
  assert.equal(element("#search-settings-form").hidden, false);
  assert.equal(element("#blocked-sites").value, "jiji.ng");
  element("#blocked-sites").value = "jiji.ng\n cars.example.com, dealer.example.org";
  element("#search-settings-form").handlers.submit({preventDefault() {}, currentTarget:element("#search-settings-form")});
  await settle();
  const request = requests.find(item => item.url === "/api/search-settings" && item.options.method === "POST");
  assert.deepEqual(JSON.parse(request.options.body), {blocked_sites:["jiji.ng", "cars.example.com", "dealer.example.org"]});
  assert.equal(request.options.headers["X-CSRF-Token"], "csrf-test");
  assert.match(element("#toast").textContent, /saved/i);
  assert.equal(saveButton.disabled, false);
  console.log("Blocked site settings UI checks passed.");
})().catch(error => { console.error(error); process.exitCode = 1; });
