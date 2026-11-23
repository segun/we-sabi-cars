"use strict";

const examples = [...document.querySelectorAll("[data-prompt]")];
const exampleText = document.querySelector("#example-text");
const exampleLink = document.querySelector("#example-link");
let selectedPrompt = exampleText.textContent;
examples.forEach(button => button.addEventListener("click", () => {
  selectedPrompt = button.dataset.prompt;
  exampleText.textContent = selectedPrompt;
  examples.forEach(item => item.classList.toggle("active", item === button));
}));
examples[0]?.classList.add("active");
exampleLink.addEventListener("click", () => {
  try { sessionStorage.setItem("wesabicars_prompt", selectedPrompt); } catch (_) {}
});
document.querySelectorAll("[data-chat-prompt]").forEach(link => link.addEventListener("click", () => {
  try { sessionStorage.setItem("wesabicars_prompt", link.dataset.chatPrompt); } catch (_) {}
}));

const formatPrice = amount => "₦" + Number(amount).toLocaleString("en-NG");
const count = value => value === null ? "Unlimited" : String(value);
fetch("/api/plans").then(response => {
  if (!response.ok) throw new Error("Unavailable");
  return response.json();
}).then(({plans}) => {
  const byCode = Object.fromEntries(plans.map(plan => [plan.code, plan]));
  const groups = [
    {name:"Free", plan:byCode.free, price:"Free", period:"A good place to start"},
    {name:"Tier 1", plan:byCode.tier1_monthly, price:formatPrice(byCode.tier1_monthly.price_ngn),
     period:`per month · ${formatPrice(byCode.tier1_weekly.price_ngn)} weekly`},
    {name:"Tier 2", plan:byCode.tier2_monthly, price:formatPrice(byCode.tier2_monthly.price_ngn), period:"per month"},
    {name:"Tier 3", plan:byCode.tier3_monthly, price:formatPrice(byCode.tier3_monthly.price_ngn), period:"per month", featured:true},
  ];
  const grid = document.querySelector("#plans-grid");
  grid.replaceChildren(...groups.map(group => {
    const card = document.createElement("article");
    card.className = "plan-card" + (group.featured ? " featured" : "");
    const name = document.createElement("span"); name.className = "plan-name"; name.textContent = group.name;
    const price = document.createElement("strong"); price.className = "plan-price"; price.textContent = group.price;
    const period = document.createElement("span"); period.className = "plan-period"; period.textContent = group.period;
    const list = document.createElement("ul");
    const vinDetails = group.name === "Tier 1"
      ? `${group.plan.vin_checks_per_payment} VIN checks per monthly payment · ${byCode.tier1_weekly.vin_checks_per_payment} per weekly payment`
      : group.plan.vin_checks_per_payment === null ? "Unlimited VIN checks"
      : group.plan.vin_checks_per_payment === 0 ? "No VIN checks"
      : `${group.plan.vin_checks_per_payment} VIN checks per payment`;
    const details = [`${count(group.plan.daily_results)} search result${group.plan.daily_results === 1 ? "" : "s"} per day`, vinDetails];
    if (group.plan.scheduled_searches) details.push("Daily searches for fresh listings");
    if (group.plan.listing_photos) details.push("Available listing photos");
    for (const detail of details) { const item = document.createElement("li"); item.textContent = detail; list.append(item); }
    const link = document.createElement("a"); link.href = "/chat"; link.textContent = "Start a conversation";
    card.append(name, price, period, list, link); return card;
  }));
}).catch(() => {
  document.querySelector("#plans-grid").textContent = "Plans are available in the chat.";
});
