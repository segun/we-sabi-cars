// Run with: node tests/test_website_auth_ui.js
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor() {
    this.hidden = false; this.disabled = false; this.value = ""; this.textContent = "";
    this.style = {}; this.dataset = {}; this.handlers = {};
    this.scrollHeight = this.scrollTop = this.clientHeight = 0;
  }
  addEventListener(type, handler) { this.handlers[type] = handler; }
  querySelector() { return sendButton; }
  replaceChildren() {}
  append() {}
  focus() {}
  close() {}
}
const elements = new Map(), sendButton = new Element();
const element = selector => {
  if (!elements.has(selector)) elements.set(selector, new Element());
  return elements.get(selector);
};
const document = {hidden:false, querySelector:element, querySelectorAll:() => [],
  createElement:() => new Element(), createTextNode:text => ({textContent:text}), addEventListener() {}};
let sentEmail, verifiedCode;
const response = (status, body) => ({ok:status < 400, status, async json() { return body; }});
async function fetch(url, options) {
  if (url === "/api/session") return response(200, {authenticated:false});
  if (url === "/api/auth/start") { sentEmail = JSON.parse(options.body).email; return response(200, {challenge:"abc"}); }
  if (url === "/api/auth/verify") {
    verifiedCode = JSON.parse(options.body);
    return verifiedCode.code === "123456" ? response(200, {csrf:"test"}) : response(400, {error:"Incorrect code."});
  }
  if (url === "/api/messages") return response(200, {messages:[], pending:false});
  throw new Error("Unexpected request: " + url);
}
const context = {document, fetch, crypto:{randomUUID:() => "uuid"},
  sessionStorage:{getItem:() => null, removeItem() {}}, setInterval() {}};
vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../src/car_finder/site/chat.js"), "utf8"), context);
const settle = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  await settle();
  const form = element("#registration-form");
  assert.equal(element("#registration").hidden, false);
  element("#email").value = "olu@example.com";
  form.handlers.submit({preventDefault() {}});
  await settle();
  assert.equal(sentEmail, "olu@example.com");
  assert.equal(element("#code-field").hidden, false);
  assert.match(element("#registration-copy").textContent, /olu@example.com/);
  element("#email-code").value = "000000";
  form.handlers.submit({preventDefault() {}});
  await settle();
  assert.equal(element("#registration").hidden, false);
  assert.match(element("#registration-error").textContent, /incorrect/i);
  element("#email-code").value = "123456";
  form.handlers.submit({preventDefault() {}});
  await settle();
  assert.equal(verifiedCode.challenge, "abc");
  assert.equal(element("#registration").hidden, true);
  assert.equal(element("#message-input").disabled, false);
  console.log("Website email sign-in UI checks passed.");
})().catch(error => { console.error(error); process.exitCode = 1; });
