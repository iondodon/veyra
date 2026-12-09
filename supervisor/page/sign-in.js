"use strict";
// Signs a browser in with Veyra's password, or sets the first password when there is none. The
// front door answers with an HttpOnly session cookie, and the page moves on to where the person
// was going.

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

async function post(path, payload) {
  const response = await fetch(path, {
    method: "POST", cache: "no-store", headers: {"Content-Type": "application/json"},
    body: JSON.stringify(payload),
  });
  const result = await response.json().catch(() => ({}));
  return {response, result};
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
  if (state.signed_in) {
    window.location.replace(next);
    return;
  }
  const first = !state.password_set;
  document.title = first ? "Set Veyra’s password" : "Sign in to Veyra";
  $("title").textContent = first ? "Set Veyra’s password" : "Sign in to Veyra";
  $("description").textContent = first ?
    "Veyra has no password yet. Every browser, this one included, will sign in with the password you set here. " +
    "Set it now: until then, anyone who can open this address could set it instead." :
    "Enter Veyra’s password to use it in this browser.";
  $("setup").hidden = !first;
  $("sign-in").hidden = first;
  $("footnote").hidden = false;
  if (first) {
    if (!$("new-password").value) $("new-password").focus();
    return;
  }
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
    $("setup-problem").textContent = error.message;
  }
}

$("setup").addEventListener("submit", async event => {
  event.preventDefault();
  if (sending) return;
  const password = $("new-password").value;
  if (password !== $("confirm-password").value) {
    $("setup-problem").textContent = "The passwords don’t match.";
    return;
  }
  sending = true;
  $("set-password").disabled = true;
  $("setup-problem").textContent = "";
  try {
    const {response, result} = await post("/supervisor/api/password", {new_password: password});
    if (response.ok) {
      window.location.replace(next);
      return;
    }
    if (response.status === 401) {
      // Someone else set it first: this browser signs in like any other.
      await refresh();
      setProblem("Veyra’s password was just set in another browser. Sign in with it.");
      return;
    }
    $("setup-problem").textContent = result.error || "Veyra couldn’t save the password. Try again.";
  } catch {
    $("setup-problem").textContent = "Veyra’s front door didn’t answer. Check the connection and try again.";
  } finally {
    sending = false;
    $("set-password").disabled = false;
  }
});

$("sign-in").addEventListener("submit", async event => {
  event.preventDefault();
  if (sending || !$("password").value) return;
  sending = true;
  $("submit").disabled = true;
  setProblem("");
  try {
    const {response, result} = await post("/supervisor/api/sign-in", {password: $("password").value});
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
for (const id of ["new-password", "confirm-password"]) {
  $(id).addEventListener("input", () => { $("setup-problem").textContent = ""; });
}

refresh();
