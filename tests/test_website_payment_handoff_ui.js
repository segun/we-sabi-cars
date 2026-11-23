// Run with: node tests/test_website_payment_handoff_ui.js
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor(tag = "") {
    this.tag = tag; this.children = []; this.handlers = {}; this.style = {}; this.dataset = {};
    this.hidden = false; this.disabled = false; this.value = ""; this.textContent = "";
    this.scrollHeight = this.scrollTop = this.clientHeight = 0;
  }
  addEventListener(type, handler) { this.handlers[type] = handler; }
  querySelector() { return sendButton; }
  replaceChildren(...children) { this.children = children; }
  append(...children) { this.children.push(...children); }
  focus() {}
  close() {}
}
const sendButton = new Element("button");
const script = fs.readFileSync(path.join(__dirname, "../src/car_finder/site/chat.js"), "utf8");
const settle = () => new Promise(resolve => setImmediate(resolve));

async function scenario(mode) {
  const elements = new Map();
  const element = selector => {
    if (!elements.has(selector)) elements.set(selector, new Element());
    return elements.get(selector);
  };
  const document = {hidden:false, querySelector:element, querySelectorAll:() => [],
    createElement:tag => new Element(tag), createTextNode:text => ({textContent:text}), addEventListener() {}};
  const calls = [], token = "a".repeat(43);
  const window = {location:{hash:`#pay=${token}`, pathname:"/chat", search:""}, history:{
    replaceState(_state, _title, url) { calls.push(["replace", url]); window.location.hash = ""; },
  }};
  const response = (status, body) => ({ok:status < 400, status, async json() { return body; }});
  async function fetch(url, options) {
    calls.push([url, options]);
    if (url === "/api/auth/handoff") {
      if (mode === "invalid" || mode === "invalid-signed-in") return response(400, {error:"This payment link is invalid or expired."});
      if (mode === "conflict") return response(409, {error:"This browser is signed in to another account."});
      return response(200, {csrf:"handoff-csrf", linked:true, plan:"Tier 2 monthly"});
    }
    if (url === "/api/session") return response(200, {authenticated:mode !== "invalid", csrf:"existing-csrf"});
    if (url === "/api/messages" && options.method !== "POST") return response(200, {
      messages:[{role:"assistant", text:"Need help? /paysupport. Open payment options: /pay.\n/pay_tier1_weekly_ngn — ₦25,000\n5 search results per day and 7 VIN checks per payment"}], pending:false,
    });
    if (url === "/api/messages") return response(202, {queued:true});
    throw new Error("Unexpected request: " + url);
  }
  const context = {document, fetch, window, URL, crypto:{randomUUID:() => "uuid"},
    sessionStorage:{getItem:() => null, removeItem() {}}, setInterval() {}};
  vm.runInNewContext(script, context);
  await settle();
  assert.deepEqual(calls[0], ["replace", "/chat"], "remove the credential before sending any requests");
  const auth = calls.find(call => call[0] === "/api/auth/handoff");
  assert.equal(JSON.parse(auth[1].body).token, token);
  return {element, calls};
}

function descendants(node) {
  return [node, ...(node.children || []).flatMap(descendants)];
}

(async () => {
  const success = await scenario("success");
  assert.equal(success.element("#registration").hidden, true);
  assert.equal(success.element("#message-input").disabled, false);
  assert.match(success.element("#chat-status").textContent, /Telegram connected/);
  const buttons = descendants(success.element("#messages")).filter(node => node.className === "payment-command");
  assert.deepEqual(buttons.map(button => button.textContent), ["/pay", "/pay_tier1_weekly_ngn"]);
  assert.equal(buttons.some(button => button.textContent === "/paysupport"), false);
  await buttons[0].handlers.click();
  await buttons[1].handlers.click();
  const sent = success.calls.filter(call => call[0] === "/api/messages" && call[1].method === "POST");
  assert.deepEqual(sent.map(call => JSON.parse(call[1].body).text), ["/pay", "/pay_tier1_weekly_ngn"]);
  assert.equal(sent[0][1].headers["X-CSRF-Token"], "handoff-csrf");

  const invalid = await scenario("invalid");
  assert.equal(invalid.element("#registration").hidden, false);
  assert.match(invalid.element("#registration-error").textContent, /invalid or expired/);

  const invalidSignedIn = await scenario("invalid-signed-in");
  assert.equal(invalidSignedIn.element("#message-input").disabled, false);
  assert.match(invalidSignedIn.element("#chat-error").textContent, /invalid or expired/);

  const conflict = await scenario("conflict");
  assert.equal(conflict.element("#message-input").disabled, false);
  assert.match(conflict.element("#chat-error").textContent, /another account/);
  console.log("Website payment handoff UI checks passed.");
})().catch(error => { console.error(error); process.exitCode = 1; });
