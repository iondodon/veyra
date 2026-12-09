"use strict";
// Veyra's chat page: the working log (polled from /api/events), the composer, settings and dialogs.

const $ = selector => document.querySelector(selector);
const $$ = selector => document.querySelectorAll(selector);
const log = $("#messages");
const conversation = $("#conversation");
const input = $("#message");
const sendButton = $("#send");
const stopButton = $("#stop");
const settings = $(".settings");
const apiDialog = $("#api-dialog");
const passwordDialog = $("#password-dialog");

const SERVICES = {chatgpt: "ChatGPT subscription", claude: "Claude subscription", gemini_plan: "Gemini subscription",
  openai: "OpenAI API", anthropic: "Anthropic API", gemini_api: "Gemini API"};
const SUBSCRIPTIONS = {chatgpt: "ChatGPT", claude: "Claude", gemini_plan: "Gemini"};
const COMMIT = /^[0-9a-f]{7,40}$/;

let status = {ready: false, busy: false, approval_id: null, service: {}};
let cursor = 0;
let connected = false;
let historyLoaded = false;  // Entries already there when the page opens never animate.
let notice = "";
// Sign-in for other devices belongs to the supervisor's front door, not to this page's server.
let access = {local: true, password_set: false, locked_until: null};
let polling = Promise.resolve();
let stopping = false;       // A Stop request is on its way.
const saving = {message: false, password: false, key: false, code: false, search: false};
let searchSaves = 0;        // Web search switch saves, so status fetched before one can't flip it back.

// The log -------------------------------------------------------------------------------

function entry(event) {
  const article = document.createElement("article");
  const role = ["user", "assistant", "system", "tool"].includes(event.role) ? event.role : "system";
  article.className = "message " + role;
  article.dataset.kind = /^[a-z_]{1,32}$/.test(event.kind || "") ? event.kind : "message";
  const commands = event.kind === "approval" ? approvalCommands(event) : [];
  const label = element("div", "label", labelFor(event, commands.length));
  const body = element("div", "body");
  article.append(label);
  if (event.kind === "approval") {
    article.classList.add("approval");
    appendText(body, commands.map(command => "$ " + command).join("\n"));
  } else {
    appendText(body, String(event.text || ""));
  }
  if (event.kind === "update") {
    if (event.title) article.append(element("p", "milestone-title", event.title));
    if (historyLoaded) article.classList.add("arrived");
  }
  article.append(body);
  if (role === "assistant" && event.search && typeof event.search === "object") article.append(searchSources(event.search));
  if (event.kind === "update") article.append(releaseLinks(event.links));
  if (event.kind === "approval") article.append(approvalButtons(event.approval_id, commands.length));
  if (event.kind === "setup" || event.kind === "key_request") setupActions(article, event);
  if (event.kind === "sign_in") signInActions(article);
  return article;
}

function approvalCommands(event) {
  if (Array.isArray(event.commands)) return event.commands.map(String);
  return String(event.text || "").split("\n").filter(line => line.startsWith("$ ")).map(line => line.slice(2));
}

