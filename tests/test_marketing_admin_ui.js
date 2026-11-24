// Run with: node tests/test_marketing_admin_ui.js
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor() { this.value = ""; this.hidden = false; this.disabled = false; this.open = false; this.textContent = ""; this.innerHTML = ""; this.handlers = {}; this.classList = {toggle(){}}; }
  addEventListener(type, handler) { this.handlers[type] = handler; }
  querySelector() { return button; }
  reset() {}
  close() {}
}
const elements = new Map(), button = new Element();
const element = selector => { if (!elements.has(selector)) elements.set(selector,new Element()); return elements.get(selector); };
const document = {hidden:false, handlers:{}, querySelector:element, querySelectorAll:() => [],
  addEventListener(type,handler) {this.handlers[type] = handler;}};
const requests = [];
const report = {start:"2026-11-01",end:"2026-11-23",timezone:"Africa/Lagos",website_public_url:"https://nextline.chat",
  platform_connections:{meta:false,tiktok:true,snapchat:false}, exports:[], rows:[{source:"<script>",campaign:"launch",content:"a",
    impressions:100,clicks:20,visits:15,registrations:4,first_searches:2,paying_customers:1,
    revenue:{NGN:"25000"},spend:{NGN:"5000"}}]};
const reply = (status,body) => ({ok:status < 400,status,async json(){return body;}});
async function fetch(url,options) {
  requests.push({url,options});
  if (url === "/api/session") return reply(200,{authenticated:true,csrf:"csrf-value"});
  if (url === "/api/data") return reply(500,{error:"Dashboard unavailable"});
  if (url.startsWith("/api/marketing/report?")) return reply(200,report);
  if (url === "/api/marketing/spend") return reply(200,{ok:true});
  throw new Error("Unexpected request " + url);
}
class FormData {
  constructor() {return Object.entries({date:"2026-11-23",source:"meta",campaign:"launch",content:"a",currency:"NGN",amount:"5000",impressions:"100",clicks:"20"})[Symbol.iterator]();}
}
const context = {document,fetch,FormData,URL,URLSearchParams,setInterval(){},setTimeout(){return 0;},clearTimeout(){}};
vm.runInNewContext(fs.readFileSync(path.join(__dirname,"../src/car_finder/web/app.js"),"utf8"),context);
const settle = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  await settle();
  await document.handlers.click({target:{closest:selector => selector === "[data-view]" ? {dataset:{view:"marketing"}} : null}});
  await settle();
  assert.match(element("#marketing-table").innerHTML,/&lt;script&gt;/);
  assert.match(element("#marketing-table").innerHTML,/5\.00x/);
  assert.match(element("#marketing-table").innerHTML,/20\.00%/);
  assert.match(element("#marketing-connections").textContent,/tiktok: configured/);
  element("#marketing-link-source").value = "instagram";
  element("#marketing-link-campaign").value = "NG Launch";
  element("#marketing-link-content").value = "B";
  element("#marketing-link-destination").value = "/chat";
  element("#marketing-link-form").handlers.submit({preventDefault(){}});
  const url = new URL(element("#marketing-link-output").value);
  assert.equal(url.origin,"https://nextline.chat");
  assert.equal(url.searchParams.get("utm_source"),"instagram");
  assert.equal(url.searchParams.get("utm_campaign"),"ng_launch");
  assert.equal(url.searchParams.get("utm_content"),"b");
  element("#marketing-spend-form").handlers.submit({preventDefault(){},currentTarget:element("#marketing-spend-form")});
  await settle();
  const saved = requests.find(request => request.url === "/api/marketing/spend");
  assert.equal(saved.options.headers["X-CSRF-Token"],"csrf-value");
  assert.equal(JSON.parse(saved.options.body).impressions,100);
  console.log("Campaign dashboard UI checks passed.");
})().catch(error => {console.error(error); process.exitCode = 1;});
