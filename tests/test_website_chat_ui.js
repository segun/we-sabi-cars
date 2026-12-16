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
    this.attributes = {};
    this.firstChild = {textContent: ""};
    this.scrollHeight = this.scrollTop = this.clientHeight = 0;
  }
  addEventListener(type, handler) { this.handlers[type] = handler; }
  setAttribute(name, value) { this.attributes[name] = value; }
  querySelector() { return sendButton; }
  replaceChildren(...children) { this.children = children; }
  append(...children) { this.children.push(...children); }
  focus() {}
  select() {}
  remove() {}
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
  body: new Element("body"),
  querySelector: element,
  querySelectorAll: selector => selector === "[data-command]" ? commands : [],
  createElement: tagName => new Element(tagName),
  createTextNode: text => ({textContent: text}),
  execCommand: command => {
    if (command !== "copy") return false;
    fallbackCopied = document.body.children.at(-1).value;
    return true;
  },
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
  navigator: {clipboard: {async writeText(value) { copied.push(value); }}},
  sessionStorage: {getItem: () => null, removeItem() {}}, setInterval() {}};
const copied = [];
let fallbackCopied = null;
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
  context.render([{role:"assistant", text:`Found a listing ${listingUrl}`, photos:[{
    url:"https://cdn.example/car.jpg", caption:`Toyota Prius\n${listingUrl}`,
  }]}], false);
  const find = (node, predicate) => predicate(node) ? node : (node.children || []).map(child => find(child, predicate)).find(Boolean);
  const message = element("#messages");
  assert.equal(find(message, node => node.className === "message-photo"), undefined,
    "legacy photos should no longer be displayed");
  assert.ok(find(message, node => node.tagName === "a" && node.href === listingUrl));
  const listingWithParentheses = "https://example.com/car/mercedes_(2022)";
  context.render([{role:"assistant", text:`1. Mercedes\n${listingWithParentheses}.`,
                   listing_urls:[listingWithParentheses]}], false);
  const listingLink = find(message, node => node.tagName === "a");
  assert.equal(listingLink.href, listingWithParentheses);
  assert.equal(listingLink.textContent, "View listing on example.com");
  const copy = find(message, node => node.className === "listing-copy");
  assert.equal(copy.attributes["aria-label"], "Copy listing link");
  await copy.handlers.click();
  assert.equal(copied[0], listingWithParentheses);
  assert.equal(find(message, node => node.className === "listing-copy-status").textContent, "Copied");
  context.navigator.clipboard.writeText = async () => { throw new Error("Clipboard permission denied"); };
  await copy.handlers.click();
  assert.equal(fallbackCopied, listingWithParentheses, "copy should fall back when the clipboard API fails");
  context.render([{role:"user", text:listingUrl, listing_urls:[listingUrl]}], false);
  assert.equal(find(message, node => node.className === "listing-copy"), undefined,
    "user messages should not be mistaken for listing results");
  console.log("Website chat UI checks passed.");
})().catch(error => { console.error(error); process.exitCode = 1; });
