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
  showModal() { this.open = true; }
  close() { this.open = false; }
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
  const ref = "1".repeat(32);
  const local = mode.startsWith("local");
  window.location.hostname = local ? "localhost" : "nextline.chat";
  const overlay = {status:local ? "pending" : "paid", open:false};
  window.open = (...args) => calls.push(["new-tab", ...args]);
  window.Bachs = {
    Initialize(options) { calls.push(["initialize", options.baseUrl]); },
    Checkout:{
      async open({checkoutUrl, onEvent}) {
        overlay.open = true;
        overlay.event = type => onEvent({type, data:{status:"paid"}});
        calls.push(["overlay", checkoutUrl]);
      },
      close() { overlay.open = false; overlay.event("checkout.closed"); },
    },
  };
  document.head = {append(script) {
    calls.push(["script", script.src]);
    if (mode === "local-blocked") script.onerror(new Error("Blocked"));
    else script.onload();
  }};
  const timers = new Set();
  const storage = new Map();
  const tick = async () => {
    assert.equal(timers.size, 1);
    const [timer] = timers;
    timers.delete(timer);
    await timer();
    await settle();
  };
  const order = {reference:ref, code:"vin_check", kind:"vin", status:"quoted", amount:"1.50"};
  window.location.assign = url => calls.push(["redirect",url]);
  if (mode.startsWith("return")) window.location.hash = "#order=" + ref;
  if (mode === "return-suffix") window.location.hash += "?checkout_id=chk_test";
  if (mode === "return-query") window.location.search = "?checkout_id=chk_test";
  const response = (status, body) => ({ok:status < 400, status, async json() { return body; }});
  async function fetch(url, options) {
    calls.push([url, options]);
    if (url === "/api/plans") return response(200, {checkout:"sandbox", vin_enabled:true, vin_price_usd:"1.50",
      plans:[{code:"tier1_weekly", price_usd:"5.00", daily_results:5}]});
    if (url === "/api/checkout/quote") return response(200, order);
    if (url === "/api/checkout") return response(200, {...order,status:"pending",url:"https://sandbox-checkout.bachs.io/c/test"});
    if (url === "/api/orders/" + ref) return response(200, {...order, status:overlay.status});
    if (url === "/api/auth/handoff") {
      if (mode === "invalid" || mode === "invalid-signed-in") return response(400, {error:"This payment link is invalid or expired."});
      if (mode === "conflict") return response(409, {error:"This browser is signed in to another account."});
      return response(200, {csrf:"handoff-csrf", linked:true, plan:"Tier 2 monthly", name_required:mode === "missing-name"});
    }
    if (url === "/api/session") return response(200, {authenticated:mode !== "invalid", csrf:"existing-csrf"});
    if (url === "/api/messages" && options.method !== "POST") return response(200, {
      messages:[{role:"assistant", text:"Choose a plan or check with /pay."}], pending:false,
    });
    if (url === "/api/messages") return response(202, {queued:true});
    if (url === "/api/profile/name") return response(200, {name:JSON.parse(options.body).name});
    throw new Error("Unexpected request: " + url);
  }
  const context = {document, fetch, window, URL, crypto:{randomUUID:() => "uuid"},
    sessionStorage:{getItem:key => storage.get(key), setItem:(key,value) => storage.set(key,value),
      removeItem:key => storage.delete(key)},
    setTimeout(timer) { timers.add(timer); return timer; },
    clearTimeout(timer) { timers.delete(timer); }, setInterval() {}};
  vm.runInNewContext(script, context);
  await settle();
  assert.deepEqual(calls[0], ["replace", "/chat"], "remove the credential before sending any requests");
  if (mode.startsWith("return")) return {element,calls};
  const auth = calls.find(call => call[0] === "/api/auth/handoff");
  assert.equal(JSON.parse(auth[1].body).token, token);
  return {element, calls, overlay, tick, timers, storage};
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
  assert.deepEqual(buttons.map(button => button.textContent), ["/pay"]);
  assert.equal(success.element("#purchase").open, true);
  const options = descendants(success.element("#purchase-content")).filter(node => node.className?.includes("purchase-option"));
  assert.equal(options.length, 2);
  assert.equal(options[1].children[1].textContent, "$1.50");
  await options[1].handlers.click();
  const quote = success.calls.find(call => call[0] === "/api/checkout/quote");
  assert.deepEqual(JSON.parse(quote[1].body), {code:"vin_check"});
  assert.equal(quote[1].headers["X-CSRF-Token"], "handoff-csrf");
  assert.equal(success.calls.some(call => call[0] === "redirect"), false);
  assert.ok(!descendants(success.element("#purchase-content")).some(el => el.textContent.includes("test payment details")));
  async function openLocal(mode = "local") {
    const local = await scenario(mode);
    await descendants(local.element("#purchase-content")).find(el => el.className?.includes(" vin")).handlers.click();
    assert.ok(descendants(local.element("#purchase-content")).some(el => el.textContent.includes("automatically")));
    await local.element("#purchase-actions").children[0].handlers.click();
    assert.ok(!local.calls.some(([name]) => name === "redirect"));
    assert.deepEqual(local.calls.find(([name]) => name === "script"), ["script", "https://checkout.bachs.io/bachs.js"]);
    return local;
  }
  const local = await openLocal();
  assert.equal(local.element("#purchase").open, false);
  assert.deepEqual(local.calls.slice(-2), [
    ["initialize","https://sandbox-checkout.bachs.io"], ["overlay","https://sandbox-checkout.bachs.io/c/test"],
  ]);
  local.overlay.event("checkout.failed");
  local.overlay.status = "failed";
  await local.tick();
  assert.equal(local.overlay.open, true, "a failed attempt can be retried in the overlay");
  local.overlay.event("checkout.completed");
  await settle();
  assert.equal(local.overlay.open, false);
  assert.match(local.element("#purchase-status").textContent, /Waiting for confirmation/);
  assert.equal(local.element("#purchase-actions").children[0].textContent, "Check payment status");
  assert.equal(local.calls.filter(([name]) => name.startsWith("/api/orders/")).length, 2);
  local.overlay.status = "paid";
  await local.tick();
  assert.equal(local.element("#purchase-title").textContent, "Payment confirmed");
  assert.equal(local.storage.has("wesabicars_order"), false);
  assert.equal(local.timers.size, 0);

  const silent = await openLocal();
  silent.overlay.status = "paid";
  await silent.tick();
  assert.equal(silent.overlay.open, false);
  assert.equal(silent.element("#purchase-title").textContent, "Payment confirmed");
  assert.equal(silent.timers.size, 0);

  const cancelled = await openLocal();
  cancelled.overlay.event("checkout.closed");
  await settle();
  assert.match(cancelled.element("#purchase-status").textContent, /No payment has been confirmed/);
  assert.equal(cancelled.element("#purchase-actions").children[0].textContent, "Resume checkout");
  assert.equal(cancelled.storage.has("wesabicars_order"), false);
  cancelled.overlay.event("checkout.completed");
  await settle();
  assert.equal(cancelled.timers.size, 0, "late events from a closed overlay are ignored");

  const blocked = await openLocal("local-blocked");
  const fallback = blocked.element("#purchase-actions").children[0];
  assert.equal(fallback.textContent, "Open checkout in a new tab");
  fallback.handlers.click();
  await settle();
  assert.deepEqual(blocked.calls.find(([name]) => name === "new-tab"),
    ["new-tab", "https://sandbox-checkout.bachs.io/c/test", "_blank", "noopener,noreferrer"]);
  blocked.overlay.status = "paid";
  await blocked.tick();
  assert.equal(blocked.element("#purchase-title").textContent, "Payment confirmed");

  await success.element("#purchase-actions").children[0].handlers.click();
  const sent = success.calls.find(call => call[0] === "/api/checkout");
  assert.deepEqual(JSON.parse(sent[1].body), {reference:"1".repeat(32)});
  assert.equal(sent[1].headers["X-CSRF-Token"], "handoff-csrf");
  assert.deepEqual(success.calls.at(-1), ["redirect","https://sandbox-checkout.bachs.io/c/test"]);
  assert.ok(!success.calls.some(([name]) => name === "script"));
  for (const mode of ["return", "return-query", "return-suffix"]) {
    const returned = await scenario(mode);
    assert.match(returned.element("#purchase-status").textContent, /One VIN check was added/);
    assert.ok(returned.calls.some(call => call[0] === "/api/orders/" + "1".repeat(32)));
  }

  const missingName = await scenario("missing-name");
  assert.equal(missingName.element("#registration").hidden, false);
  assert.equal(missingName.element("#name-field").hidden, false);
  assert.equal(missingName.element("#message-input").disabled, true);
  missingName.element("#name").value = "Olu Akintayo";
  await missingName.element("#registration-form").handlers.submit({preventDefault() {}});
  assert.equal(missingName.element("#registration").hidden, true);
  assert.equal(missingName.element("#message-input").disabled, false);
  assert.match(missingName.element("#chat-status").textContent, /Telegram connected/);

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