function labelFor(event, commandCount) {
  const commands = commandCount === 1 ? "1 command" : commandCount + " commands";
  return {
    approval: "Veyra wants to run " + commands + " on this computer",
    update: COMMIT.test(event.commit || "") ? "Veyra is now version " + event.commit.slice(0, 7) : "Veyra has a new version",
    error: "Veyra ran into a problem", command: "Command", output: "Output",
  }[event.kind] || {user: "You", tool: "Command output"}[event.role] || "Veyra";
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function appendText(target, text) {
  // Model and command output stay plain text; only http(s) addresses become links.
  let end = 0;
  for (const match of text.matchAll(/https?:\/\/[^\s<>"']+/g)) {
    target.append(text.slice(end, match.index));
    const link = element("a", "", match[0].startsWith("https://auth.openai.com/") ? "Continue with ChatGPT" : match[0]);
    link.href = match[0];
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    target.append(link);
    end = match.index + match[0].length;
  }
  target.append(text.slice(end));
}

function searchSources(search) {
  // What the service's own web search did for this reply, and the pages behind it.
  const box = element("div", "sources");
  const searches = Number(search.searches) || 0;
  const failures = Number(search.failures) || 0;
  const pages = [];
  for (const source of Array.isArray(search.sources) ? search.sources : []) {
    let url;
    try { url = new URL(String(source && source.url)); } catch { continue; }
    if (url.protocol !== "https:" && url.protocol !== "http:") continue;
    const item = element("li");
    const link = element("a", "", String(source.title || url.hostname));
    link.href = url.href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    item.append(link);
    // Google's grounding links all pass through one redirect host; their title names the site.
    if (url.hostname !== "vertexaisearch.cloud.google.com") item.append(element("span", "host", url.hostname.replace(/^www\./, "")));
    pages.push(item);
  }
  const summary = pages.length ? "Sources from web search"
    : searches ? "Searched the web. The service returned no source links." : "";
  if (summary) box.append(element("p", "", summary));
  if (pages.length) {
    const list = element("ul");
    list.append(...pages);
    box.append(list);
  }
  const suggestions = (Array.isArray(search.suggestions) ? search.suggestions : [])
    .filter(query => typeof query === "string" && query.trim()).slice(0, 5);
  if (suggestions.length) {
    // Google's terms: a reply grounded in Google Search is shown with its Search suggestions.
    const row = element("div", "suggestions");
    row.append(element("span", "", "Google Search suggestions"));
    for (const query of suggestions) {
      const link = element("a", "", query);
      link.href = "https://www.google.com/search?q=" + encodeURIComponent(query);
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      row.append(link);
    }
    box.append(row);
  }
  if (failures) {
    box.append(element("p", "failed", searches
      ? "Some searches failed, so parts of this reply may not be current."
      : "Web search failed, so this reply isn’t based on current sources."));
  }
  return box;
}

function releaseLinks(links) {
  const actions = element("div", "setup-actions");
  for (const item of Array.isArray(links) ? links : []) {
    if (typeof item.path !== "string" || !item.path.startsWith("/")) continue;
    const url = new URL(item.path, window.location.origin);
    if (url.origin !== window.location.origin) continue;
    const link = element("a", "", item.label);
    link.href = url.href;
    actions.append(link);
  }
  return actions;
}

function approvalButtons(approvalId, count) {
  const actions = element("div", "approval-actions");
  const run = element("button", "approve", count === 1 ? "Run 1 command" : "Run " + count + " commands");
  const skip = element("button", "", "Don’t run");
  for (const [button, answer] of [[run, "Approve these commands."], [skip, "Deny these commands."]]) {
    button.type = "button";
    button.dataset.approval = approvalId;
    button.addEventListener("click", () => send(answer, approvalId));
    actions.append(button);
  }
  return actions;
}

function signInLink() {
  const link = element("a");
  link.dataset.signinLink = "";
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  link.hidden = true;
  return link;
}

function setupActions(article, event) {
  const actions = element("div", "setup-actions");
  if (event.kind === "setup") {
    actions.append(signInLink());
    for (const [service, name] of Object.entries(SUBSCRIPTIONS)) {
      const button = element("button", "", "Continue with " + name);
      button.type = "button";
      button.dataset.subscription = service;
      button.addEventListener("click", () => send(button.dataset.message));
      actions.append(button);
    }
  }
  const keys = element("button", "", "Private API key form");
  keys.type = "button";
  keys.addEventListener("click", () => openApiKeys(event.provider));
  actions.append(keys);
  article.append(actions);
  if (event.kind === "setup") {
    const help = element("p", "setup-help");
    help.dataset.signinHelp = "";
    article.append(help);
  }
}

// A sign-in that ends with a code: the link opens on any device, and the code its page shows
// comes back through this form. Only the newest form is shown while that sign-in waits.
let codeForms = 0;
function signInActions(article) {
  const actions = element("div", "setup-actions");
  // Until the link exists (the official client may still be downloading), its button waits
  // dimmed in its place, with a line saying what Veyra is doing.
  const wait = element("button");
  wait.type = "button";
  wait.disabled = true;
  wait.hidden = true;
  wait.dataset.signinWait = "";
  actions.append(signInLink(), wait);
  article.append(actions);
  const step = element("p", "sign-in-step");
  step.dataset.signinStep = "";
  step.hidden = true;
  article.append(step);
  const form = element("form", "code-form");
  form.dataset.codeForm = "";
  form.hidden = true;
  form.noValidate = true;
  codeForms += 1;
  const id = "sign-in-code-" + codeForms;
  const label = element("label", "", "Sign-in code");
  label.htmlFor = id;
  const field = element("input");
  field.id = id;
  field.name = "code";
  field.autocomplete = "off";
  field.autocapitalize = "off";
  field.spellcheck = false;
  field.setAttribute("autocorrect", "off");
  field.maxLength = 4096;
  field.placeholder = "Paste the code here";
  const submit = element("button", "", "Finish sign-in");
  submit.type = "submit";
  const row = element("div", "code-row");
  row.append(field, submit);
  const problem = element("p", "code-problem");
  problem.setAttribute("role", "alert");
  problem.hidden = true;
  field.addEventListener("input", () => { problem.hidden = true; refresh(); });
  form.addEventListener("submit", event => { event.preventDefault(); sendSignInCode(form); });
  form.append(label, row, problem);
  article.append(form);
}

// Following the newest entry ------------------------------------------------------------

let following = true;
let touching = false;
let touchTimer;
let conversationHeight = conversation.clientHeight;

function scrollToLatest() {
  following = true;
  conversation.scrollTop = conversation.scrollHeight;
}

conversation.addEventListener("scroll", () => {
  // A keyboard or composer resize changes the scroll range, not the reader's intent.
  if (conversation.clientHeight !== conversationHeight) return;
  following = conversation.scrollHeight - conversation.clientHeight - conversation.scrollTop <= 32;
}, {passive: true});
conversation.addEventListener("touchstart", () => { window.clearTimeout(touchTimer); touching = true; }, {passive: true});
for (const type of ["touchend", "touchcancel"]) {
  conversation.addEventListener(type, () => { touchTimer = window.setTimeout(() => { touching = false; }, 250); }, {passive: true});
}

// Phones: size the chat to the visible viewport, so the composer stays above the keyboard.
let viewportFrame = null;
let restingHeight = window.innerHeight;
function syncViewport() {
  viewportFrame = null;
  const viewport = window.visualViewport;
  if (viewport && Math.abs(viewport.scale - 1) > .01) return;  // Let pinch zoom magnify without reflow.
  const height = viewport ? viewport.height : window.innerHeight;
  const editing = document.activeElement?.matches("input, textarea, select, [contenteditable='true']");
  if (!editing && !document.body.classList.contains("keyboard-open")) restingHeight = height;
  document.body.classList.toggle("keyboard-open", Boolean(editing && restingHeight - height > 120));
  document.documentElement.style.setProperty("--chat-height", height + "px");
  document.documentElement.style.setProperty("--chat-top", (viewport ? viewport.offsetTop : 0) + "px");
}
function scheduleViewport() {
  if (viewportFrame === null) viewportFrame = window.requestAnimationFrame(syncViewport);
}
for (const target of [window, window.visualViewport]) target?.addEventListener("resize", scheduleViewport);
window.visualViewport?.addEventListener("scroll", scheduleViewport);
document.addEventListener("focusin", scheduleViewport);
document.addEventListener("focusout", scheduleViewport);
const footer = $("footer");
new ResizeObserver(() => {
  document.documentElement.style.setProperty("--composer-height", footer.getBoundingClientRect().height + "px");
  conversationHeight = conversation.clientHeight;
  if (following && !touching) scrollToLatest();
}).observe(conversation);
syncViewport();

// Status and controls -------------------------------------------------------------------

window.VeyraUpdates.configure({poll: false, canReload: () =>
  !settings.open && !input.value && !saving.message && !saving.password && !saving.key && !saving.code && !saving.search
  && ![...$$("[data-code-form] input")].some(field => field.value)});
window.addEventListener("veyra:update", refresh);

function available() {
  return connected && status.ready && !status.busy && !saving.message && !saving.password && !saving.key;
}

function serviceLine() {
  const service = status.service || {};
  if (!SERVICES[service.provider]) return "No service chosen yet";
  return SERVICES[service.provider] + (service.model ? ", " + service.model : ", waiting for sign-in");
}

function activityLine() {
  if (window.VeyraUpdates.pending) return "An update is ready. Finish your draft or close settings to load it automatically.";
  if (notice) return notice;
  if (!connected) return "Reconnecting to Veyra…";
  if (!status.ready) return "Veyra is starting…";
  if (status.busy && (stopping || status.stopping)) return "Stopping…";
  if (status.busy) return "Veyra is working…" + elapsed();
  return status.approval_id ? "Veyra is waiting for your answer on the commands above." : "";
}

function elapsed() {
  // How long this request has run, once that is long enough to matter. Stop ends it any time.
  const seconds = Number(status.working_seconds);
  if (!Number.isFinite(seconds) || seconds < 10) return "";
  return " " + Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0");
}

function refresh() {
  const open = available();
  const service = status.service || {};
  const working = connected && status.ready && status.busy;
  if (!status.busy) stopping = false;
  sendButton.hidden = working;
  stopButton.hidden = !working;
  stopButton.disabled = stopping || Boolean(status.stopping);
  sendButton.disabled = !open || !input.value.trim();
  $$("[data-message]").forEach(button => { button.disabled = !open; });
  $$("[data-approval]").forEach(button => { button.disabled = !open || button.dataset.approval !== status.approval_id; });
  $("#activity").textContent = activityLine();
  const online = connected && status.ready;
  $("#connection").textContent = online ? "Connected" : connected ? "Starting" : "Reconnecting";
  $("#connection").classList.toggle("online", online);
  $("#model-status").textContent = $("#settings-status").textContent = serviceLine();
  $("#version").textContent = COMMIT.test(status.commit || "") ? "version " + status.commit.slice(0, 7) : "";
  $$("[data-provider]").forEach(button => {
    const active = button.dataset.provider === service.provider;
    button.classList.toggle("active", active);
    if (active) button.setAttribute("aria-current", "true"); else button.removeAttribute("aria-current");
  });
  const waiting = service.provider in SUBSCRIPTIONS && !service.connected;
  const byCode = Boolean(waiting && service.code_shown_by);
  const linkReady = Boolean(waiting && service.sign_in_url && (status.local_client || byCode));
  $$("[data-signin-link]").forEach(link => {
    link.hidden = !linkReady;
    link.textContent = "Continue with " + (SUBSCRIPTIONS[service.provider] || "ChatGPT");
    if (linkReady) link.href = service.sign_in_url; else link.removeAttribute("href");
  });
  $$("[data-subscription]").forEach(button => {
    const name = SUBSCRIPTIONS[button.dataset.subscription];
    const pending = waiting && button.dataset.subscription === service.provider;
    button.hidden = pending && linkReady;
    button.textContent = pending && !status.local_client && !byCode ? "Open " + name + " sign-in on Veyra’s computer" : "Continue with " + name;
    button.dataset.message = pending ? "Sign in with " + name + "." : "Use my " + name + " subscription.";
    button.disabled = !open;
  });
  $$("[data-signin-help]").forEach(help => {
    help.hidden = !waiting;
    help.textContent = byCode
      ? "Sign in in any browser, on any device. " + service.code_shown_by + " then shows a code to paste here."
      : "Sign-in opens in a browser on the computer running Veyra. Finish signing in there.";
  });
  // Only the newest sign-in entry waits, like its code box below.
  const preparing = byCode && !linkReady;
  const waits = [...$$("[data-signin-wait]")];
  waits.forEach((button, index) => {
    button.hidden = !(preparing && index === waits.length - 1);
    button.textContent = "Continue with " + (SUBSCRIPTIONS[service.provider] || "sign-in");
  });
  const steps = [...$$("[data-signin-step]")];
  steps.forEach((step, index) => {
    const shown = preparing && index === steps.length - 1;
    step.hidden = !shown;
    if (shown) step.textContent = service.sign_in_step || "Preparing sign-in…";
  });
  const forms = [...$$("[data-code-form]")];
  forms.forEach((form, index) => {
    const shown = Boolean(linkReady && byCode && index === forms.length - 1);
    if (form.hidden === shown) form.hidden = !shown;
    form.querySelector("label").textContent = "Sign-in code from " + (service.code_shown_by || "the sign-in page");
    form.querySelector("button").disabled = saving.code || !form.elements.code.value.trim();
    form.elements.code.readOnly = saving.code;
  });
  const searching = service.web_search !== false;
  const searchSwitch = $("#web-search");
  searchSwitch.setAttribute("aria-checked", String(searching));
  searchSwitch.querySelector("small").textContent = searching ? "On" : "Off";
  // While it saves it ignores presses but keeps focus. Like /search, it waits while Veyra works
  // or a command request waits for an answer, and says why.
  const wait = !connected || !status.ready ? ""
    : status.busy ? "Veyra is working. You can change this when it finishes."
    : status.approval_id ? "Answer the command request first, then change this." : "";
  searchSwitch.setAttribute("aria-disabled", String(saving.search));
  searchSwitch.disabled = !connected || !status.ready || Boolean(wait);
  $("#web-search-wait").textContent = wait;
  $("#web-search-wait").hidden = !wait;
}

// Talking to the server -----------------------------------------------------------------

function headers(json = false) {
  return json ? {"Content-Type": "application/json"} : {};
}

async function load() {
  try {
    let more = true;
    while (more) {
      const saves = searchSaves;
      const response = await fetch("/api/events?after=" + cursor, {cache: "no-store", headers: headers()});
      if (response.status === 401) {
        // This device's session ended (signed out, or the password changed elsewhere).
        window.location.assign("/sign-in");
        return;
      }
      if (!response.ok) throw new Error("Veyra is unavailable");
      const data = await response.json();
      if (window.VeyraUpdates.check(data.status)) return;
      if (status.session_id && status.session_id !== data.status.session_id) {
        // Veyra restarted: show the new session from its start.
        log.replaceChildren();
        cursor = 0;
        notice = "";
        status = data.status;
        continue;
      }
      if (data.events.length) {
        const follow = following && !touching;
        log.append(...data.events.map(entry));
        if (follow) scrollToLatest();
      }
      cursor = data.cursor;
      if (saves !== searchSaves || saving.search) {
        // Fetched before the switch saved: keep what the switch saved.
        data.status.service = {...data.status.service, web_search: (status.service || {}).web_search};
      }
      status = data.status;
      more = data.has_more;
    }
    connected = true;
    historyLoaded = true;
  } catch (_) {
    connected = false;  // Keep polling through restarts and network gaps.
  }
  refresh();
}

async function poll() {
  if (!saving.password) {
    polling = load();
    await polling;
  }
  window.setTimeout(poll, 500);
}

async function send(text, approvalId = null) {
  if (!available()) return;
  saving.message = true;
  notice = "";
  refresh();
  try {
    const response = await fetch("/api/messages", {method: "POST", headers: headers(true),
      body: JSON.stringify({text, approval_id: approvalId})});
    const result = await response.json();
    if (result.open_api_keys) {
      clearDraft();
      openApiKeys();
    }
    if (!response.ok) throw new Error(result.error || "Could not send your message.");
    status.busy = true;
    if (input.value.trim() === text) clearDraft();
    settings.open = false;
    scrollToLatest();
  } catch (error) {
    notice = error.message;
  } finally {
    saving.message = false;
    refresh();
    input.focus({preventScroll: true});
  }
}

async function sendSignInCode(form) {
  // The code finishes the sign-in waiting for it and never enters the chat log.
  const field = form.elements.code;
  const problem = form.querySelector(".code-problem");
  const code = field.value.trim();
  if (!code || saving.code) return;
  saving.code = true;
  problem.hidden = true;
  refresh();
  try {
    const response = await fetch("/api/sign-in-code", {method: "POST", headers: headers(true),
      body: JSON.stringify({code})});
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.error || "Could not send the code.");
    field.value = "";
  } catch (error) {
    problem.textContent = error.message;
    problem.hidden = false;
  } finally {
    saving.code = false;
    refresh();
  }
}

async function stopRequest() {
  if (stopping || !status.busy) return;
  stopping = true;
  notice = "";
  refresh();
  try {
    const response = await fetch("/api/cancel", {method: "POST", headers: headers(true), body: "{}"});
    // 409: the request finished on its own first, which is just as good.
    if (!response.ok && response.status !== 409) {
      throw new Error((await response.json()).error || "Could not stop the request.");
    }
  } catch (error) {
    stopping = false;
    notice = error.message;
  } finally {
    refresh();
  }
}

function clearDraft() {
  input.value = "";
  input.style.height = "";
}

// The composer --------------------------------------------------------------------------

$("#composer").addEventListener("submit", event => {
  event.preventDefault();
  const text = input.value.trim();
  const answersApproval = /^(?:\/approve|\/deny|approve(?: these commands)?|deny(?: these commands)?)[.!]?$/i.test(text);
  send(text, answersApproval ? status.approval_id : null);
});
input.addEventListener("keydown", event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    if (!sendButton.disabled) $("#composer").requestSubmit();
  }
});
input.addEventListener("input", () => {
  input.style.height = "auto";
  input.style.height = Math.min(input.scrollHeight, 180) + "px";
  refresh();
});
$$("[data-message]").forEach(button => button.addEventListener("click", () => send(button.dataset.message)));
stopButton.addEventListener("click", stopRequest);

