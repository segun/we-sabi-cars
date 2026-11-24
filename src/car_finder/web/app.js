"use strict";

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];
const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (ch) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch]));
const number = (value) => Number(value || 0).toLocaleString("en-NG");
const money = (value) => "$" + Number(value || 0).toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 4});
const preciseMoney = (value) => "$" + Number(value || 0).toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 8});
const date = (value) => value ? new Date(value).toLocaleString("en-NG", {dateStyle:"medium", timeStyle:"short"}) : "—";
const logDate = (value) => value ? new Date(value).toLocaleString("en-NG", {year:"numeric", month:"short", day:"numeric", hour:"2-digit", minute:"2-digit", second:"2-digit", fractionalSecondDigits:3}) : "—";
const channelName = (user) => user?.channel === "website" ? "Website" : "Telegram";
const displayName = (user) => user.full_name || channelName(user) + " user " + user.user_id;
let csrf = "", data = null, currentUser = null, customerUsage = null, activeView = "overview", toastTimer, settingsLoadId = 0;
let logLoadId = 0, logCursors = [], logNext = null;
let modelSettingsLoadId = 0, modelSettings = null;
let marketingLoadId = 0, marketingWebsite = "";

async function api(path, body) {
  const options = {credentials:"same-origin", headers:{}};
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    if (csrf) options.headers["X-CSRF-Token"] = csrf;
    options.body = JSON.stringify(body);
  }
  let response;
  try { response = await fetch(path, options); }
  catch (_) { throw new Error("Could not reach the admin service. Check that it is running and retry."); }
  let result;
  try { result = await response.json(); }
  catch (_) { throw new Error("The admin service returned an invalid response. Please retry."); }
  if (!response.ok) {
    if (response.status === 401 && path !== "/api/login") showLogin();
    const error = new Error(result.error || "The request failed.");
    error.status = response.status;
    throw error;
  }
  return result;
}

function toast(message, error = false) {
  const el = $("#toast");
  el.textContent = message;
  el.classList.toggle("error-toast", error);
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.hidden = true, 4500);
}

function showLogin() {
  csrf = ""; data = null; currentUser = null; customerUsage = null; settingsLoadId++; logLoadId++; modelSettingsLoadId++; marketingLoadId++; modelSettings = null;
  $("#app-view").hidden = true;
  $("#login-view").hidden = false;
  $("#settings-form").hidden = true;
  $("#settings-form").reset();
  if ($("#user-dialog").open) $("#user-dialog").close();
  view("overview");
}

function showApp() {
  $("#login-view").hidden = true;
  $("#app-view").hidden = false;
}

function view(name) {
  activeView = name;
  $$(".view").forEach(el => el.hidden = el.id !== "view-" + name);
  $$(".nav-item").forEach(el => el.classList.toggle("active", el.dataset.view === name));
  $("#breadcrumb").textContent = ({overview:"OVERVIEW", users:"CUSTOMERS", usage:"SEARCH USAGE", marketing:"AD TRACKING", payments:"PAYMENTS", inbox:"INBOX", settings:"PAYMENT SETTINGS", logs:"APPLICATION LOGS", models:"AGENT MODELS"})[name];
  if (name === "settings") loadPaymentSettings().catch(() => {});
  if (name === "models") loadAgentModels().catch(() => {});
  if (name === "logs") { logCursors = []; loadLogs(true).catch(() => {}); }
  if (name === "marketing") loadMarketing().catch(() => {});
}

