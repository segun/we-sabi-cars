"use strict";

const $ = selector => document.querySelector(selector);
const messages = $("#messages"), conversation = $("#conversation"), input = $("#message-input");
const form = $("#message-form"), sendButton = form.querySelector("button"), registration = $("#registration");
let csrf = "", loading = false, pending = false, sending = false, retryMessage = null;
let lastSignature = "", authChallenge = "", authStage = "email", authStatus = null;

async function campaignVisit() {
  try {
    if (typeof window === "undefined" || !window.WeSabiMarketing) return null;
    await Promise.race([window.WeSabiMarketing.ready, new Promise(resolve => setTimeout(resolve, 1500))]);
    return window.WeSabiMarketing.token();
  } catch (_) { return null; }
}

async function linkCampaignVisit() {
  const visit = await campaignVisit();
  if (visit && csrf) {
    try { await api("/api/marketing/link", {visit}); } catch (_) {}
  }
}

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
  catch (_) { throw new Error("Couldn't connect. Check your connection and try again."); }
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(result.error || "Something went wrong. Please try again.");
    error.status = response.status;
    throw error;
  }
  return result;
}

function chatError(message) {
  const target = $("#chat-error"); target.textContent = message || ""; target.hidden = !message;
}
function showLinkedStatus(session) {
  const target = $("#chat-status");
  target.hidden = !session.linked;
  target.textContent = session.linked ? `Telegram connected · ${session.plan || "Your plan"} is shared across both chats.` : "";
}
function setEnabled(enabled) {
  input.disabled = !enabled; sendButton.disabled = !enabled; $("#new-search").hidden = !enabled;
  $("#commands").hidden = !enabled; $("#sign-out").hidden = !enabled;
}
async function copyListingLink(url, button, status) {
  try {
    let copied = false;
    if (typeof navigator !== "undefined" && navigator.clipboard && navigator.clipboard.writeText) {
      try { await navigator.clipboard.writeText(url); copied = true; } catch (_) {}
    }
    if (!copied) {
      const field = document.createElement("textarea");
      field.value = url; field.setAttribute("aria-hidden", "true");
      field.style.position = "fixed"; field.style.opacity = "0";
      document.body.append(field);
      try { field.select(); copied = document.execCommand("copy"); }
      finally { field.remove(); button.focus(); }
    }
    if (!copied) throw new Error("Copy unavailable");
    status.textContent = "Copied";
  } catch (_) { status.textContent = "Couldn't copy. Long-press the link to copy it."; }
}