// Web search ----------------------------------------------------------------------------

// The Settings switch saves the setting that /search on and /search off change, without a chat message.
async function setWebSearch(enabled) {
  if (saving.search) return;
  const problem = $("#web-search-error");
  problem.hidden = true;
  problem.textContent = "";
  saving.search = true;
  refresh();
  try {
    let response;
    try {
      response = await fetch("/api/web-search", {method: "POST", headers: headers(true), body: JSON.stringify({enabled})});
    } catch {
      throw new Error("Couldn’t reach Veyra, so web search wasn’t changed. Please try again.");
    }
    const result = await response.json().catch(() => ({}));
    if (!response.ok || typeof result.web_search !== "boolean") {
      throw new Error(result.error || "Couldn’t save web search. Please try again.");
    }
    status.service = {...status.service, web_search: result.web_search};
    searchSaves += 1;
  } catch (error) {
    problem.textContent = error.message;
    problem.hidden = false;
  } finally {
    saving.search = false;
    refresh();
  }
}
$("#web-search").addEventListener("click", () => setWebSearch((status.service || {}).web_search === false));

// Settings drawer -----------------------------------------------------------------------

function closeSettings() {
  settings.open = false;
  settings.querySelector("summary").focus();
}
settings.querySelector(".menu-close").addEventListener("click", closeSettings);
settings.addEventListener("click", event => { if (event.target === settings) settings.open = false; });
document.addEventListener("keydown", event => { if (event.key === "Escape" && settings.open) closeSettings(); });

