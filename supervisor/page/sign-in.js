"use strict";
// Signs another device in with the owner's password. The front door answers with an HttpOnly
// session cookie, and the page moves on to where the person was going.

const $ = id => document.getElementById(id);
const asked = new URLSearchParams(window.location.search).get("next") || "";
const next = /^\/(?!\/)[A-Za-z0-9/_.\-]*$/.test(asked) ? asked : "/";
let unlockTimer = null;
let sending = false;

async function access() {
  const response = await fetch("/supervisor/api/access", {cache: "no-store"});
  if (!response.ok) throw new Error("Veyra’s front door didn’t answer. Reload the page to try again.");
  return response.json();
}

function setProblem(text) {
  $("problem").textContent = text;
}

function lockedFor(until) {
  const minutes = Math.max(1, Math.ceil((until * 1000 - Date.now()) / 60000));
  return `Too many wrong passwords. Sign-in is locked for ${minutes} more ${minutes === 1 ? "minute" : "minutes"}.`;
}

function show(state) {
  window.clearTimeout(unlockTimer);
  if (state.local || state.signed_in) {
    if (!state.local) {
      window.location.replace(next);
      return;
    }
    $("title").textContent = "This computer is already in";
    $("description").textContent = "The computer running Veyra never needs to sign in.";
    $("sign-in").hidden = true;
    $("open-chat").hidden = false;
    return;
  }
  if (!state.password_set) {
    $("title").textContent = "No password yet";
    $("description").textContent = "Other devices can’t open Veyra until a password is set on the computer running it. " +
      "There, open Veyra’s settings and choose Password for other devices.";
    $("sign-in").hidden = true;
    return;
  }
  $("sign-in").hidden = false;
  $("footnote").hidden = false;
  const locked = Boolean(state.locked_until);
  $("password").disabled = locked;
  $("submit").disabled = locked || sending;
  if (locked) {
    setProblem(lockedFor(state.locked_until));
    // Check again when the lock ends, and keep the minutes current until then.
    const wait = Math.min(Math.max(state.locked_until * 1000 - Date.now(), 0) + 500, 30000);
    unlockTimer = window.setTimeout(refresh, wait);
  } else if ($("problem").textContent.startsWith("Too many")) {
    setProblem("");
    $("password").focus();
  }
}

async function refresh() {
  try {
    show(await access());
  } catch (error) {
    setProblem(error.message);
  }
}

$("sign-in").addEventListener("submit", async event => {
  event.preventDefault();
  if (sending || !$("password").value) return;
  sending = true;
  $("submit").disabled = true;
  setProblem("");
  try {
    const response = await fetch("/supervisor/api/sign-in", {
      method: "POST", cache: "no-store", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({password: $("password").value}),
    });
    const result = await response.json().catch(() => ({}));
    if (response.ok) {
      window.location.replace(next);
      return;
    }
    $("password").value = "";
    setProblem(result.error || "Veyra couldn’t sign you in. Try again.");
    if (response.status === 429 || response.status === 409) await refresh();
  } catch {
    setProblem("Veyra’s front door didn’t answer. Check the connection and try again.");
  } finally {
    sending = false;
    $("submit").disabled = $("password").disabled;
    if (!$("password").disabled) $("password").focus();
  }
});

$("password").addEventListener("input", () => {
  if (!$("problem").textContent.startsWith("Too many")) setProblem("");
});

refresh();
