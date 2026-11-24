// Run with: node tests/test_marketing_ui.js
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const saved = new Map(), calls = [];
const storage = {getItem:key => saved.get(key) || null, setItem:(key,value) => saved.set(key,value), removeItem:key => saved.delete(key)};
const anchor = {href:"https://t.me/WeSabiCarsBot"};
const document = {querySelectorAll:() => [anchor]};
const token = "123456781234123412341234567890ab";
const crypto = {randomUUID:() => "12345678-1234-1234-1234-1234567890ab"};
const window = {location:{href:"https://nextline.chat/?utm_source=instagram&utm_medium=paid_social&utm_campaign=launch&utm_content=b&fbclid=click123",
                          search:"?utm_source=instagram&utm_medium=paid_social&utm_campaign=launch&utm_content=b&fbclid=click123", pathname:"/"}};
const context = {window,document,localStorage:storage,crypto,URL,URLSearchParams,Date,Promise,
  fetch:async (url,options) => {calls.push({url,options}); return {ok:true};}};
const source = fs.readFileSync(path.join(__dirname,"../src/car_finder/site/marketing.js"),"utf8");

(async () => {
  vm.runInNewContext(source,context);
  await window.WeSabiMarketing.ready;
  const body = JSON.parse(calls[0].options.body);
  assert.deepEqual([body.token,body.source,body.medium,body.campaign,body.content,body.fbclid],
                   [token,"instagram","paid_social","launch","b","click123"]);
  assert.equal(new URL(anchor.href).searchParams.get("start"), "ad_" + token);
  assert.equal(window.WeSabiMarketing.token(), token);
  window.location = {href:"https://nextline.chat/chat", search:"", pathname:"/chat"};
  anchor.href = "https://t.me/WeSabiCarsBot";
  vm.runInNewContext(source,context);
  await window.WeSabiMarketing.ready;
  assert.equal(calls.length, 1);
  assert.equal(window.WeSabiMarketing.token(), token);
  assert.equal(new URL(anchor.href).searchParams.get("start"), "ad_" + token);
  console.log("Ad visit and Telegram handoff UI checks passed.");
})().catch(error => { console.error(error); process.exitCode = 1; });