// API keys ------------------------------------------------------------------------------

let canSaveKeys = false;
$$("[data-api-keys]").forEach(button => button.addEventListener("click", () => openApiKeys()));

async function openApiKeys(provider) {
  settings.open = false;
  $("#api-form").reset();
  if (provider in {openai: 1, anthropic: 1, gemini_api: 1}) $("#api-provider").value = provider;
  showKeyForm(false);
  $("#api-summary").textContent = "";
  $("#api-status").textContent = "Loading settings…";
  if (!apiDialog.open) apiDialog.showModal();
  try {
    const response = await fetch("/api/keys", {headers: headers(), cache: "no-store"});
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "Could not load API settings.");
    $("#api-summary").textContent = result.keys.map(key => key.key_name + ": " + (key.saved ? "saved" : "not saved")).join("; ");
    showKeyForm(result.can_save_keys);
    $("#api-local-instructions").hidden = result.can_save_keys;
    $("#api-status").textContent = "";
    if (canSaveKeys) $("#api-key").focus();
  } catch (error) {
    $("#api-status").textContent = error.message;
  }
}

function showKeyForm(allowed) {
  canSaveKeys = allowed;
  $("#api-key-fields").hidden = !allowed;
  $("#api-key").disabled = !allowed;
  $("#api-save").disabled = !allowed;
}

