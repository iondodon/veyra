"use strict";
// Polls the supervisor once a second and offers the three ways back:
// retry startup, discard uncommitted agent changes, restore the last working version.
// The front door also shows this page in place of the chat while the agent doesn't answer;
// there it reloads into the chat as soon as the agent answers again.

const $ = id => document.getElementById(id);
const dialog = $("confirmation");
const POLL_MS = 1000;
const DONE = {
  retry: "Veyra restarted.",
  discard: "Changes discarded. Veyra restarted.",
  restore: "Last working version restored. Veyra restarted.",
};
let preview = null;
let submitting = false;
let requested = null;  // {action, at}: an accepted action whose outcome is not shown yet
let local = true;      // Opened on the computer running Veyra; other devices confirm with the password.
const standIn = window.location.pathname !== "/recovery";

const short = revision => revision ? revision.slice(0, 12) : "";

function setText(id, text) {
  const element = $(id);
  if (element.textContent !== text) element.textContent = text;
}

function setVersion(id, revision, missing) {
  setText(id, short(revision) || missing);
  $(id).classList.toggle("missing", !revision);
}

function setFeedback(text, problem = false) {
  setText("feedback", text);
  $("feedback").classList.toggle("problem", problem);
}

const OFFLINE = "This page can’t reach Veyra’s supervisor. It keeps trying every second.";

async function call(path, payload) {
  const options = payload === undefined ? {cache: "no-store"} : {
    method: "POST", cache: "no-store",
    headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload),
  };
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error(OFFLINE);
  }
  const result = await response.json().catch(() => ({}));
  if (response.status === 401) {
    window.location.assign("/sign-in?next=/recovery");
    throw new Error("Sign in to keep using Veyra.");
  }
  if (!response.ok) {
    const error = new Error(result.error || "The supervisor couldn’t complete this request.");
    error.status = response.status;
    throw error;
  }
  return result;
}

function describe(state) {
  const changed = state.changes.length > 0;
  if (state.busy) {
    return ["Veyra is restarting", "This page updates on its own while the agent stops and starts again."];
  }
  if (state.ready && state.active_revision !== state.revision) {
    return ["Veyra is running an earlier version",
      "The checked-out version couldn’t start, so the version before it keeps running."];
  }
  if (state.ready && !state.answering) {
    return ["Veyra is starting", "The agent is running but doesn’t answer yet. If this lasts, retry startup."];
  }
  if (state.ready && changed) {
    return ["Veyra is running", "Agent code has uncommitted changes. Veyra can’t restart until they are committed or discarded."];
  }
  if (state.ready) {
    return ["Veyra is running", state.error ?
      "The agent restarted after a problem. The details are in the recent output below." :
      "The agent is running and answering. Open the chat to keep working."];
  }
  if (changed) {
    return ["Veyra couldn’t start", "Agent code has uncommitted changes. Commit them, or discard them here, so Veyra can start."];
  }
  if (state.error) {
    return ["Veyra couldn’t start", "Retry startup, or go back to the last working version."];
  }
  return ["Veyra is starting", "This page stays available while the agent starts or restarts."];
}

function agentState(state) {
  if (state.busy) return ["waiting", "Restarting"];
  if (state.ready && state.answering) return ["running", "Agent running"];
  if (state.ready) return ["waiting", "Agent starting"];
  if (state.error) return ["failed", "Agent stopped"];
  return ["waiting", "Agent starting"];
}

function showDiagnostics(lines) {
  const log = $("diagnostics");
  const text = lines.join("\n") || "No output yet.";
  if (log.textContent === text) return;
  const following = log.scrollHeight - log.scrollTop - log.clientHeight < 8;
  log.textContent = text;
  if (following) log.scrollTop = log.scrollHeight;
}

function render(state) {
  const [title, description] = describe(state);
  const [mood, label] = agentState(state);
  const count = state.changes.length;
  const locked = state.busy || submitting;
  local = state.local !== false;

  setText("title", title);
  setText("description", description);
  setText("agent-status", label);
  $("agent-status").dataset.state = mood;
  $("error").hidden = !state.error;
  setText("error", state.error || "");

  setVersion("last-working", state.last_working, "Not recorded yet");
  setVersion("revision", state.revision, "Unavailable");
  $("current").dataset.state = state.ready && state.answering && state.active_revision === state.revision ? "running" :
    state.error ? "failed" : "waiting";
  $("pending").hidden = count === 0;
  setText("change-summary", count === 1 ? "1 uncommitted agent file" : `${count} uncommitted agent files`);

  $("retry").disabled = locked;
  $("discard").hidden = count === 0;
  $("discard").disabled = locked;
  $("restore").disabled = locked || count > 0 || !state.last_working || state.last_working === state.revision;
  setText("footnote", local ? "This page works even when Veyra itself can’t start." :
    "Signed in from another device. Discarding or restoring code asks for your password.");
  showDiagnostics(state.diagnostics);
}

