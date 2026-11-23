const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const plans = [
  {code: "free", price_ngn: 0, daily_results: 1, vin_checks_per_payment: 0},
  {code: "tier1_weekly", price_ngn: 25000, daily_results: 5, vin_checks_per_payment: 7},
  {code: "tier1_monthly", price_ngn: 75000, daily_results: 5, vin_checks_per_payment: 30},
  {code: "tier2_monthly", price_ngn: 250000, daily_results: 10, vin_checks_per_payment: 150},
  {code: "tier3_monthly", price_ngn: 750000, daily_results: null, vin_checks_per_payment: null},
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
  assert.deepEqual(details.map(items => items[1]), [
    "No VIN checks",
    "30 VIN checks per monthly payment · 7 per weekly payment",
    "150 VIN checks per payment",
    "Unlimited VIN checks",
  ]);
  assert.equal(details[1][0], "5 search results per day");
  assert.equal(details[2][0], "10 search results per day");
  console.log("Website VIN plan display checks passed.");
}

main().catch(error => { console.error(error); process.exitCode = 1; });
