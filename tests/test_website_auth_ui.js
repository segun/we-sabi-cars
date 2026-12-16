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
  focus() { this.focused = true; }
  close() {}
}
const sendButton = new Element();
const script = fs.readFileSync(path.join(__dirname, "../src/car_finder/site/chat.js"), "utf8");
const html = fs.readFileSync(path.join(__dirname, "../src/car_finder/site/chat.html"), "utf8");
const emailDetails = html.match(/<div id="email-details">([\s\S]*?)<\/div>/)[1];
assert.doesNotMatch(emailDetails, /name="name"/, "the email sign-in screen must not ask for a name");
assert.match(html, /<div id="name-field" hidden>/);
assert.match(html, /id="email-code"[^>]+aria-describedby="code-warning"/);
const settle = () => new Promise(resolve => setImmediate(resolve));

async function page(state) {
  const elements = new Map(), calls = [];
  const element = selector => {
    if (!elements.has(selector)) elements.set(selector, new Element());
    return elements.get(selector);
  };
  element("#name-field").hidden = true;
  const document = {hidden:false, querySelector:element, querySelectorAll:() => [],
    createElement:() => new Element(), createTextNode:text => ({textContent:text}), addEventListener() {}};
  const response = (status, body) => ({ok:status < 400, status, async json() { return body; }});
  async function fetch(url, options) {
    const body = options.body ? JSON.parse(options.body) : null;
    calls.push({url, body, headers:options.headers});
    if (url === "/api/session") return response(200, {authenticated:state.authenticated && !state.lostCookie,
      csrf:"test", name_required:!state.name});
    if (url === "/api/auth/start") return response(200, {challenge:"abc", warning:state.warning});
    if (url === "/api/auth/verify") {
      if (body.code !== "123456") return response(400, {error:"Incorrect code. One more failed attempt will permanently lock your account."});
      if (state.verifyDenied) return response(401, {error:"Please register to start chatting."});
      state.authenticated = true;
      return response(200, {csrf:"test", name_required:!state.name});
    }
    if (url === "/api/profile/name") {
      if (state.expired || state.lostCookie) return response(401, {error:"Please sign in."});
      if (!body.name.trim()) return response(400, {error:"Please enter your full name."});
      state.name = body.name.trim();
      return response(200, {name:state.name});
    }
    if (url === "/api/messages") {
      if (state.lostCookie || state.expired) return response(401, {error:"Please register to start chatting."});
      return response(200, {messages:[], pending:false});
    }
    throw new Error("Unexpected request: " + url);
  }
  const context = {document, fetch, crypto:{randomUUID:() => "uuid"},
    sessionStorage:{getItem:() => null, removeItem() {}}, setInterval() {}};
  vm.runInNewContext(script, context);
  await settle();
  return {element, calls, refresh:context.refresh};
}

async function verifyEmail(view) {
  const form = view.element("#registration-form");
  view.element("#email").value = "olu@example.com";
  await form.handlers.submit({preventDefault() {}});
  const start = view.calls.find(call => call.url === "/api/auth/start");
  assert.equal(JSON.stringify(start.body), JSON.stringify({email:"olu@example.com"}));
  assert.equal(view.element("#code-field").hidden, false);
  assert.equal(view.element("#name-field").hidden, true);
  assert.match(view.element("#registration-copy").textContent, /olu@example.com/);
  view.element("#email-code").value = "000000";
  await form.handlers.submit({preventDefault() {}});
  assert.match(view.element("#registration-error").textContent, /One more failed attempt will permanently lock/);
  view.element("#email-code").value = "123456";
  await form.handlers.submit({preventDefault() {}});
  assert.equal(view.calls.findLast(call => call.url === "/api/auth/verify").body.challenge, "abc");
}