function addLinks(container, text, listingUrls = []) {
  const re = /https?:\/\/[^\s<>"']+|\/pay(?:_[a-z0-9_]+)?\b|\/resume_schedule\b/gi;
  const listings = Array.isArray(listingUrls) ? listingUrls.filter(url => typeof url === "string" && url) : [];
  let last = 0;
  for (const match of text.matchAll(re)) {
    container.append(document.createTextNode(text.slice(last, match.index)));
    let url = match[0], tail = "";
    if (url.toLowerCase() === "/pay" || url.toLowerCase().startsWith("/pay_") || url.toLowerCase() === "/resume_schedule") {
      const button = document.createElement("button");
      button.type = "button"; button.className = "payment-command"; button.textContent = url;
      button.addEventListener("click", () => submitText(url));
      container.append(button); last = match.index + match[0].length; continue;
    }
    const listingUrl = listings.find(candidate => url.startsWith(candidate) && /^[),.!?]*$/.test(url.slice(candidate.length)));
    if (listingUrl) { tail = url.slice(listingUrl.length); url = listingUrl; }
    else while (/[),.!?]$/.test(url)) { tail = url.slice(-1) + tail; url = url.slice(0, -1); }
    try {
      const parsed = new URL(url);
      if (!["http:", "https:"].includes(parsed.protocol)) throw new Error("Invalid URL");
      const link = document.createElement("a"); link.href = parsed.href;
      link.target = "_blank"; link.rel = "noopener noreferrer";
      if (listingUrl) {
        link.textContent = `View listing on ${parsed.hostname.replace(/^www\./i, "")}`;
        const wrapper = document.createElement("span"); wrapper.className = "listing-link";
        const button = document.createElement("button"); button.type = "button";
        button.className = "listing-copy"; button.textContent = "⧉";
        button.title = "Copy listing link"; button.setAttribute("aria-label", "Copy listing link");
        const status = document.createElement("span"); status.className = "listing-copy-status";
        status.setAttribute("aria-live", "polite");
        button.addEventListener("click", () => copyListingLink(url, button, status));
        wrapper.append(link, button, status); container.append(wrapper, document.createTextNode(tail));
      } else {
        link.textContent = url; container.append(link, document.createTextNode(tail));
      }
    } catch (_) { container.append(document.createTextNode(match[0])); }
    last = match.index + match[0].length;
  }
  container.append(document.createTextNode(text.slice(last)));
}
function avatar() {
  const icon = document.createElement("img"); icon.className = "assistant-avatar";
  icon.src = "/assets/favicon.svg"; icon.alt = "";
  return icon;
}
function render(items, busy) {
  const signature = JSON.stringify([items, busy]);
  if (signature === lastSignature) return;
  const nearBottom = conversation.scrollHeight - conversation.scrollTop - conversation.clientHeight < 120;
  lastSignature = signature;
  $("#chat-intro").hidden = items.length > 0;
  messages.replaceChildren(...items.map(item => {
    const row = document.createElement("div"); row.className = "message-row " + (item.role === "user" ? "user" : "assistant");
    if (item.role !== "user") row.append(avatar());
    const group = document.createElement("div"), bubble = document.createElement("div"); bubble.className = "message-body";
    addLinks(bubble, item.text || "", item.role === "assistant" ? item.listing_urls : []);
    const label = document.createElement("div"); label.className = "message-role";
    label.textContent = item.role === "user" ? "You" : item.role === "admin" ? "WeSabiCars support" : "WeSabiCars";
    group.append(bubble, label); row.append(group); return row;
  }));
  $("#typing").hidden = !busy;
  if (nearBottom || items.length <= 2) conversation.scrollTop = conversation.scrollHeight;
}
function requireSignIn(message = "We couldn't keep you signed in. Allow cookies for this site, then request a new code to sign in again.") {
  csrf = ""; authStatus = null; authChallenge = "";
  $("#email-code").value = ""; $("#name").value = "";
  setEnabled(false);
  $("#commands-dialog").close();
  if (purchase.open) closePurchase();
  registration.hidden = false;
  setAuthStage("email");
  const error = $("#registration-error");
  error.textContent = message; error.hidden = false;
}
async function refresh() {
  // Verification supplies a CSRF token before a new user has finished registration.
  if (!csrf || !registration.hidden || loading || document.hidden) return;
  loading = true;
  try {
    const result = await api("/api/messages");
    pending = result.pending;
    render(result.messages, pending);
  } catch (error) {
    if (error.status === 401) requireSignIn();
    else chatError(error.message);
  } finally { loading = false; }
}