const campaignLabel = value => String(value || "").trim().toLowerCase().replace(/[^a-z0-9._-]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 100);
const currencyTotals = totals => Object.entries(totals || {}).map(([currency, value]) => `${currency} ${Number(value).toLocaleString("en-NG", {maximumFractionDigits:2})}`).join(" · ") || "—";
function costPer(row, count) {
  const entries = Object.entries(row.spend || {});
  return entries.length === 1 && count ? `${entries[0][0]} ${(Number(entries[0][1]) / count).toLocaleString("en-NG", {maximumFractionDigits:2})}` : "—";
}
function campaignRoas(row) {
  const entries = Object.entries(row.spend || {});
  if (entries.length !== 1 || !Number(entries[0][1])) return "—";
  const [currency, spend] = entries[0], revenue = row.revenue || {};
  if (Object.keys(revenue).some(key => key !== currency)) return "—";
  return (Number(revenue[currency] || 0) / Number(spend)).toFixed(2) + "x";
}
function campaignCtr(row) {
  return row.impressions ? (100 * Number(row.clicks || 0) / Number(row.impressions)).toFixed(2) + "%" : "—";
}
async function loadMarketing() {
  const loadId = ++marketingLoadId;
  $("#marketing-status").textContent = "Loading campaign results…";
  try {
    const params = new URLSearchParams();
    if ($("#marketing-start").value) params.set("start", $("#marketing-start").value);
    if ($("#marketing-end").value) params.set("end", $("#marketing-end").value);
    const report = await api("/api/marketing/report?" + params);
    if (loadId !== marketingLoadId || !csrf) return;
    marketingWebsite = report.website_public_url;
    $("#marketing-start").value = report.start; $("#marketing-end").value = report.end;
    $("#marketing-table").innerHTML = report.rows.length ? report.rows.map(row => `<tr><td><strong>${esc(row.source)}</strong><small>${esc(row.campaign || "—")}</small></td><td>${esc(row.content || "—")}</td><td>${Object.keys(row.spend || {}).length ? number(row.impressions) : "—"}</td><td>${Object.keys(row.spend || {}).length ? number(row.clicks) : "—"}</td><td>${esc(campaignCtr(row))}</td><td>${number(row.visits)}</td><td>${number(row.registrations)}</td><td>${number(row.first_searches)}</td><td>${number(row.paying_customers)}</td><td>${esc(currencyTotals(row.revenue))}</td><td>${esc(currencyTotals(row.spend))}</td><td>${esc(costPer(row,row.visits))}</td><td>${esc(costPer(row,row.registrations))}</td><td>${esc(costPer(row,row.first_searches))}</td><td>${esc(costPer(row,row.paying_customers))}</td><td>${esc(campaignRoas(row))}</td></tr>`).join("") : '<tr><td colspan="16"><p class="empty">No campaign activity for these dates.</p></td></tr>';
    $("#marketing-status").textContent = `Reporting in ${report.timezone}. Clicks and impressions are manually entered; visits and conversions are recorded by WeSabiCars.`;
    const connections = Object.entries(report.platform_connections || {}).map(([name, enabled]) => `${name}: ${enabled ? "configured" : "not configured"}`).join(" · ");
    const exports = (report.exports || []).map(item => `${item.platform} ${item.status}: ${item.total}`).join(" · ");
    $("#marketing-connections").textContent = `Conversion APIs — ${connections}. ${exports ? "Events: " + exports + ". " : ""}Telegram conversions are included in this dashboard; platform APIs receive website conversions.`;
  } catch (error) {
    if (loadId === marketingLoadId) $("#marketing-status").textContent = error.message;
    throw error;
  }
}

async function loadLogs(includeSettings = false) {
  const loadId = ++logLoadId;
  $("#log-status").textContent = "Loading logs…";
  try {
    const params = new URLSearchParams();
    for (const [key, selector] of [["service", "#log-service"], ["level", "#log-filter-level"],
        ["text", "#log-text"], ["request_id", "#log-request-id"], ["user_id", "#log-user-id"]]) {
      const value = $(selector).value.trim();
      if (value) params.set(key, value);
    }
    for (const [key, selector] of [["start", "#log-start"], ["end", "#log-end"]]) {
      const value = $(selector).value;
      if (value) {
        const parsed = new Date(value);
        if (Number.isNaN(parsed.getTime())) throw new Error("Enter valid dates and times.");
        params.set(key, parsed.toISOString());
      }
    }
    if (logCursors.length) params.set("before", logCursors[logCursors.length - 1]);
    const [result, settings] = await Promise.all([api("/api/logs?" + params),
      includeSettings ? api("/api/log-settings") : Promise.resolve(null)]);
    if (loadId !== logLoadId || !csrf) return;
    if (settings) $("#log-level").value = settings.level;
    logNext = result.next_before;
    $("#log-newer").disabled = !logCursors.length;
    $("#log-older").disabled = !logNext;
    $("#logs-table").innerHTML = result.logs.length ? result.logs.map(entry => {
      const level = String(entry.level || "").toLowerCase();
      const details = JSON.stringify(entry.details || {}, null, 2);
      return `<tr><td>${esc(logDate(entry.created_at))}</td><td>${esc(entry.service)}</td><td><span class="badge ${esc(level)}">${esc(entry.level)}</span></td><td><details><summary>${esc(entry.message)}</summary><small>${esc(entry.logger)}</small><pre>${esc(details)}</pre></details></td><td>${esc(entry.request_id || "—")}<small>${entry.user_id == null ? "" : "Customer " + esc(entry.user_id)}</small></td></tr>`;
    }).join("") : '<tr><td colspan="5"><p class="empty">No logs match these filters.</p></td></tr>';
    $("#log-status").textContent = `${result.logs.length} entries shown${logCursors.length ? " · older page" : " · newest first"}.`;
  } catch (error) {
    if (loadId === logLoadId) $("#log-status").textContent = error.message;
    throw error;
  }
}

