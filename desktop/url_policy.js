"use strict";

// URL policy for window.open targets: parsed-origin comparison instead of
// string prefixes (the app URL ends with "/", so prefix checks misjudge
// every same-origin path).

function isHttpUrl(value) {
  try {
    const url = new URL(value);
    return url.protocol === "http:" || url.protocol === "https:";
  } catch {
    return false;
  }
}

function isSameHttpOrigin(target, applicationUrl) {
  if (!isHttpUrl(target) || !isHttpUrl(applicationUrl)) return false;
  return new URL(target).origin === new URL(applicationUrl).origin;
}

module.exports = { isHttpUrl, isSameHttpOrigin };