$("#registration-form").addEventListener("submit", async event => {
  event.preventDefault();
  const button = $("#registration-submit"), error = $("#registration-error");
  button.disabled = true; error.hidden = true;
  try {
    if (authStage === "email") {
      const result = await api("/api/auth/start", {email:$("#email").value});
      showCodeChallenge(result);
    } else if (authStage === "code") {
      const result = await api("/api/auth/verify", {challenge:authChallenge, code:$("#email-code").value, visit:await campaignVisit()});
      $("#email-code").value = ""; authChallenge = "";
      await openSession(result);
    } else {
      await api("/api/profile/name", {name:$("#name").value});
      await openSession({...authStatus, name_required:false});
    }
  } catch (failure) {
    if (failure.status === 401) {
      if (authStage === "name") {
        return requireSignIn("Your email was verified, but your session ended before we could save your name. Allow cookies for this site, then sign in again with a new code.");
      }
      return requireSignIn(failure.message + " Enter your email to request a new code.");
    }
    error.textContent = failure.message;
    error.hidden = false;
  }
  finally { button.disabled = false; }
});
function showCodeChallenge(result) {
  authChallenge = result.challenge;
  $("#email-code").value = "";
  const feedback = $("#registration-error");
  feedback.textContent = result.warning || ""; feedback.hidden = !result.warning;
  setAuthStage("code");
}
function setAuthStage(stage) {
  authStage = stage;
  const email = stage === "email", code = stage === "code", name = stage === "name";
  $("#email-details").hidden = !email; $("#email").disabled = !email;
  $("#code-field").hidden = !code; $("#email-code").disabled = !code; $("#email-code").required = code;
  $("#name-field").hidden = !name; $("#name").disabled = !name; $("#name").required = name;
  $("#code-actions").hidden = !code; $("#registration-note").hidden = !email; $("#name-actions").hidden = !name;
  $("#registration-title").textContent = code ? "Check your inbox." : name ? "What is your full name?" : "Sign in.";
  $("#registration-copy").textContent = code ? `Enter the six-digit code we sent to ${$("#email").value}.` :
    name ? "Your email is verified. Enter your full name to finish setting up your account." : "Enter your email to sign in or create an account. We'll send you a code.";
  $("#registration-submit").textContent = code ? "Verify and continue" : name ? "Finish registration" : "Send my code";
  $(code ? "#email-code" : name ? "#name" : "#email").focus();
}
async function openSession(session) {
  csrf = session.csrf; authStatus = session;
  if (session.name_required) {
    setEnabled(false); registration.hidden = false; setAuthStage("name"); return;
  }
  registration.hidden = true; setEnabled(true); await refresh();
  if (!csrf) return;
  if (session.notice) chatError(session.notice); else showLinkedStatus(session);
  input.focus();
  const intent = purchaseIntent;
  purchaseIntent = "";
  if (session.open_plans || intent === "#plans") return showPlans();
  if (intent) return loadOrder(intent.split("=")[1], intent.startsWith("#cancel="));
}
$("#change-email").addEventListener("click", () => { authChallenge = ""; $("#registration-error").hidden = true; setAuthStage("email"); });
$("#resend-code").addEventListener("click", async event => {
  const button = event.currentTarget, previous = authChallenge;
  button.disabled = true; $("#registration-error").hidden = true;
  try {
    const result = await api("/api/auth/start", {email:$("#email").value});
    if (authChallenge === previous) showCodeChallenge(result);
  } catch (error) {
    if (authChallenge === previous) {
      $("#registration-error").textContent = error.message; $("#registration-error").hidden = false;
    }
  } finally { button.disabled = false; }
});

const purchase = $("#purchase"), purchaseContent = $("#purchase-content");
const purchaseActions = $("#purchase-actions"), purchaseStatus = $("#purchase-status");
let purchaseIntent = "", purchaseVersion = 0, purchaseTimer;
const loopback = () => ["localhost", "127.0.0.1", "[::1]"].includes(window.location.hostname);
const sandboxOrigin = "https://sandbox-checkout.bachs.io";
let localSandbox = false, sandboxSDK;
const productNames = {tier1_weekly:"Tier 1 weekly", tier1_monthly:"Tier 1 monthly",
  tier2_monthly:"Tier 2 monthly", tier3_monthly:"Tier 3 monthly", vin_check:"One VIN check"};
const localTime = value => new Date(value).toLocaleString(undefined, {dateStyle:"medium", timeStyle:"short"});

function purchaseText(tag, text) {
  const element = document.createElement(tag);
  element.textContent = text;
  return element;
}
function purchaseAction(label, handler, primary = false) {
  const button = purchaseText("button", label);
  button.type = "button";
  button.className = primary ? "button button-dark" : "quiet-button";
  button.addEventListener("click", handler);
  purchaseActions.append(button);
}
function purchaseScreen(title, message = "") {
  if (purchaseTimer) clearTimeout(purchaseTimer);
  $("#purchase-title").textContent = title;
  purchaseStatus.textContent = message;
  purchaseContent.replaceChildren();
  purchaseActions.replaceChildren();
  if (!purchase.open) purchase.showModal();
  purchase.scrollTop = 0;
  return ++purchaseVersion;
}
function closePurchase() {
  purchaseVersion++;
  if (purchaseTimer) clearTimeout(purchaseTimer);
  purchase.close();
}
$("#purchase-close").addEventListener("click", closePurchase);
purchase.addEventListener("cancel", closePurchase);

