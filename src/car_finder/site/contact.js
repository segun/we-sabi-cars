"use strict";

const form = document.querySelector("#contact-form");
const emailInput = document.querySelector("#contact-email");
const messageInput = document.querySelector("#contact-message");
const feedback = document.querySelector("#contact-feedback");
const submit = document.querySelector("#contact-submit");
const back = document.querySelector("#contact-back");
const requestedSource = new URLSearchParams(window.location.search).get("from");
const source = ["home", "chat"].includes(requestedSource) ? requestedSource : "website";
let sending = false;

if (source === "chat") {
  back.href = "/chat";
  back.textContent = "← Back to chat";
}

function showFeedback(message, error) {
  feedback.textContent = message;
  feedback.className = "contact-feedback " + (error ? "is-error" : "is-success");
  feedback.hidden = !message;
}

form.addEventListener("submit", async event => {
  event.preventDefault();
  if (sending) return;
  const email = emailInput.value.trim(), message = messageInput.value.trim();
  if (!email || message.length < 3) {
    showFeedback("Please enter your email and a message of at least 3 characters.", true);
    return;
  }
  sending = true;
  submit.disabled = true;
  submit.textContent = "Sending…";
  showFeedback("", false);
  try {
    let response;
    try {
      response = await fetch("/api/contact", {
        method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({email, message, source}),
      });
    } catch (_) { throw new Error("Couldn't connect. Check your connection and try again."); }
    const result = await response.json().catch(() => ({}));
    if (!response.ok || result.ok !== true) throw new Error(result.error || "We couldn't send your message. Please try again.");
    messageInput.value = "";
    showFeedback("Thanks for reaching out. Your message has been sent, and we'll reply by email.", false);
  } catch (error) {
    showFeedback(error.message || "Couldn't connect. Please try again.", true);
  } finally {
    sending = false;
    submit.disabled = false;
    submit.textContent = "Send message ↗";
  }
});

// A signed-in customer can edit the prefilled address before sending.
fetch("/api/session", {credentials: "same-origin"}).then(response => response.ok ? response.json() : null)
  .then(session => {
    if (session && session.authenticated && session.email && !emailInput.value.trim()) emailInput.value = session.email;
  }).catch(() => {});