function metric(label, value, note, icon) {
  return `<div class="metric"><div class="metric-head"><span>${esc(label)}</span><span class="metric-icon">${icon}</span></div><div><div class="metric-value">${esc(value)}</div><div class="metric-note">${esc(note)}</div></div></div>`;
}
function bar(label, value, total, type) {
  const percent = total ? Math.min(100, Math.round(value * 100 / total)) : 0;
  return `<div class="usage-line"><span>${esc(label)}</span><div class="bar ${type}"><progress value="${percent}" max="100"></progress></div><strong>${number(value)}</strong></div>`;
}
function queue(icon, label, hint, count) {
  return `<div class="queue-row"><span class="queue-icon">${icon}</span><div><strong>${esc(label)}</strong><small>${esc(hint)}</small></div><b>${number(count)}</b></div>`;
}
function userAvatar(user) {
  return esc(displayName(user).split(/\s+/).filter(Boolean).slice(0,2).map(part => part[0]).join("").toUpperCase());
}

function renderPaymentMethod(settings) {
  const starsActive = settings?.payment_method === "stars";
  $("#sidebar-payment-method").textContent = starsActive ? "Telegram Stars" : "Bank transfer";
  $("#sidebar-payment-detail").textContent = starsActive ? "Plans activate after payment" : "Payments require verification";
}

function render() {
  if (!data) return;
  const t = data.totals, users = data.users;
  const totalTokens = t.input_tokens + t.output_tokens;
  const customerId = u => u.channel === "website" && u.linked_user_id ? u.linked_user_id : u.user_id;
  const customers = new Set(users.map(customerId));
  $("#nav-users").textContent = customers.size || "";
  $("#nav-payments").textContent = data.reported_payments || "";
  $("#nav-inbox").textContent = data.unread_messages || "";
  renderPaymentMethod(data.payment_settings);
  $("#overview-alerts").hidden = !(data.reported_payments || data.unread_messages);
  $("#overview-alerts").innerHTML = `<strong>${number(data.reported_payments)} payment${data.reported_payments === 1 ? "" : "s"} to review · ${number(data.unread_messages)} unread message${data.unread_messages === 1 ? "" : "s"}</strong><button data-view="${data.reported_payments ? "payments" : "inbox"}">Review activity →</button>`;
  $("#metrics").innerHTML = metric("Total tokens", number(totalTokens), "Input + output tokens", "↗") +
    metric("Customers", number(customers.size), "Registered and in progress", "◉") +
    metric("Estimated AI cost", money(t.estimated_usd), t.unpriced_runs ? `${number(t.unpriced_runs)} unpriced runs excluded` : "Based on recorded usage", "◇") +
    metric("Agent runs", number(t.runs), `${number(t.web_search_calls)} web searches`, "✳");
  $("#usage-detail").innerHTML = bar("Input tokens", t.input_tokens, totalTokens, "input") +
    bar("Output tokens", t.output_tokens, totalTokens, "output") +
    bar("Cached input", t.cached_tokens, t.input_tokens, "cached") +
    bar("Cache writes", t.cache_write_tokens, t.input_tokens, "cached");
  $("#queue-detail").innerHTML = queue("↗", "Payments to review", "Bank reports and Stars exceptions", data.reported_payments) +
    queue("▤", "Unread messages", "Customer conversations", data.unread_messages) +
    queue("◉", "Blocked customers", "Access currently restricted", new Set(users.filter(u => u.blocked).map(customerId)).size);
  const top = [...users].sort((a,b) => (b.input_tokens+b.output_tokens) - (a.input_tokens+a.output_tokens)).slice(0,5);
  $("#top-users").innerHTML = top.length ? top.map(u => `<div class="top-user"><span class="avatar">${userAvatar(u)}</span><div>${esc(displayName(u))}<small>${esc(u.active_plan)} · ${channelName(u)}</small></div><strong>${number(u.input_tokens+u.output_tokens)} tokens</strong></div>`).join("") : `<p class="empty">Customers will appear here after they register.</p>`;
  renderUsers(); renderUsage(); renderPayments(); renderMessages();
}