$("#api-cancel").addEventListener("click", () => apiDialog.close());
apiDialog.addEventListener("cancel", event => { if (saving.key) event.preventDefault(); });
apiDialog.addEventListener("close", () => { $("#api-form").reset(); $("#api-status").textContent = ""; });
$("#api-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (saving.key || !canSaveKeys) return;
  saving.key = true;
  $("#api-status").textContent = "Saving…";
  $("#api-save").disabled = $("#api-cancel").disabled = true;
  refresh();
  try {
    const response = await fetch("/api/keys", {method: "POST", headers: headers(true),
      body: JSON.stringify({provider: $("#api-provider").value, key: $("#api-key").value})});
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "Could not save the API key.");
    apiDialog.close();
  } catch (error) {
    $("#api-status").textContent = error.message;
  } finally {
    $("#api-key").value = "";
    saving.key = false;
    $("#api-save").disabled = !canSaveKeys;
    $("#api-cancel").disabled = false;
    refresh();
  }
});

// Access from other devices --------------------------------------------------------------
// The supervisor keeps the password, the sessions and the soft lock; this page only asks it.

async function supervisor(path, payload) {
  const response = await fetch("/supervisor/api/" + path, payload === undefined ? {cache: "no-store"} :
    {method: "POST", cache: "no-store", headers: headers(true), body: JSON.stringify(payload)});
  const result = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(result.error || "Veyra’s front door couldn’t do that. Try again.");
  return result;
}