function purchaseError(error, version) {
  if (version !== purchaseVersion) return;
  purchaseStatus.textContent = error.message;
  purchaseActions.replaceChildren();
  purchaseAction("Back to plans", showPlans);
}
async function showPlans() {
  const version = purchaseScreen("Plans & VIN checks", "Loading prices…");
  try {
    const catalogue = await api("/api/plans");
    if (version !== purchaseVersion) return;
    localSandbox = catalogue.checkout === "sandbox" && loopback();
    $("#purchase-kicker").textContent = catalogue.checkout === "sandbox" ? "TEST CHECKOUT" : "YOUR ACCOUNT";
    purchaseStatus.textContent = catalogue.checkout ? "" : "Checkout is temporarily unavailable. Please contact support.";
    purchaseContent.append(purchaseText("p", "Searches return up to five cars. Free includes one search a day. Paid plans are prepaid and never renew automatically."));
    function choice(code, amount, text, enabled = true) {
      const button = document.createElement("button"), label = document.createElement("span");
      button.type = "button";
      button.className = "purchase-option" + (code === "vin_check" ? " vin" : "");
      label.append(purchaseText("strong", productNames[code]), purchaseText("small", text));
      button.append(label, purchaseText("b", "$" + amount));
      button.disabled = !catalogue.checkout || !enabled;
      button.addEventListener("click", () => requestQuote(code));
      purchaseContent.append(button);
    }
    for (const plan of catalogue.plans) {
      if (plan.code === "free") continue;
      const limit = plan.daily_results === null ? "Unlimited · fair use applies" : plan.daily_results + " searches a day";
      choice(plan.code, plan.price_usd, limit + (plan.scheduled_searches ? " · Scheduling" : ""));
    }
    choice("vin_check", catalogue.vin_price_usd, catalogue.vin_enabled ?
      "One U.S. history report · Any plan · No expiry" : "Currently unavailable", catalogue.vin_enabled);
    const terms = document.createElement("details");
    terms.append(purchaseText("summary", "Tier 3 fair use and purchase terms"),
      purchaseText("p", "After 30 daily results, we monitor rapid manual searches. More than 10 in five minutes triggers a warning. Continuing at that pace pauses manual searches for 15 minutes, then 30, then 60. Pauses lift automatically. After 24 hours without an incident the next pause resets to 15 minutes. Schedules and VIN checks are unaffected."),
      purchaseText("p", "Weekly access lasts seven days. Monthly access lasts one calendar month. Upgrades are prorated. Renewals and lower tiers start after existing access. VIN checks are separate. Only delivered results and reports count."));
    purchaseContent.append(terms);
    purchaseContent.append(purchaseText("p", "Prices in USD include processing fees. Bachs shows available local currencies at checkout."));
    purchaseAction("Recent orders and balance", showOrderHistory);
  } catch (error) { purchaseError(error, version); }
}
async function showOrderHistory() {
  const version = purchaseScreen("Recent orders", "Checking your account…");
  try {
    const result = await api("/api/orders");
    if (version !== purchaseVersion) return;
    purchaseStatus.textContent = result.orders.length ? "" : "No orders yet.";
    purchaseContent.append(purchaseText("p", result.plan + " · Standalone VIN credits remaining " + result.vin_credits));
    for (const order of result.orders) {
      const button = document.createElement("button"), label = document.createElement("span");
      button.type = "button";
      button.className = "purchase-option";
      label.append(purchaseText("strong", productNames[order.code] + " · $" + order.amount),
                   purchaseText("small", localTime(order.created_at) + " · " + order.status));
      button.append(label, purchaseText("b", "↗"));
      button.addEventListener("click", () => loadOrder(order.reference, true));
      purchaseContent.append(button);
    }
    purchaseAction("Back to plans", showPlans);
  } catch (error) { purchaseError(error, version); }
}
async function requestQuote(code) {
  const version = purchaseScreen("Review your order", "Checking your plan…");
  try {
    const order = await api("/api/checkout/quote", {code});
    if (version === purchaseVersion) showOrder(order);
  } catch (error) { purchaseError(error, version); }
}
// Bachs rejects localhost redirect URLs. Keep the chat open beneath its sandbox checkout.
function loadSandboxSDK() {
  if (!sandboxSDK) sandboxSDK = new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = "https://checkout.bachs.io/bachs.js";
    script.onload = () => {
      try {
        window.Bachs.Initialize({baseUrl:sandboxOrigin});
        resolve(window.Bachs.Checkout);
      } catch (error) { reject(error); }
    };
    script.onerror = reject;
    document.head.append(script);
  }).catch(error => { sandboxSDK = null; throw error; });
  return sandboxSDK;
}