function renderUsers() {
  const term = $("#user-search").value.trim().toLowerCase();
  const users = data.users.filter(u => [u.full_name,u.email,u.user_id,channelName(u)].some(x => String(x || "").toLowerCase().includes(term)));
  $("#customer-count").textContent = `${number(users.length)} channel account${users.length === 1 ? "" : "s"}`;
  $("#users-table").innerHTML = users.length ? users.map(u => `<tr><td><strong>${esc(displayName(u))}</strong><small>${esc(u.email || "No email")} · ID ${esc(u.user_id)}${u.linked_user_id ? ` · Linked to ${esc(u.linked_user_id)}` : ""}</small></td><td><span class="badge">${channelName(u)}</span></td><td>${esc(u.active_plan)}<small>${u.plan_expires_at && u.active_plan !== "Free" ? "Until " + esc(date(u.plan_expires_at)) : esc(u.registration_state === "complete" ? "" : "Registration in progress")}</small></td><td><strong>${number(u.input_tokens + u.output_tokens)}</strong><small>${number(u.input_tokens)} in / ${number(u.output_tokens)} out</small></td><td>${money(u.estimated_usd)}<small>${u.unpriced_runs ? number(u.unpriced_runs) + " unpriced runs" : "Estimated"}</small></td><td><span class="badge ${u.blocked ? "blocked" : ""}">${u.blocked ? "Blocked" : "Active"}</span></td><td><button class="action-link" data-user="${esc(u.user_id)}">Manage →</button></td></tr>`).join("") : `<tr><td colspan="7"><p class="empty">No customers found.</p></td></tr>`;
}

function usageCategory(kind) {
  if (kind === "manual") return "manual";
  if (kind === "scheduled" || kind === "legacy_scheduled") return "scheduled";
  if (kind === "schedule_setup" || kind === "legacy_schedule_setup") return "setup";
  return "earlier";
}
function usageLabel(kind) {
  return ({manual:"Manual search", scheduled:"Scheduled run", schedule_setup:"Schedule setup",
           legacy_scheduled:"Earlier scheduled run", legacy_schedule_setup:"Earlier schedule setup",
           legacy_unknown:"Earlier usage"})[kind] || "Earlier usage";
}
function usageRows(rows, includeCustomer) {
  if (!rows.length) return `<tr><td colspan="${includeCustomer ? 6 : 5}"><p class="empty">No matching usage yet.</p></td></tr>`;
  return rows.map(item => {
    const user = data.users.find(u => u.user_id === item.user_id);
    const customer = user ? displayName(user) : "Customer " + item.user_id;
    const title = item.summary || (item.kind === "legacy_unknown" ? "Search details not recorded" : "Earlier usage");
    const schedule = item.schedule_id ? ` · Schedule ${esc(item.schedule_id)}` : "";
    const day = item.scheduled_day ? ` · ${esc(item.scheduled_day)}` : "";
    const costNote = item.unpriced_runs ? `${number(item.unpriced_runs)} unpriced runs` : "Estimated";
    return `<tr>${includeCustomer ? `<td><button class="action-link" data-user="${esc(item.user_id)}">${esc(customer)}</button><small>${esc(channelName(user))} · ID ${esc(item.user_id)}</small></td>` : ""}<td><strong>${esc(title)}</strong><small>${number(item.runs)} agent run${item.runs === 1 ? "" : "s"}${schedule}${day}</small></td><td><span class="badge">${esc(usageLabel(item.kind))}</span></td><td><strong>${number(item.input_tokens + item.output_tokens)}</strong><small>${number(item.input_tokens)} in / ${number(item.output_tokens)} out</small></td><td>${money(item.estimated_usd)}<small>${esc(costNote)}</small></td><td>${esc(date(item.last_used_at))}</td></tr>`;
  }).join("");
}
function renderUsage() {
  const agents = data.agent_usage || [];
  $("#agent-usage-table").innerHTML = agents.length ? agents.map(item => {
    const note = item.unpriced_components ? `${number(item.unpriced_components)} unpriced` : "Estimated";
    return `<tr><td>${esc(item.agent)}</td><td>${esc(item.model)}</td><td>${number(item.calls)}</td><td><strong>${number(item.input_tokens + item.output_tokens)}</strong><small>${number(item.input_tokens)} in / ${number(item.output_tokens)} out</small><small>${number(item.cached_input_tokens)} cached / ${number(item.cache_write_tokens)} cache writes</small></td><td>${number(item.web_search_calls)}</td><td>${preciseMoney(item.estimated_usd)}<small>${esc(note)}</small></td></tr>`;
  }).join("") : '<tr><td colspan="6"><p class="empty">No agent-level usage recorded yet.</p></td></tr>';
  const filter = $("#usage-filter").value;
  const rows = (data.search_usage || []).filter(item => filter === "all" || usageCategory(item.kind) === filter);
  $("#usage-table").innerHTML = usageRows(rows, true);
}

