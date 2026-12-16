// Run with: node tests/test_admin_login_ui.js
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor() {
    this.hidden = true; this.textContent = ""; this.value = "";
    this.handlers = {}; this.classList = {toggle() {}};
  }
  addEventListener(type, handler) { this.handlers[type] = handler; }
  querySelector() { return submit; }
  reset() {}
}
const elements = new Map(), submit = new Element();
function element(selector) {
  if (!elements.has(selector)) elements.set(selector, new Element());
  return elements.get(selector);
}
const document = {hidden:false, querySelector:element, querySelectorAll:() => [], addEventListener() {}};
const response = (status, body) => ({ok:status < 400, status, async json() { return body; }});
const dashboard = {totals:{}, users:[], payments:[], messages:[], agent_usage:[], search_usage:[]};
let loginStatus = 401, sessionValid = false, refresh, dashboardWasVisible;
async function fetch(url, options) {
  assert.equal(options.credentials, "same-origin");
  if (url === "/api/session") return response(200, {authenticated:false});
  if (url === "/api/login") return response(loginStatus, loginStatus === 200 ? {csrf:"test"} :
    {error:"Incorrect username or password. One more failed attempt will permanently lock your account."});
  if (url === "/api/data") {
    dashboardWasVisible = !element("#app-view").hidden;
    return sessionValid ? response(200, dashboard) : response(401, {error:"Please sign in"});
  }
  throw new Error("Unexpected request " + url);
}
vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../src/car_finder/web/app.js"), "utf8"), {
  document, fetch, FormData:class { get(key) { return "test-" + key; } },
  setInterval(handler) { refresh = handler; }, setTimeout() {}, clearTimeout() {},
});
const settle = () => new Promise(resolve => setImmediate(resolve));
const form = element("#login-form");
const login = () => form.handlers.submit({preventDefault() {}, currentTarget:form});

(async () => {
  await settle();
  assert.equal(element("#login-view").hidden, false);
  await login();
  assert.match(element("#login-error").textContent, /One more failed attempt/);

  loginStatus = 200;
  await login();
  assert.equal(dashboardWasVisible, false, "keep the dashboard hidden until its session is verified");
  assert.equal(element("#login-view").hidden, false);
  assert.match(element("#login-error").textContent, /accepted.*cookies/i);
  assert.equal(submit.disabled, false);

  sessionValid = true;
  await login();
  assert.equal(element("#app-view").hidden, false);
  assert.equal(element("#login-error").textContent, "");
  sessionValid = false;
  refresh();
  await settle();
  assert.equal(element("#app-view").hidden, true);
  assert.equal(element("#login-view").hidden, false);
  assert.match(element("#login-error").textContent, /sign in again/i);
  console.log("Admin login and session recovery checks passed.");
})().catch(error => { console.error(error); process.exitCode = 1; });
