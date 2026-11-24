"use strict";

const $ = selector => document.querySelector(selector);
const messages = $("#messages"), conversation = $("#conversation"), input = $("#message-input");
const form = $("#message-form"), sendButton = form.querySelector("button"), registration = $("#registration");
let csrf = "", loading = false, pending = false, sending = false, retryMessage = null;
let lastSignature = "", authChallenge = "";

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
function addLinks(container, text) {
  const re = /https?:\/\/[^\s<>"']+|\/pay(?:_[a-z0-9_]+)?\b/gi;
  let last = 0;
  for (const match of text.matchAll(re)) {
    container.append(document.createTextNode(text.slice(last, match.index)));
    let url = match[0], tail = "";
    if (url.toLowerCase() === "/pay" || url.toLowerCase().startsWith("/pay_")) {
      const button = document.createElement("button");
      button.type = "button"; button.className = "payment-command"; button.textContent = url;
      button.addEventListener("click", () => submitText(url));
      container.append(button); last = match.index + match[0].length; continue;
    }
    while (/[),.!?]$/.test(url)) { tail = url.slice(-1) + tail; url = url.slice(0, -1); }
    try {
      const parsed = new URL(url);
      if (!["http:", "https:"].includes(parsed.protocol)) throw new Error("Invalid URL");
      const link = document.createElement("a"); link.href = parsed.href; link.textContent = url;
      link.target = "_blank"; link.rel = "noopener noreferrer"; container.append(link, document.createTextNode(tail));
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
    addLinks(bubble, item.text || "");
    for (const photo of item.photos || []) {
      try {
        const url = new URL(photo.url);
        if (url.protocol !== "https:") continue;
        const image = document.createElement("img"); image.className = "message-photo"; image.src = url.href;
        image.alt = photo.caption || "Car listing photo"; image.loading = "lazy"; image.referrerPolicy = "no-referrer";
        bubble.append(image);
        if (typeof photo.caption === "string" && photo.caption) {
          const caption = document.createElement("div"); caption.className = "message-photo-caption";
          addLinks(caption, photo.caption); bubble.append(caption);
        }
      } catch (_) {}
    }
    const label = document.createElement("div"); label.className = "message-role";
    label.textContent = item.role === "user" ? "You" : item.role === "admin" ? "WeSabiCars support" : "WeSabiCars";
    group.append(bubble, label); row.append(group); return row;
  }));
  $("#typing").hidden = !busy;
  if (nearBottom || items.length <= 2) conversation.scrollTop = conversation.scrollHeight;
}
async function refresh() {
  if (!csrf || loading || document.hidden) return;
  loading = true;
  try {
    const result = await api("/api/messages");
    pending = result.pending;
    render(result.messages, pending);
  } catch (error) {
    if (error.status === 401) {
      csrf = ""; setEnabled(false); $("#commands-dialog").close(); registration.hidden = false;
    }
    else chatError(error.message);
  } finally { loading = false; }
}

$("#registration-form").addEventListener("submit", async event => {
  event.preventDefault();
  const button = $("#registration-submit"), error = $("#registration-error");
  button.disabled = true; error.hidden = true;
  try {
    if (!authChallenge) {
      const result = await api("/api/auth/start", {name:$("#name").value, email:$("#email").value});
      authChallenge = result.challenge; setCodeStage(true);
    } else {
      const result = await api("/api/auth/verify", {challenge:authChallenge, code:$("#email-code").value, visit:await campaignVisit()});
      $("#email-code").value = ""; authChallenge = ""; setCodeStage(false); csrf = result.csrf;
      registration.hidden = true; setEnabled(true); await refresh();
      if (result.notice) chatError(result.notice);
      else showLinkedStatus(result);
      input.focus();
    }
  } catch (failure) { error.textContent = failure.message; error.hidden = false; }
  finally { button.disabled = false; }
});
function setCodeStage(active) {
  $("#email-details").hidden = active; $("#email").disabled = active; $("#name").disabled = active;
  $("#code-field").hidden = !active; $("#email-code").disabled = !active; $("#email-code").required = active;
  $("#code-actions").hidden = !active; $("#registration-note").hidden = active;
  $("#registration-title").textContent = active ? "Check your inbox." : "Let's make this personal.";
  $("#registration-copy").textContent = active ? `Enter the six-digit code we sent to ${$("#email").value}.` : "Enter your email to sign in or create an account. We'll send you a code.";
  $("#registration-submit").textContent = active ? "Verify and continue" : "Send my code";
  $(active ? "#email-code" : "#email").focus();
}
$("#change-email").addEventListener("click", () => { authChallenge = ""; $("#registration-error").hidden = true; setCodeStage(false); });
$("#resend-code").addEventListener("click", async event => {
  event.currentTarget.disabled = true; $("#registration-error").hidden = true;
  try { const result = await api("/api/auth/start", {name:$("#name").value, email:$("#email").value});
    authChallenge = result.challenge; $("#email-code").value = ""; $("#email-code").focus(); }
  catch (error) { $("#registration-error").textContent = error.message; $("#registration-error").hidden = false; }
  finally { event.currentTarget.disabled = false; }
});

async function submitText(text) {
  if (!text.trim() || !csrf || sending) return;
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
    await refresh(); conversation.scrollTop = conversation.scrollHeight; input.focus();
  } catch (error) { chatError(error.message); }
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
  input.value = button.dataset.command; $("#commands-dialog").close(); input.focus();
}));
$("#sign-out").addEventListener("click", async () => {
  try { await api("/api/logout", {}); window.location.reload(); }
  catch (error) { chatError(error.message); }
});
document.querySelectorAll(".suggestions [data-prompt]").forEach(button => button.addEventListener("click", () => {
  input.value = button.dataset.prompt; input.focus();
}));

(async () => {
  let handoff = "";
  try {
    if (typeof window !== "undefined" && window.location.hash.startsWith("#pay=")) {
      handoff = window.location.hash.slice(5);
      // The credential stays in the fragment, and is removed before any API call.
      window.history.replaceState(null, "", window.location.pathname + window.location.search);
    }
    if (handoff) {
      const result = await api("/api/auth/handoff", {token:handoff, visit:await campaignVisit()});
      csrf = result.csrf; registration.hidden = true; setEnabled(true); await refresh();
      if (result.notice) chatError(result.notice); else showLinkedStatus(result);
      input.focus(); return;
    }
    const session = await api("/api/session");
    if (!session.authenticated) { registration.hidden = false; $("#email").focus(); return; }
    csrf = session.csrf; setEnabled(true); await refresh(); showLinkedStatus(session);
    await linkCampaignVisit();
  } catch (error) {
    if (handoff) {
      if (error.status === 400 || error.status === 409) {
        try {
          const session = await api("/api/session");
          if (session.authenticated) {
            csrf = session.csrf; setEnabled(true); await refresh();
            chatError(error.message); return;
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
setInterval(refresh, 3000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