function renderPayments() {
  $("#payments-table").innerHTML = data.payments.length ? data.payments.map(p => `<tr><td><strong>${esc(p.reference)}</strong><small>${esc(p.full_name || "Customer " + p.user_id)} · ${esc(channelName(data.users.find(u => u.user_id === p.user_id)))} · ${esc(p.user_id)}</small></td><td>${esc(planName(p.plan_code))}</td><td>${esc(p.currency)} ${esc(p.expected_amount)}</td><td>${p.claimed_amount ? esc(p.currency) + " " + esc(p.claimed_amount) + (Number(p.claimed_amount) < Number(p.expected_amount) ? '<small class="error">Below expected</small>' : "") : "—"}</td><td><span class="badge ${esc(p.status)}">${esc(p.status)}</span><small>${esc(date(p.reported_at || p.created_at))}</small>${p.issue ? `<small class="error">${esc(p.issue)}</small>` : ""}</td><td>${p.status === "reported" ? `<button class="action-link" data-review="${esc(p.reference)}" data-approve="true">Verify &amp; activate</button><button class="action-link danger" data-review="${esc(p.reference)}" data-approve="false">Reject</button>` : p.currency === "XTR" && ["review", "refunded"].includes(p.status) ? `<button class="action-link" data-user="${esc(p.user_id)}">View user →</button><button class="action-link" data-stars-reviewed="${esc(p.reference)}">Mark reviewed</button>` : `<button class="action-link" data-user="${esc(p.user_id)}">View user →</button>`}</td></tr>`).join("") : `<tr><td colspan="6"><p class="empty">Payments will appear here.</p></td></tr>`;
}
function planName(code) { return ({tier1_weekly:"Tier 1 weekly",tier1_monthly:"Tier 1 monthly",tier2_monthly:"Tier 2 monthly",tier3_monthly:"Tier 3 monthly",free:"Free"})[code] || code; }

function renderMessages() {
  const messages = data.messages.filter(m => m.direction === "in");
  $("#inbox-list").innerHTML = messages.length ? messages.map(m => { const user = data.users.find(u => u.user_id === m.user_id); return `<button class="inbox-item" data-user="${esc(m.user_id)}"><span class="avatar">${esc((m.full_name || "U").slice(0,1).toUpperCase())}</span><span><strong>${esc(m.full_name || "Customer " + m.user_id)}${!m.read_at ? '<i class="unread-dot"></i>' : ""}</strong><p>${esc(m.body)}</p><small>${esc(date(m.created_at))} · ${esc(channelName(user))} · ID ${esc(m.user_id)}</small></span><span class="inbox-chevron">↗</span></button>`; }).join("") : `<p class="empty">Messages sent with /admin will appear here.</p>`;
}

function modelSettingsStatus(message, retry = false) {
  $("#model-settings-form").hidden = true;
  $("#model-settings-status").textContent = message;
  $("#model-settings-retry").hidden = !retry;
}

function fillAgentModels(settings) {
  if (!settings.models || !Array.isArray(settings.roles) || !Array.isArray(settings.options) ||
      !settings.roles.length || !settings.options.length ||
      settings.roles.some(role => !/^[a-z_]+$/.test(role.id) || typeof settings.models[role.id] !== "string")) {
    throw new Error("The model settings response was incomplete.");
  }
  modelSettings = settings;
  $("#model-settings-list").innerHTML = settings.roles.map(role => {
    const selected = settings.models[role.id];
    const options = settings.options.map(option =>
      `<option value="${esc(option.id)}"${option.id === selected ? " selected" : ""}>${esc(option.label)} · $${esc(option.input)} / $${esc(option.output)}</option>`).join("");
    const custom = settings.options.some(option => option.id === selected) ? "" :
      `<option value="${esc(selected)}" selected>${esc(selected)} · configured in environment</option>`;
    return `<label for="agent-model-${esc(role.id)}">${esc(role.label)}<select id="agent-model-${esc(role.id)}">${custom}${options}</select></label>`;
  }).join("");
  $("#model-settings-form").hidden = false;
  $("#model-settings-status").textContent = "";
  $("#model-settings-retry").hidden = true;
}

async function loadAgentModels() {
  const requestId = ++modelSettingsLoadId;
  modelSettingsStatus("Loading model settings…");
  try {
    const settings = await api("/api/model-settings");
    if (requestId !== modelSettingsLoadId) return;
    fillAgentModels(settings);
  } catch (error) {
    if (requestId === modelSettingsLoadId) modelSettingsStatus(error.message, true);
    throw error;
  }
}