async function sandboxCheckout(order, version) {
  let checkout;
  function fallback() {
    if (version !== purchaseVersion) return;
    purchaseScreen("Bachs checkout", "Embedded checkout couldn’t load. Keep this tab open for confirmation.");
    checkout?.close();
    purchaseAction("Open checkout in a new tab", () => {
      window.open(order.url, "_blank", "noopener,noreferrer");
      loadOrder(order.reference);
    }, true);
    purchaseAction("Check payment status", () => loadOrder(order.reference));
  }
  // Even if the provider's completion event is missed, the verified order can finish the flow.
  async function checkStatus() {
    if (version !== purchaseVersion) return;
    let current;
    try { current = await api("/api/orders/" + order.reference); }
    catch (_) { /* Retry a transient network error while checkout is open. */ }
    if (version !== purchaseVersion) return;
    if (current && ["paid", "review", "expired"].includes(current.status)) {
      showOrder(current, true);
      checkout.close();
      return;
    }
    purchaseTimer = setTimeout(checkStatus, 3000);
  }
  try {
    purchaseTimer = setTimeout(fallback, 15000);
    checkout = await loadSandboxSDK();
    if (version !== purchaseVersion) return;
    purchase.close();
    await checkout.open({checkoutUrl:order.url, options:{autoCloseOnComplete:false}, onEvent({type}) {
      if (version !== purchaseVersion) return;
      if (type === "checkout.error") return fallback();
      if (["checkout.completed", "checkout.closed", "checkout.expired"].includes(type)) {
        // An event can prompt a read. Only the signed-in customer's order can confirm payment.
        loadOrder(order.reference, type === "checkout.closed");
        if (type !== "checkout.closed") checkout.close();
      }
    }});
    if (version !== purchaseVersion) return;
    clearTimeout(purchaseTimer);
    purchaseTimer = setTimeout(checkStatus, 3000);
  } catch (_) { fallback(); }
}

