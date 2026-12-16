"use strict";

const token = window.location.pathname.slice("/vin-report/".length);
if (/^[A-Za-z0-9_-]{1,160}$/.test(token)) {
  document.querySelector("#report-frame").src = "/vin-report-content/share-report/" + token;
}