function fillSettings(settings) {
  const form = $("#settings-form");
  for (const [key, value] of Object.entries(settings.payment_settings || {})) {
    if (form.elements[key]) form.elements[key].value = value;
  }
  $("#ngn-prices").innerHTML = Object.entries(settings.ngn_prices || {}).map(([code, price]) =>
    `<p><strong>${esc(planName(code))}</strong> · ₦${number(price)}</p>`).join("");
  $("#star-prices").innerHTML = Object.entries(settings.star_prices || {}).map(([code, price]) =>
    `<p><strong>${esc(planName(code))}</strong> · ${number(price)} Stars</p>`).join("");
}

function settingsStatus(message, retry = false) {
  $("#settings-form").hidden = true;
  $("#settings-loading").hidden = false;
  $("#settings-status").textContent = message;
  $("#settings-retry").hidden = !retry;
}

async function loadPaymentSettings() {
  const requestId = ++settingsLoadId;
  settingsStatus("Loading payment settings…");
  try {
    const settings = await api("/api/payment-settings");
    if (requestId !== settingsLoadId) return;
    if (!settings.payment_settings || !settings.ngn_prices || !settings.star_prices) {
      throw new Error("The payment settings response was incomplete.");
    }
    fillSettings(settings);
    if (data) data.payment_settings = settings.payment_settings;
    renderPaymentMethod(settings.payment_settings);
    $("#settings-loading").hidden = true;
    $("#settings-form").hidden = false;
  } catch (error) {
    if (requestId === settingsLoadId) settingsStatus("Could not load payment settings. " + error.message, true);
    throw error;
  }
}

function renderDialog() {
  const user = data.users.find(u => u.user_id === currentUser);
  if (!user) return;
  $("#dialog-name").textContent = displayName(user);
  $("#dialog-meta").textContent = `${user.email || "No email"} · ${channelName(user)} · ID ${user.user_id}${user.linked_user_id ? ` · Linked account ${user.linked_user_id}` : ""}`;
  $("#dialog-status").innerHTML = `<span class="badge ${user.blocked ? "blocked" : ""}">${user.blocked ? "Blocked" : "Active"}</span> <span class="badge">${esc(user.active_plan)}</span> <span class="muted">${number(user.input_tokens + user.output_tokens)} total tokens · ${money(user.estimated_usd)} estimated${user.unpriced_runs ? " · " + number(user.unpriced_runs) + " unpriced runs" : ""}</span>`;
  $("#grant-plan").value = user.active_plan === "Free" ? "free" : user.plan_code;
  $("#block-button").textContent = user.blocked ? "Unblock account" : "Block account";
  $("#customer-usage-table").innerHTML = customerUsage === null ? '<tr><td colspan="5"><p class="empty">Loading usage…</p></td></tr>' : usageRows(customerUsage, false);
  const messages = data.messages.filter(m => m.user_id === currentUser);
  $("#dialog-messages").innerHTML = messages.length ? messages.map(m => `<div class="thread-message"><small>${m.direction === "in" ? "CUSTOMER" : "ADMIN"} · ${esc(date(m.created_at))}${m.direction === "out" ? " · " + esc(m.status) : ""}</small>${esc(m.body)}${m.error_code ? `<small>Delivery: ${esc(m.error_code)}</small>` : ""}</div>`).join("") : `<p class="empty">No messages yet.</p>`;
}

async function refresh() {
  data = await api("/api/data"); render();
  if (currentUser && $("#user-dialog").open) {
    const userId = currentUser;
    const usage = await api(`/api/usage?user_id=${encodeURIComponent(userId)}`);
    if (userId === currentUser && $("#user-dialog").open) { customerUsage = usage.search_usage; renderDialog(); }
  }
}
async function openUser(id) {
  currentUser = Number(id); customerUsage = null; $("#message-text").value = "";
  const user = data.users.find(item => item.user_id === currentUser);
  $("#customer-name").value = user?.full_name || "";
  renderDialog();
  if (!$("#user-dialog").open) $("#user-dialog").showModal();
  await api("/api/messages/read", {user_id:currentUser});
  await refresh();
}
async function perform(button, operation) {
  button.disabled = true;
  try { await operation(); } catch (error) { toast(error.message, true); }
  finally { button.disabled = false; }
}

