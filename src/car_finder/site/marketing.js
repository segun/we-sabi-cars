"use strict";

// Campaign labels survive the trip from the landing page to chat and Telegram.
// This code never collects message contents, VINs, names or email addresses.
(() => {
  const key = "wesabicars_campaign_visit";
  const maxAge = 7 * 24 * 60 * 60 * 1000;
  let current = null;
  const read = () => {
    try {
      const saved = JSON.parse(localStorage.getItem(key) || "null");
      if (saved && /^[A-Za-z0-9_-]{16,64}$/.test(saved.token) &&
          Number.isFinite(saved.at) && Date.now() >= saved.at && Date.now() - saved.at <= maxAge) return saved.token;
      localStorage.removeItem(key);
    } catch (_) {}
    return null;
  };
  const remember = token => {
    current = token;
    try { localStorage.setItem(key, JSON.stringify({token, at:Date.now()})); } catch (_) {}
  };
  const updateTelegramLinks = token => {
    if (!token) return;
    document.querySelectorAll('a[href*="t.me/WeSabiCarsBot"]').forEach(anchor => {
      try {
        const url = new URL(anchor.href, window.location.href);
        if (url.hostname.toLowerCase() !== "t.me" || url.pathname.toLowerCase() !== "/wesabicarsbot") return;
        url.searchParams.set("start", "ad_" + token);
        anchor.href = url.toString();
      } catch (_) {}
    });
  };

  const params = new URLSearchParams(window.location.search);
  const source = params.get("utm_source");
  let ready;
  if (source && globalThis.crypto && typeof globalThis.crypto.randomUUID === "function") {
    const token = globalThis.crypto.randomUUID().replaceAll("-", "");
    const payload = {token, source, medium:params.get("utm_medium") || "",
      campaign:params.get("utm_campaign") || "", content:params.get("utm_content") || "",
      fbclid:params.get("fbclid") || "", ttclid:params.get("ttclid") || "",
      sccid:params.get("ScCid") || params.get("scCid") || params.get("sccid") || "",
      path:window.location.pathname};
    // Make the deep link available immediately; the request is kept alive if
    // the visitor opens Telegram before the website has finished loading.
    updateTelegramLinks(token);
    ready = fetch("/api/marketing/visit", {method:"POST", credentials:"same-origin", keepalive:true,
      headers:{"Content-Type":"application/json"}, body:JSON.stringify(payload)})
      .then(response => {
        if (!response.ok) throw new Error("Campaign visit unavailable");
        remember(token); updateTelegramLinks(token); return token;
      }).catch(() => null);
  } else {
    current = read();
    updateTelegramLinks(current);
    ready = Promise.resolve(current);
  }
  window.WeSabiMarketing = {ready, token:() => current || read()};
})();
