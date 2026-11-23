// Run with: node tests/test_model_settings_ui.js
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
const roles = ["criteria", "conversation", "search", "photo_search", "location", "schedule"];
const settings = {
  roles: roles.map(id => ({id, label: id === "search" ? "Search agent" : id})),
  models: Object.fromEntries(roles.map(id => [id, ["search", "photo_search", "location"].includes(id) ? "gpt-6.1-terra" : "gpt-6-luna"])),
  options: [
    {id:"gpt-6-luna", label:"GPT-6 Luna", input:"0.10", output:"0.50"},
    {id:"gpt-6.1-terra", label:"GPT-6.1 Terra", input:"1.00", output:"5.00"},
    {id:"gpt-6.2-sol", label:"GPT-6.2 Sol", input:"2.00", output:"10.00"},
  ],
};
const dashboard = {totals:{input_tokens:0, output_tokens:0, runs:0}, users:[], payments:[], messages:[], search_usage:[], agent_usage:[], payment_settings:{}, reported_payments:0, unread_messages:0};
const requests = [];
async function fetch(url, options) {
  requests.push({url, options});
  let body;
  if (url === "/api/session") body = {authenticated:true, csrf:"csrf-test"};
  else if (url === "/api/data") body = dashboard;
  else if (url === "/api/model-settings") {
    if (options.method === "POST") Object.assign(settings.models, JSON.parse(options.body).models);
    body = settings;
  } else throw new Error("Unexpected request " + url);
  return {ok:true, status:200, async json() {return body;}};
}
vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../src/car_finder/web/app.js"), "utf8"),
  {document, fetch, setInterval() {}, setTimeout() {return 0;}, clearTimeout() {}});
const settle = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  await settle();
  await document.handlers.click({target:{closest:selector => selector === "[data-view]" ? {dataset:{view:"models"}} : null}});
  await settle();
  assert.match(element("#model-settings-list").innerHTML, /Search agent/);
  assert.match(element("#model-settings-list").innerHTML, /GPT-6 Luna · \$0\.10 \/ \$0\.50/);
  assert.equal(element("#model-settings-form").hidden, false);
  for (const role of roles) element(`#agent-model-${role}`).value = settings.models[role];
  element("#agent-model-search").value = "gpt-6-luna";
  element("#model-settings-form").handlers.submit({preventDefault() {}, currentTarget:element("#model-settings-form")});
  await settle();
  const request = requests.find(item => item.url === "/api/model-settings" && item.options.method === "POST");
  assert.deepEqual(JSON.parse(request.options.body), {models:{search:"gpt-6-luna"}});
  assert.equal(request.options.headers["X-CSRF-Token"], "csrf-test");
  assert.match(element("#toast").textContent, /saved for new requests/);
  assert.equal(saveButton.disabled, false);
  console.log("Agent model settings UI checks passed.");
})().catch(error => { console.error(error); process.exitCode = 1; });
