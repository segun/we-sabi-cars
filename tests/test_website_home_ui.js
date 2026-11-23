const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const root = path.join(__dirname, "../src/car_finder/site");
const html = fs.readFileSync(path.join(root, "index.html"), "utf8");
const values = [...html.matchAll(/data-chat-prompt="([^"]+)"/g)].map(match => match[1]);
assert.equal(values.length, 2, "Daily-search and VIN buttons must provide chat prompts");
const link = value => ({dataset: {chatPrompt: value}, handlers: {},
  addEventListener(event, handler) { this.handlers[event] = handler; }});
const prompts = values.map(link);
const text = {textContent: "Example"};
const exampleLink = {addEventListener() {}};
const grid = {textContent: ""};
const document = {
  querySelectorAll(selector) { return selector === "[data-chat-prompt]" ? prompts : []; },
  querySelector(selector) { return selector === "#example-text" ? text : selector === "#example-link" ? exampleLink : grid; },
};
const stored = {};
const sessionStorage = {setItem(key, value) { stored[key] = value; }};
vm.runInNewContext(fs.readFileSync(path.join(root, "home.js"), "utf8"), {
  document, sessionStorage, fetch: () => Promise.reject(new Error("offline")),
});
prompts[0].handlers.click();
assert.match(stored.wesabicars_prompt, /every day at 7am/);
prompts[1].handlers.click();
assert.equal(stored.wesabicars_prompt, "/vin ");
console.log("Website home actions passed.");
