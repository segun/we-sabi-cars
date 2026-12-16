const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const plans = [
  {code:"free", price_usd:"0.00", daily_results:1},
  {code:"tier1_weekly", price_usd:"5.00", daily_results:5},
  {code:"tier1_monthly", price_usd:"15.00", daily_results:5},
  {code:"tier2_monthly", price_usd:"30.00", daily_results:10},
  {code:"tier3_monthly", price_usd:"100.00", daily_results:null},
];

function element(tag) {
  return {tag, textContent: "", children: [], addEventListener() {},
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; }};
}

async function main() {
  const grid = element("grid");
  const example = element("example");
  const link = element("link");
  const document = {
    querySelectorAll() { return []; },
    querySelector(selector) {
      return selector === "#example-text" ? example : selector === "#example-link" ? link : grid;
    },
    createElement: element,
  };
  const script = fs.readFileSync(path.join(__dirname, "../src/car_finder/site/home.js"), "utf8");
  vm.runInNewContext(script, {document, fetch: async () => ({ok: true, json: async () => ({plans})})});
  await new Promise(resolve => setImmediate(resolve));
  const details = grid.children.map(card => card.children.find(child => child.tag === "ul").children.map(item => item.textContent));
  assert.deepEqual(details.map(items => items[1]), Array(4).fill("Up to 5 cars per search"));
  assert.equal(details[1][0], "5 searches per day");
  assert.equal(details[2][0], "10 searches per day");
  assert.equal(details[3][0], "Unlimited searches · fair use applies");
  assert.equal(grid.children[1].children[1].textContent, "$15");
  assert.match(grid.children[1].children[2].textContent, /\$5 weekly/);
  assert.equal(grid.children[3].children.at(-1).href, "/chat#plans");
  console.log("Website VIN plan display checks passed.");
}

main().catch(error => { console.error(error); process.exitCode = 1; });