function remember(action) {
  requested = {action, at: Date.now()};
}

async function poll() {
  const askedAt = Date.now();
  try {
    const state = await call("/supervisor/api/recovery");
    if (standIn && state.answering) {
      window.location.reload();  // The chat is back at this address.
      return;
    }
    render(state);
    if ($("feedback").textContent === OFFLINE) setFeedback("");
    // Actions stay busy until handled, so the first idle answer asked for later is the outcome.
    if (requested && askedAt > requested.at && !state.busy) {
      setFeedback(state.ready ? DONE[requested.action] : "");
      requested = null;
    }
  } catch (error) {
    setFeedback(error.message, true);
  } finally {
    window.setTimeout(poll, POLL_MS);
  }
}

function effect(status) {
  if (status === "??" || status.includes("A")) return "Delete new file";
  if (status.includes("R")) return "Undo rename";
  if (status.includes("D")) return "Restore deleted file";
  return "Revert changes";
}

function listChanges(changes) {
  const list = $("changes");
  list.replaceChildren(...changes.map(change => {
    const item = document.createElement("li");
    const path = document.createElement("code");
    const what = document.createElement("span");
    path.textContent = change.path;
    what.textContent = effect(change.status);
    item.append(path, what);
    return item;
  }));
  list.hidden = changes.length === 0;
}

async function openPreview(action) {
  setFeedback("");
  try {
    preview = await call("/supervisor/api/recovery/preview", {action});
  } catch (error) {
    setFeedback(error.message, true);
    return;
  }
  const discard = action === "discard";
  dialog.dataset.action = action;
  $("confirmation-title").textContent = discard ? "Discard code changes?" : "Return to a working version?";
  $("confirmation-description").textContent = discard ?
    "Veyra will reset agent code to the current commit, then start the agent again." :
    "Veyra will copy the last working agent code into a new commit, then start that version.";
  $("confirmation-version-label").textContent = discard ? "Current version" : "Last working version";
  $("confirmation-revision").textContent = short(discard ? preview.revision : preview.target);
  listChanges(preview.changes);
  $("warning").textContent = discard ? "These code changes will be permanently lost." :
    "Branch history and changes outside agent/ are kept. The agent will restart.";
  $("consent-label").hidden = !discard;
  $("consent").checked = false;
  $("password-field").hidden = local;
  $("password").value = "";
  $("confirmation-error").textContent = "";
  $("confirm").textContent = discard ? "Discard changes and retry" : "Restore version and retry";
  $("confirm").className = discard ? "danger" : "primary";
  updateConfirm();
  dialog.showModal();
}

function updateConfirm() {
  const action = dialog.dataset.action;
  $("confirm").disabled = submitting || (action === "discard" && !$("consent").checked) ||
    (!local && !$("password").value);
}

$("discard").addEventListener("click", () => openPreview("discard"));
$("restore").addEventListener("click", () => openPreview("restore"));
$("consent").addEventListener("change", updateConfirm);
$("password").addEventListener("input", updateConfirm);
$("cancel").addEventListener("click", () => dialog.close());
dialog.addEventListener("close", () => { preview = null; $("consent").checked = false; $("password").value = ""; });
dialog.addEventListener("cancel", event => { if (submitting) event.preventDefault(); });

$("confirmation-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (submitting || !preview || (preview.action === "discard" && !$("consent").checked)) return;
  if (!local && !$("password").value) return;
  submitting = true;
  $("confirm").disabled = true;
  $("cancel").disabled = true;
  try {
    const request = {action: preview.action, token: preview.token, confirmed: true};
    if (!local) request.password = $("password").value;
    await call("/supervisor/api/recovery/action", request);
    remember(preview.action);
    dialog.close();
    setFeedback("Recovery requested. Waiting for the agent to restart.");
  } catch (error) {
    if (error.status === 403 || error.status === 429) {
      // A wrong password keeps the preview: correct it and confirm again.
      $("confirmation-error").textContent = error.message;
      $("password").value = "";
    } else {
      $("confirmation-error").textContent = `${error.message} Close this dialog and open a fresh preview.`;
      preview = null;
    }
  } finally {
    submitting = false;
    $("cancel").disabled = false;
    updateConfirm();
  }
});

$("retry").addEventListener("click", async () => {
  $("retry").disabled = true;
  try {
    await call("/supervisor/api/recovery/action", {action: "retry"});
    remember("retry");
    setFeedback("Retry requested. Waiting for the agent to restart.");
  } catch (error) {
    setFeedback(error.message, true);
  }
});

poll();