function minutesLeft(until) {
  const minutes = Math.max(1, Math.ceil((until * 1000 - Date.now()) / 60000));
  return minutes + (minutes === 1 ? " more minute" : " more minutes");
}

function showAccess() {
  const locked = Boolean(access.locked_until && access.locked_until * 1000 > Date.now());
  $("#password-summary").textContent = !access.password_set ? "Not set, so only this computer can open Veyra"
    : locked ? "Sign-in is locked after too many wrong passwords" : "Other devices sign in with it";
  $("#unlock-sign-in").hidden = !(access.local && locked);
  if (locked) $("#unlock-summary").textContent = "Locked for " + minutesLeft(access.locked_until);
  $("#sign-out").hidden = access.local;
}

async function loadAccess() {
  try {
    access = await supervisor("access");
    $("#access-problem").hidden = true;
  } catch (error) {
    $("#access-problem").textContent = error.message;
    $("#access-problem").hidden = false;
  }
  showAccess();
}
settings.addEventListener("toggle", () => { if (settings.open) loadAccess(); });

$("#password-settings").addEventListener("click", () => {
  settings.open = false;
  // This computer can set or replace the password without the old one; other devices need it.
  const current = !access.local;
  $("#current-password-field").hidden = !current;
  $("#current-password").required = current;
  $("#password-title").textContent = access.password_set ? "Change password" : "Set a password";
  $("#password-intro").textContent = access.password_set ?
    "Other devices sign in with this password. Saving a new one signs out every device" + (current ? " except this one." : ".") :
    "Other devices can open Veyra once a password is set. Choose one you don’t use anywhere else.";
  passwordDialog.showModal();
});
$("#password-cancel").addEventListener("click", () => passwordDialog.close());
passwordDialog.addEventListener("cancel", event => { if (saving.password) event.preventDefault(); });
passwordDialog.addEventListener("close", () => { $("#password-form").reset(); $("#password-status").textContent = ""; });
$("#password-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (saving.password) return;
  const password = $("#new-password").value;
  if (password !== $("#confirm-password").value) {
    $("#password-status").textContent = "The new passwords do not match.";
    return;
  }
  const first = !access.password_set;
  saving.password = true;
  $("#password-status").textContent = "Saving…";
  $("#password-save").disabled = $("#password-cancel").disabled = true;
  refresh();
  try {
    await polling;  // The old session ends with the change; don't let a poll land in between.
    const request = {new_password: password};
    if (!access.local) request.current_password = $("#current-password").value;
    await supervisor("password", request);
    notice = first ? "Password saved. Other devices can now sign in with it." :
      "Password changed. Every other device was signed out.";
    passwordDialog.close();
  } catch (error) {
    $("#password-status").textContent = error.message;
  } finally {
    saving.password = false;
    $("#password-save").disabled = $("#password-cancel").disabled = false;
    await loadAccess();
    refresh();
  }
});

$("#unlock-sign-in").addEventListener("click", async () => {
  try {
    await supervisor("unlock", {});
    notice = "Sign-in unlocked. Other devices can try their password again.";
  } catch (error) {
    notice = error.message;
  }
  await loadAccess();
  refresh();
});

$("#sign-out").addEventListener("click", async () => {
  try {
    await supervisor("sign-out", {});
    window.location.assign("/sign-in");
  } catch (error) {
    notice = error.message;
    refresh();
  }
});

loadAccess();

poll();
