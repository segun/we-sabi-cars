const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor() { this.value = ""; this.textContent = ""; this.hidden = false; this.disabled = false; this.handlers = {}; }
  addEventListener(type, handler) { this.handlers[type] = handler; }
}
const elements = new Map();
const element = selector => {
  if (!elements.has(selector)) elements.set(selector, new Element());
  return elements.get(selector);
};
const document = {querySelector: element};
const calls = [];
let finishFirst;
const response = (status, body) => ({ok: status < 400, async json() { return body; }});
async function fetch(url, options) {
  if (url === "/api/session") return response(200, {authenticated: true, email: "saved@example.com"});
  calls.push(JSON.parse(options.body));
  if (calls.length === 1) return await new Promise(resolve => { finishFirst = resolve; });
  return response(202, {ok: true});
}
const source = fs.readFileSync(path.join(__dirname, "../src/car_finder/site/contact.js"), "utf8");
vm.runInNewContext(source, {document, fetch, window: {location: {search: "?from=chat"}}, URLSearchParams});
const settle = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  await settle();
  const email = element("#contact-email"), message = element("#contact-message");
  const form = element("#contact-form"), button = element("#contact-submit"), feedback = element("#contact-feedback");
  assert.equal(email.value, "saved@example.com");
  assert.equal(element("#contact-back").href, "/chat");
  message.value = "  My search needs attention.  ";
  const event = {preventDefault() {}};
  form.handlers.submit(event);
  form.handlers.submit(event);
  assert.equal(calls.length, 1, "Double-clicking must not send twice");
  assert.equal(button.disabled, true);
  assert.deepEqual(calls[0], {email: "saved@example.com", message: "My search needs attention.", source: "chat"});
  finishFirst(response(503, {error: "Please try again."}));
  await settle();
  assert.equal(message.value, "  My search needs attention.  ", "A failed send must preserve the message");
  assert.match(feedback.textContent, /try again/i);
  assert.equal(button.disabled, false);
  form.handlers.submit(event);
  await settle();
  assert.equal(message.value, "");
  assert.equal(email.value, "saved@example.com");
  assert.match(feedback.textContent, /message has been sent/i);
  console.log("Website contact form checks passed.");
})().catch(error => { console.error(error); process.exitCode = 1; });