async function startCheckout(order) {
  const version = purchaseScreen("Opening Bachs", "Preparing your secure checkout…");
  try {
    const result = await api("/api/checkout", {reference:order.reference});
    if (version !== purchaseVersion) return;
    if (result.url && ["pending","failed"].includes(result.status)) {
      try { sessionStorage.setItem("wesabicars_order", result.reference); } catch (_) {}
      if (loopback() && new URL(result.url).origin === sandboxOrigin) {
        return sandboxCheckout(result, version);
      }
      window.location.assign(result.url);
    } else showOrder(result);
  } catch (error) {
    purchaseError(error, version);
    if (version === purchaseVersion) purchaseAction("Check order", () => loadOrder(order.reference));
  }
}
async function loadOrder(reference, cancelled = false, version = purchaseScreen("Checking your order"), attempts = 0) {
  try {
    const order = await api("/api/orders/" + reference);
    if (version === purchaseVersion) showOrder(order, true, cancelled, attempts);
  } catch (error) { purchaseError(error, version); }
}
function showOrder(order, returning = false, cancelled = false, attempts = 0) {
  const paid = order.status === "paid", vin = order.kind === "vin";
  const version = purchaseScreen(paid ? "Payment confirmed" : returning ? "Your order" : "Review your order");
  purchaseContent.append(purchaseText("h3", productNames[order.code] + " · $" + order.amount));
  if (paid || cancelled) {
    try {
      if (sessionStorage.getItem("wesabicars_order") === order.reference) sessionStorage.removeItem("wesabicars_order");
    } catch (_) {}
  }
  if (paid) {
    const starts = order.starts_at && Date.parse(order.starts_at) > Date.now();
    const expired = order.ends_at && Date.parse(order.ends_at) <= Date.now();
    if (vin) purchaseStatus.textContent = "One VIN check was added. Send /vin followed by the vehicle’s 17-character VIN.";
    else if (expired) purchaseStatus.textContent = "This period ended " + localTime(order.ends_at) + ".";
    else if (starts) purchaseStatus.textContent = "Your plan runs from " + localTime(order.starts_at) + " to " + localTime(order.ends_at) + ".";
    else purchaseStatus.textContent = "Your plan is active until " + localTime(order.ends_at) + ".";
    purchaseAction(vin ? "Enter a VIN" : "Return to chat", () => {
      closePurchase();
      if (vin) input.value = "/vin ";
      input.focus();
    }, true);
    api("/api/session").then(session => { if (session.authenticated) showLinkedStatus(session); }).catch(() => {});
  } else {
    const canPay = ["quoted","pending","failed"].includes(order.status);
    if (canPay) {
      const summary = {vin:"One standalone VIN check. This credit stays available until a report is delivered.",
        plan:"Access starts on confirmation and lasts " + (order.code === "tier1_weekly" ? "7 days." : "one calendar month."),
        queued:"This prepaid period starts " + localTime(order.starts_at) + ", after your current access.",
        upgrade:"Prorated upgrade for your remaining eligible prepaid time through " + localTime(order.ends_at) + ". No new month is added."};
      purchaseContent.append(purchaseText("p", summary[order.kind]), purchaseText("p", localSandbox
        ? "Use Bachs test payment details. You’ll return to this chat automatically after payment."
        : "One payment in USD, including processing fees. No automatic renewal."));
      if (order.code === "tier3_monthly") purchaseContent.append(purchaseText("p", "Unlimited with fair use. After 30 results a day, repeated bursts of more than 10 searches in five minutes can pause manual searches for 15 to 60 minutes after a warning."));
    }
    if (order.status === "checking") {
      purchaseStatus.textContent = "Your order is saved. Check the price again to continue.";
      purchaseAction("Verify checkout", () => startCheckout(order), true);
    }
    if (order.status === "rejected") purchaseStatus.textContent = "Checkout could not be created. Please try again or contact support.";
    if (order.status === "failed") purchaseStatus.textContent = "That payment attempt failed. You can retry in the same checkout.";
    if (order.status === "expired") purchaseStatus.textContent = "This checkout has expired. If you already paid, check the status before starting again.";
    if (order.status === "review") purchaseStatus.textContent = "We received your payment but your plan changed. Contact support with the reference below. Please don’t pay again.";
    if (["creating","uncertain"].includes(order.status)) purchaseStatus.textContent = "We’re checking this order. Please don’t pay again. If this continues, contact support with the reference below.";
    // A failed attempt can precede a successful retry in the same Bachs session.
    const confirming = returning && !cancelled && (order.status === "pending" ||
      (order.status === "failed" && attempts < 40));
    if (cancelled && order.status === "pending") purchaseStatus.textContent = "Checkout closed. No payment has been confirmed.";
    if (confirming) purchaseStatus.textContent = attempts < 40 ?
      "Waiting for confirmation from Bachs. Your account will update automatically." :
      "Still waiting for Bachs. Check payment status here or under Recent orders. Please don’t pay again.";
    if (canPay && !confirming) {
      purchaseAction(order.status === "quoted" ? "Continue to Bachs · $" + order.amount : "Resume checkout", () => startCheckout(order), true);
    }
    if (confirming || order.status === "creating") {
      if (attempts < 40) purchaseTimer = setTimeout(() => loadOrder(order.reference, false, version, attempts + 1), 3000);
    }
    if (order.status !== "quoted") purchaseAction("Check payment status", () => loadOrder(order.reference));
    purchaseAction("Back to plans", showPlans);
  }
  if (order.status !== "quoted") {
    const reference = purchaseText("p", "Order " + order.reference);
    reference.className = "purchase-reference";
    purchaseContent.append(reference);
  }
}