(async () => {
  const state = {authenticated:false, name:null};
  const first = await page(state);
  assert.equal(first.element("#registration").hidden, false);
  await verifyEmail(first);
  assert.equal(first.element("#registration").hidden, false);
  assert.equal(first.element("#name-field").hidden, false);
  assert.equal(first.element("#email-details").hidden, true);
  assert.equal(first.element("#code-field").hidden, true);
  assert.equal(first.element("#name-actions").hidden, false);
  assert.equal(first.element("#message-input").disabled, true);
  await first.refresh();
  assert.equal(first.calls.some(call => call.url === "/api/messages"), false, "wait for the full name before polling");
  assert.match(first.element("#registration-copy").textContent, /email.*verified/i);
  const form = first.element("#registration-form");
  first.element("#name").value = " ";
  await form.handlers.submit({preventDefault() {}});
  assert.match(first.element("#registration-error").textContent, /full name/i);
  first.element("#name").value = "Olu Akintayo";
  await form.handlers.submit({preventDefault() {}});
  assert.equal(first.calls.findLast(call => call.url === "/api/profile/name").headers["X-CSRF-Token"], "test");
  assert.equal(state.name, "Olu Akintayo");
  assert.equal(first.element("#registration").hidden, true);
  assert.equal(first.element("#message-input").disabled, false);

  const reload = await page(state);
  assert.equal(reload.element("#registration").hidden, true);
  assert.equal(reload.element("#message-input").disabled, false);
  assert.equal(reload.calls.some(call => call.url === "/api/profile/name"), false);

  state.authenticated = false;
  const returning = await page(state);
  await verifyEmail(returning);
  assert.equal(returning.element("#registration").hidden, true);
  assert.equal(returning.element("#name-field").hidden, true);
  assert.equal(returning.calls.some(call => call.url === "/api/profile/name"), false);

  const unfinished = await page({authenticated:true, name:null});
  assert.equal(unfinished.element("#registration").hidden, false);
  assert.equal(unfinished.element("#name-field").hidden, false);
  assert.equal(unfinished.element("#message-input").disabled, true);

  const expired = await page({authenticated:true, name:null, expired:true});
  expired.element("#name").value = "Olu Akintayo";
  await expired.element("#registration-form").handlers.submit({preventDefault() {}});
  assert.equal(expired.element("#email-details").hidden, false);
  assert.equal(expired.element("#name-field").hidden, true);
  assert.match(expired.element("#registration-error").textContent, /sign in again/i);

  for (const failedState of [{lostCookie:true}, {name:"Olu", lostCookie:true}, {verifyDenied:true}]) {
    const failed = await page(failedState);
    await verifyEmail(failed);
    if (failedState.lostCookie && !failedState.name) {
      await failed.refresh();
      assert.equal(failed.element("#name-field").hidden, false, "a background refresh must not dismiss registration");
      failed.element("#name").value = "Olu Akintayo";
      await failed.element("#registration-form").handlers.submit({preventDefault() {}});
      assert.match(failed.element("#registration-error").textContent, /save your name/i);
    }
    assert.equal(failed.element("#registration").hidden, false);
    assert.equal(failed.element("#email-details").hidden, false);
    assert.equal(failed.element("#email").value, "olu@example.com");
    assert.equal(failed.element("#email-code").value, "");
    assert.equal(failed.element("#registration-error").hidden, false);
    assert.match(failed.element("#registration-error").textContent, /new code/i);
    assert.equal(failed.element("#message-input").disabled, true);
    assert.equal(failed.element("#message-input").focused, undefined);
    assert.equal(failed.element("#registration-submit").disabled, false);
    const before = failed.calls.length;
    await failed.refresh();
    assert.equal(failed.calls.length, before, "no polling after sign-in fails");
    failedState.lostCookie = failedState.verifyDenied = false;
    await verifyEmail(failed);
    assert.equal(failed.element("#registration-error").hidden, true);
    assert.equal(failed.element("#name-field").hidden, !!failedState.name);
  }

  for (const action of ["refresh", "send"]) {
    const session = {authenticated:true, name:"Olu"};
    const active = await page(session);
    session.expired = true;
    if (action === "refresh") await active.refresh();
    else {
      active.element("#message-input").value = "Find a Toyota";
      active.element("#message-form").handlers.submit({preventDefault() {}});
      await settle();
      assert.equal(active.element("#message-input").value, "Find a Toyota");
    }
    assert.equal(active.element("#registration").hidden, false);
    assert.equal(active.element("#registration-error").hidden, false);
    assert.match(active.element("#registration-error").textContent, /sign in again/i);
    assert.equal(active.element("#message-input").disabled, true);
  }

  const warningState = {warning:"2 more failed attempts will permanently lock your account."};
  const waiting = await page(warningState);
  waiting.element("#email").value = "olu@example.com";
  await waiting.element("#registration-form").handlers.submit({preventDefault() {}});
  assert.equal(waiting.element("#registration-error").textContent, warningState.warning);
  warningState.warning = "One more failed attempt will permanently lock your account.";
  const resend = waiting.element("#resend-code"), event = {currentTarget:resend};
  const request = resend.handlers.click(event);
  event.currentTarget = null;
  await request;
  assert.equal(resend.disabled, false);
  assert.equal(waiting.element("#registration-error").textContent, warningState.warning);
  console.log("Website email sign-in UI checks passed.");
})().catch(error => { console.error(error); process.exitCode = 1; });
