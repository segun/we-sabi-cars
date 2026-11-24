// Run with: node tests/test_website_chat_ui.js
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor(tagName = "") {
    this.tagName = tagName;
    this.children = [];
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.textContent = "";
    this.style = {};
    this.dataset = {};
    this.handlers = {};
    this.firstChild = {textContent: ""};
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

const elements = new Map();
const element = selector => {
  if (!elements.has(selector)) elements.set(selector, new Element());
  return elements.get(selector);
};
const sendButton = new Element();
const commands = ["/schedule", "/locations", "/sites"].map(value => {
  const button = new Element();
  button.dataset.command = value;
  return button;
});
const html = fs.readFileSync(path.join(__dirname, "../src/car_finder/site/chat.html"), "utf8");
for (const value of ["/locations", "/sites"]) {
  assert.ok(html.includes(`data-command="${value}"`), `${value} must be visible in the commands menu`);
}
const document = {
  hidden: false,
  querySelector: element,
  querySelectorAll: selector => selector === "[data-command]" ? commands : [],
  createElement: tagName => new Element(tagName),
  createTextNode: text => ({textContent: text}),
  addEventListener() {},
};

let messageAttempts = [];
let nextUuid = 0;
const response = (status, data) => ({ok: status < 400, status, async json() { return data; }});
async function fetch(url, options) {
  if (url === "/api/session") return response(200, {authenticated: true, csrf: "test"});
  if (url === "/api/messages" && options.method !== "POST") return response(200, {messages: [], pending: false});
  if (url === "/api/messages") {
    messageAttempts.push(JSON.parse(options.body));
    if (messageAttempts.length === 1) throw new Error("connection lost");
    return response(202, {queued: false});
  }
  throw new Error("Unexpected request: " + url);
}
const context = {document, fetch, URL, crypto: {randomUUID: () => `uuid-${++nextUuid}`},
  sessionStorage: {getItem: () => null, removeItem() {}}, setInterval() {}};
vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../src/car_finder/site/chat.js"), "utf8"), context);
const settle = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  await settle();
  const input = element("#message-input"), form = element("#message-form");
  assert.equal(input.disabled, false);
  element("#commands").handlers.click();
  assert.equal(element("#commands-dialog").open, true);
  commands[0].handlers.click();
  assert.equal(element("#commands-dialog").open, false);
  assert.equal(input.value, "/schedule");
  for (const command of commands.slice(1)) {
    element("#commands").handlers.click();
    command.handlers.click();
    assert.equal(input.value, command.dataset.command);
  }
  input.value = "Find a Toyota in Lagos";
  form.handlers.submit({preventDefault() {}});
  await settle();
  assert.match(element("#chat-error").textContent, /connect/i);
  assert.equal(input.value, "Find a Toyota in Lagos");
  form.handlers.submit({preventDefault() {}});
  await settle();
  assert.equal(messageAttempts.length, 2);
  assert.equal(messageAttempts[0].message_id, messageAttempts[1].message_id,
    "a retry after a lost response must not queue a second search");
  assert.equal(input.value, "");
  const listingUrl = "https://example.com/car/123";
  context.render([{role:"assistant", text:"Found a listing", photos:[{
    url:"https://cdn.example/car.jpg", caption:`Toyota Prius\n${listingUrl}`,
  }]}], false);
  const find = (node, predicate) => predicate(node) ? node : (node.children || []).map(child => find(child, predicate)).find(Boolean);
  const message = element("#messages");
  const photo = find(message, node => node.className === "message-photo");
  const caption = find(message, node => node.className === "message-photo-caption");
  assert.equal(photo.src, "https://cdn.example/car.jpg");
  assert.ok(find(caption, node => node.tagName === "a" && node.href === listingUrl),
    "each photo should identify and link to its listing");
  console.log("Website chat UI checks passed.");
})().catch(error => { console.error(error); process.exitCode = 1; });