async function submitText(text) {
  if (!text.trim() || !csrf || !registration.hidden || sending) return;
  if (/^\/(?:pay(?:_[a-z0-9_]+)?|plans|terms|paid|stars(?:_[a-z0-9_]+)?)(?:\s|$)/i.test(text.trim())) {
    if (input.value === text) { input.value = ""; input.style.height = ""; }
    return showPlans();
  }
  sending = true;
  $("#chat-status").hidden = true;
  sendButton.disabled = true; chatError("");
  // Reuse the same identifier after a connection failure. The server may have
  // accepted the original message even if its response never reached us.
  if (!retryMessage || retryMessage.text !== text) retryMessage = {text, id:crypto.randomUUID()};
  try {
    await api("/api/messages", {text, message_id:retryMessage.id});
    retryMessage = null;
    if (input.value === text) { input.value = ""; input.style.height = ""; }
    lastSignature = "";
    await refresh();
    if (csrf) { conversation.scrollTop = conversation.scrollHeight; input.focus(); }
  } catch (error) {
    if (error.status === 401) requireSignIn();
    else chatError(error.message);
  }
  finally { sending = false; sendButton.disabled = !csrf; }
}
form.addEventListener("submit", event => { event.preventDefault(); submitText(input.value); });
input.addEventListener("input", () => { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 140) + "px"; });
input.addEventListener("keydown", event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) { event.preventDefault(); form.requestSubmit(); }
});
$("#new-search").addEventListener("click", () => submitText("/new"));
$("#commands").addEventListener("click", () => $("#commands-dialog").showModal());
$("#close-commands").addEventListener("click", () => $("#commands-dialog").close());
document.querySelectorAll("[data-command]").forEach(button => button.addEventListener("click", () => {
  $("#commands-dialog").close();
  if (["/pay", "/plans"].includes(button.dataset.command)) return showPlans();
  input.value = button.dataset.command; input.focus();
}));
async function signOut() {
  try { await api("/api/logout", {}); try { sessionStorage.removeItem("wesabicars_order"); } catch (_) {} window.location.reload(); }
  catch (error) {
    const target = registration.hidden ? $("#chat-error") : $("#registration-error");
    target.textContent = error.message; target.hidden = false;
  }
}
$("#sign-out").addEventListener("click", signOut);
$("#name-sign-out").addEventListener("click", signOut);
document.querySelectorAll(".suggestions [data-prompt]").forEach(button => button.addEventListener("click", () => {
  input.value = button.dataset.prompt; input.focus();
}));

(async () => {
  let handoff = "";
  try {
    const fragment = typeof window !== "undefined" ? window.location.hash || "" : "";
    // A hosted checkout may append its checkout_id before or after our fragment.
    const returned = /^(#(?:order|cancel)=[a-f0-9]{32})(?:\?checkout_id=[a-zA-Z0-9_-]+)?$/.exec(fragment);
    if (fragment === "#plans" || returned) {
      purchaseIntent = returned ? returned[1] : fragment;
      const search = window.location.search;
      window.history.replaceState(null, "", window.location.pathname +
        (returned && /^\?checkout_id=[a-zA-Z0-9_-]+$/.test(search) ? "" : search));
    } else if (!fragment) {
      try {
        const last = sessionStorage.getItem("wesabicars_order");
        if (/^[a-f0-9]{32}$/.test(last)) purchaseIntent = "#order=" + last;
        sessionStorage.removeItem("wesabicars_order");
      } catch (_) {}
    }
    if (fragment.startsWith("#pay=")) {
      handoff = window.location.hash.slice(5);
      // The credential stays in the fragment, and is removed before any API call.
      window.history.replaceState(null, "", window.location.pathname + window.location.search);
    }
    if (handoff) {
      const result = await api("/api/auth/handoff", {token:handoff, visit:await campaignVisit()});
      await openSession({...result, open_plans:true}); return;
    }
    const session = await api("/api/session");
    if (!session.authenticated) { registration.hidden = false; $("#email").focus(); return; }
    await openSession(session);
    await linkCampaignVisit();
  } catch (error) {
    if (handoff) {
      if (error.status === 400 || error.status === 409) {
        try {
          const session = await api("/api/session");
          if (session.authenticated) {
            await openSession({...session, notice:error.message}); return;
          }
        } catch (_) {}
      }
      registration.hidden = false;
      $("#registration-error").textContent = error.message;
      $("#registration-error").hidden = false;
    } else chatError(error.message);
  }
  finally {
    try { const prompt = sessionStorage.getItem("wesabicars_prompt"); if (prompt) { input.value = prompt; sessionStorage.removeItem("wesabicars_prompt"); } } catch (_) {}
  }
})();
if (typeof window !== "undefined" && window.addEventListener) {
  window.addEventListener("pageshow", event => {
    if (!event.persisted || !csrf) return;
    try {
      const reference = sessionStorage.getItem("wesabicars_order");
      if (/^[a-f0-9]{32}$/.test(reference)) loadOrder(reference);
    } catch (_) {}
  });
}
setInterval(refresh, 3000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
