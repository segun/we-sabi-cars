// Run with: node tests/test_model_usage_ui.js
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor() { this.value = "all"; this.hidden = false; this.open = false; this.textContent = ""; this.innerHTML = ""; this.classList = {toggle() {}}; }
  addEventListener() {}
  reset() {}
  close() { this.open = false; }
}
const elements = new Map();
const element = selector => { if (!elements.has(selector)) elements.set(selector, new Element()); return elements.get(selector); };
const document = {hidden: false, querySelector: element, querySelectorAll() {return [];}, addEventListener() {}};
const dashboard = {
  totals: {input_tokens: 100, output_tokens: 10, cached_tokens: 0, estimated_usd: "0.000015", runs: 1, web_search_calls: 0},
  users: [], payments: [], messages: [], search_usage: [], payment_settings: {}, reported_payments: 0, unread_messages: 0,
  agent_usage: [{agent: "<unsafe>", model: "gpt-6-luna", calls: 1, input_tokens: 100, output_tokens: 10,
                 web_search_calls: 0, estimated_usd: "0.000015", unpriced_components: 0}],
};
async function fetch(url) {
  const body = url === "/api/session" ? {authenticated: true, csrf: "token"} : dashboard;
  return {ok: true, status: 200, async json() {return body;}};
}
vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../src/car_finder/web/app.js"), "utf8"),
  {document, fetch, setInterval() {}, setTimeout() {return 0;}, clearTimeout() {}});
setImmediate(() => {
  const html = element("#agent-usage-table").innerHTML;
  assert.match(html, /&lt;unsafe&gt;/);
  assert(!html.includes("<unsafe>"));
  assert.match(html, /gpt-6-luna/);
  assert.match(html, /\$0\.000015/);
  console.log("Agent and model usage UI checks passed.");
});