$("#login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget, button = form.querySelector("button"), fields = new FormData(form);
  button.disabled = true; $("#login-error").textContent = "";
  try { const result = await api("/api/login", {username:fields.get("username"), password:fields.get("password")}); csrf = result.csrf; form.reset(); showApp(); }
  catch (error) { $("#login-error").textContent = error.message; return; }
  finally { button.disabled = false; }
  try { await refresh(); } catch (error) { toast(error.message, true); }
});
document.addEventListener("click", async (event) => {
  const nav = event.target.closest("[data-view]");
  if (nav) { view(nav.dataset.view); return; }
  const user = event.target.closest("[data-user]");
  if (user) { await perform(user, () => openUser(user.dataset.user)); return; }
  const starsReview = event.target.closest("[data-stars-reviewed]");
  if (starsReview) {
    if (!window.confirm("Mark this payment issue reviewed? This does not change the customer's plan or refund a payment.")) return;
    await perform(starsReview, async () => { await api("/api/payments/stars-reviewed", {reference:starsReview.dataset.starsReviewed}); await refresh(); toast("Payment issue marked reviewed."); });
    return;
  }
  const review = event.target.closest("[data-review]");
  if (review) {
    const payment = data.payments.find(p => p.reference === review.dataset.review), approve = review.dataset.approve === "true";
    const prompt = approve ? `Have you checked your bank statement for ${payment.reference} and confirmed ${payment.currency} ${payment.claimed_amount} was received? This will activate ${planName(payment.plan_code)}.` : `Reject the reported payment ${payment.reference}? No plan will be activated.`;
    if (!window.confirm(prompt)) return;
    await perform(review, async () => {
      const result = await api("/api/payments/review", {reference:payment.reference,approve});
      const decision = approve ? "Payment verified and plan activated." : "Payment report rejected.";
      const notification = result.notification_sent ? "Customer notified." : "Customer notification could not be confirmed. Contact them from their profile.";
      try { await refresh(); }
      catch (_) { toast(`${decision} ${notification} Refresh the page to update the dashboard.`, true); return; }
      toast(`${decision} ${notification}`, !result.notification_sent);
    });
  }
});
$("#user-search").addEventListener("input", renderUsers);
$("#usage-filter").addEventListener("change", renderUsage);
$("#close-dialog").addEventListener("click", () => $("#user-dialog").close());
$("#save-customer-name").addEventListener("click", (event) => perform(event.currentTarget, async () => {
  await api("/api/customer/name", {user_id:currentUser,name:$("#customer-name").value});
  await refresh(); toast("Customer name updated.");
}));
$("#grant-button").addEventListener("click", (event) => perform(event.currentTarget, async () => {
  await api("/api/grant", {user_id:currentUser,plan:$("#grant-plan").value}); await refresh(); toast("Plan access updated. No payment was recorded.");
}));
$("#block-button").addEventListener("click", (event) => perform(event.currentTarget, async () => {
  const user = data.users.find(u => u.user_id === currentUser), blocked = !user.blocked;
  if (!window.confirm(`${blocked ? "Block" : "Unblock"} ${displayName(user)}?`)) return;
  await api("/api/block", {user_id:currentUser,blocked}); await refresh(); toast(blocked ? "Account blocked." : "Account unblocked.");
}));
$("#send-message").addEventListener("click", (event) => perform(event.currentTarget, async () => {
  try { await api("/api/messages/send", {user_id:currentUser,message:$("#message-text").value}); }
  catch (error) { await refresh(); throw error; }
  $("#message-text").value = ""; await refresh(); toast("Message sent to the customer’s chat.");
}));
$("#settings-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.currentTarget, button = form.querySelector("button[type=submit]");
  const values = Object.fromEntries(new FormData(form));
  perform(button, async () => {
    try { await api("/api/payment-settings", values); }
    catch (error) {
      if (!error.status || error.status >= 500) {
        settingsStatus("Could not confirm whether the settings were saved. Retry to load the latest values before saving again.", true);
      }
      throw error;
    }
    try { await loadPaymentSettings(); toast("Payment settings saved."); }
    catch (_) { settingsStatus("Settings were saved, but the page could not refresh. Retry to load the latest values.", true); }
  });
});
$("#settings-retry").addEventListener("click", (event) => perform(event.currentTarget, loadPaymentSettings));
$("#model-settings-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const button = event.currentTarget.querySelector("button[type=submit]");
  perform(button, async () => {
    if (!modelSettings) throw new Error("Load model settings before saving.");
    const changes = {};
    for (const role of modelSettings.roles) {
      const value = $(`#agent-model-${role.id}`).value;
      if (value !== modelSettings.models[role.id]) changes[role.id] = value;
    }
    if (!Object.keys(changes).length) { toast("No model choices changed."); return; }
    let result;
    try { result = await api("/api/model-settings", {models: changes}); }
    catch (error) {
      if (!error.status || error.status >= 500) {
        modelSettingsStatus("Could not confirm whether model choices were saved. Retry to load the latest values.", true);
      }
      throw error;
    }
    try { fillAgentModels(result); toast("Model choices saved for new requests."); }
    catch (_) { modelSettingsStatus("Choices were saved, but the page could not refresh. Retry to load them.", true); }
  });
});
$("#model-settings-retry").addEventListener("click", (event) => perform(event.currentTarget, loadAgentModels));
$("#log-level-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const button = event.currentTarget.querySelector("button[type=submit]");
  perform(button, async () => {
    const result = await api("/api/log-settings", {level:$("#log-level").value});
    $("#log-level").value = result.level;
    toast(`System log level set to ${result.level}.`);
  });
});
$("#marketing-filter").addEventListener("submit", event => {
  event.preventDefault(); loadMarketing().catch(() => {});
});
$("#marketing-link-form").addEventListener("submit", event => {
  event.preventDefault();
  const source = campaignLabel($("#marketing-link-source").value);
  const campaign = campaignLabel($("#marketing-link-campaign").value);
  const content = campaignLabel($("#marketing-link-content").value);
  if (!marketingWebsite || !source || !campaign || !content) { toast("Enter a source, campaign and version.", true); return; }
  const destination = $("#marketing-link-destination").value === "/" ? "/" : "/chat";
  const url = new URL(destination, marketingWebsite);
  url.search = new URLSearchParams({utm_source:source, utm_medium:"paid_social", utm_campaign:campaign, utm_content:content});
  $("#marketing-link-output").value = url.toString();
});
$("#marketing-spend-form").addEventListener("submit", event => {
  event.preventDefault();
  const form = event.currentTarget, button = form.querySelector("button[type=submit]"), fields = new FormData(form);
  perform(button, async () => {
    const payload = Object.fromEntries(fields);
    payload.medium = "paid_social";
    payload.impressions = Number(payload.impressions); payload.clicks = Number(payload.clicks);
    await api("/api/marketing/spend", payload); await loadMarketing(); toast("Daily ad spend saved.");
  });
});
$("#log-filter-form").addEventListener("submit", (event) => {
  event.preventDefault();
  logCursors = [];
  loadLogs().catch(() => {});
});
$("#log-service").addEventListener("change", () => { logCursors = []; loadLogs().catch(() => {}); });
$("#log-clear").addEventListener("click", () => {
  $("#log-filter-form").reset(); logCursors = []; loadLogs().catch(() => {});
});
$("#log-older").addEventListener("click", async (event) => {
  if (!logNext) return;
  const button = event.currentTarget;
  button.disabled = true;
  logCursors.push(logNext);
  try { await loadLogs(); } catch (error) { logCursors.pop(); toast(error.message, true); }
  finally { button.disabled = !logNext; }
});
$("#log-newer").addEventListener("click", async (event) => {
  if (!logCursors.length) return;
  const button = event.currentTarget;
  button.disabled = true;
  const cursor = logCursors.pop();
  try { await loadLogs(); } catch (error) { logCursors.push(cursor); toast(error.message, true); }
  finally { button.disabled = !logCursors.length; }
});
$("#refresh").addEventListener("click", (event) => perform(event.currentTarget, async () => {
  if (activeView === "settings") { await loadPaymentSettings(); toast("Payment settings refreshed."); }
  else if (activeView === "models") { await loadAgentModels(); toast("Model settings refreshed."); }
  else if (activeView === "logs") { logCursors = []; await loadLogs(true); toast("Logs refreshed."); }
  else if (activeView === "marketing") { await loadMarketing(); toast("Campaign results refreshed."); }
  else { await refresh(); toast("Dashboard refreshed."); }
}));
async function logout(event) { await perform(event.currentTarget, async () => { await api("/api/logout", {}); showLogin(); }); }
$("#logout").addEventListener("click", logout);
$("#logout-top").addEventListener("click", logout);
$("#date-label").textContent = new Intl.DateTimeFormat("en-NG", {dateStyle:"medium"}).format(new Date());
(async () => {
  let session;
  try { session = await api("/api/session"); }
  catch (error) { showLogin(); toast(error.message, true); return; }
  if (!session.authenticated) { showLogin(); return; }
  csrf = session.csrf; showApp();
  try { await refresh(); } catch (error) { toast(error.message, true); }
})();
setInterval(() => { if (csrf && !document.hidden) refresh().catch(() => {}); }, 30000);
