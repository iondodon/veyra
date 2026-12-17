"use strict";
// Veyra's chat page: the chat list, one chat at a time (long-polled from /api/events), the
// composer, settings and dialogs. A chat is shown as turns: your message, Veyra's work folded
// under "Worked for…", and Veyra's reply. Replies stream in while the model writes them.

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
const deleteDialog = $("#delete-dialog");
const serviceMenu = $("#service-menu");
const chatMenu = $("#chat-menu");

const SERVICES = {chatgpt: "ChatGPT subscription", claude: "Claude subscription", gemini_plan: "Gemini subscription",
  openai: "OpenAI API", anthropic: "Anthropic API", gemini_api: "Gemini API"};
const SHORT = {chatgpt: "ChatGPT", claude: "Claude", gemini_plan: "Gemini", openai: "OpenAI API",
  anthropic: "Anthropic API", gemini_api: "Gemini API"};
const SUBSCRIPTIONS = {chatgpt: "ChatGPT", claude: "Claude", gemini_plan: "Gemini"};
const COMMIT = /^[0-9a-f]{7,40}$/;
const APPROVAL_ANSWER = /^(?:\/approve|\/deny|approve(?: these commands)?|deny(?: these commands)?)[.!]?$/i;
const IMAGE_SIDE = 2048;    // Images are re-drawn at most this many pixels a side, which also drops their metadata.

let status = {ready: false, busy: false, approval_id: null, service: {}};
let connected = false;
let notice = "";
// Veyra's sign-in: whether a password is set, and until when sign-in is locked.
let access = {password_set: true, locked_until: null};
let stopping = false;       // A Stop request is on its way.
const saving = {message: false, password: false, key: false, code: false, search: false, chat: false, approve: false};
let searchSaves = 0;        // Web search switch saves, so status fetched before one can't flip it back.

// The chat on screen: its id, 0 for a new chat that hasn't started, null until the first answer
// (then the server's chat in use). The address keeps it, so a reload stays in the same chat.
const asked = Number(new URLSearchParams(window.location.search).get("chat"));
let viewing = Number.isInteger(asked) && asked > 0 ? asked : null;
let chat = null;            // {id, title, updated} of the chat on screen
let cursor = 0;
let entries = [];           // its visible entries, oldest first
let editable = new Set();   // its questions that can be edited or asked again
let loaded = false;         // its entries have been read once (entries already there never animate)
let generation = 0;         // changes with the chat on screen, so a late answer for another is dropped
let controller = new AbortController();
let chats = [];
let workingSince = null;
const folds = new Map();    // turn key -> open or closed, as the owner left it
let editing = null;         // {id, text}: a message being edited
let renaming = null;        // the id of a chat being renamed in the list
let menuChat = null;        // the chat whose menu is open
let attachments = [];       // images waiting in the composer: {type, data (a data: address)}

// Small helpers -----------------------------------------------------------------------------

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function button(className, label, onClick, text) {
  const node = element("button", className, text);
  node.type = "button";
  if (label) { node.setAttribute("aria-label", label); node.title = label; }
  if (onClick) node.addEventListener("click", onClick);
  return node;
}

function appendText(target, text) {
  // Veyra's own notes stay plain text; only http(s) addresses become links.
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

function sleep(ms) {
  return new Promise(resolve => window.setTimeout(resolve, ms));
}

function clock(seconds) {
  return Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0");
}

function duration(seconds) {
  if (seconds < 60) return Math.max(1, Math.round(seconds)) + "s";
  if (seconds < 3600) return Math.floor(seconds / 60) + "m " + Math.round(seconds % 60) + "s";
  return Math.floor(seconds / 3600) + "h " + Math.floor((seconds % 3600) / 60) + "m";
}

function workingHere() {
  return Boolean(connected && status.busy && viewing && status.working_chat === viewing);
}

function available() {
  return connected && status.ready && !status.busy && !saving.message && !saving.password && !saving.key;
}

function coarse() {
  return window.matchMedia("(pointer: coarse)").matches;
}

// Turns -----------------------------------------------------------------------------------
// A turn starts with your message; answers to a command request stay in the turn they belong to.

function turnsOf(list) {
  const turns = [];
  let turn = null;
  for (const entry of list) {
    const question = entry.role === "user" && !APPROVAL_ANSWER.test(String(entry.text || "").trim());
    if (question || !turn) {
      turn = {key: entry.id, question: question ? entry : null, items: []};
      turns.push(turn);
      if (question) continue;
    }
    turn.items.push(entry);
  }
  return turns;
}

function shape(turn, last) {
  // What a turn shows: everything flat, or Veyra's steps folded above its final reply.
  const live = last && workingHere();
  const waiting = turn.items.some(entry => entry.kind === "approval" && entry.approval_id === status.approval_id);
  const ran = turn.items.some(entry => entry.role === "tool");
  if (!ran) return {live, waiting, steps: null, rest: turn.items};
  if (waiting) {
    // The fold stays closed, so the request waiting for an answer shows below it, in view.
    const asking = turn.items.findIndex(entry => entry.kind === "approval" && entry.approval_id === status.approval_id);
    return {live, waiting, steps: asking > 0 ? turn.items.slice(0, asking) : null, rest: turn.items.slice(asking)};
  }
  let final = -1;
  if (!live && !waiting) {
    for (let index = turn.items.length - 1; index >= 0; index -= 1) {
      const entry = turn.items[index];
      if (entry.role === "tool" || entry.role === "user" || entry.kind === "approval") break;
      if (entry.role === "assistant" && (entry.kind === "message" || entry.kind === "error")) { final = index; break; }
    }
  }
  return {live, waiting, steps: final < 0 ? turn.items : turn.items.slice(0, final),
    rest: final < 0 ? [] : turn.items.slice(final)};
}

function signature(turn, last) {
  const {live, waiting} = shape(turn, last);
  const ids = turn.items.map(entry => entry.id).join(",");
  return [turn.key, ids, last, live, waiting, status.approval_id, editable.has(turn.key),
    editing && editing.id === turn.key].join("|");
}

function renderTurn(turn, last) {
  const section = element("section", "turn");
  section.dataset.key = turn.key;
  if (turn.question) section.append(question(turn.question, last));
  const {live, waiting, steps, rest} = shape(turn, last);
  if (steps) section.append(work(turn, steps, live, waiting, rest[0]));
  const finalReply = [...rest].reverse().find(entry => entry.role === "assistant" && entry.kind === "message");
  for (const entry of rest) {
    if (entry.role === "user" && answered(turn, entry)) continue;
    section.append(entryNode(entry, turn, {last, finalReply: entry === finalReply}));
  }
  // A question that failed or was stopped can be tried again, like a reply can be asked again.
  const ending = turn.items[turn.items.length - 1];
  if (last && !live && !waiting && turn.question && editable.has(turn.question.id) && ending
      && (ending.role === "system" || ending.kind === "error") && section.lastElementChild) {
    const actions = element("div", "actions keep");
    const retry = action("retry", "Try again", () => send(String(turn.question.text || ""), null, {replace: turn.question.id}));
    retry.dataset.needsIdle = "";
    actions.append(retry);
    section.lastElementChild.append(actions);
  }
  return section;
}

function answered(turn, answer) {
  // Whether this answer follows a command request in the same turn, which then shows it.
  const index = turn.items.indexOf(answer);
  return turn.items.slice(0, index).some(entry => entry.kind === "approval");
}

function work(turn, steps, live, waiting, final) {
  const box = element("div", "work");
  // Closed until the owner opens it, even while Veyra works: the head shows the clock and commands.
  const open = folds.has(turn.key) ? folds.get(turn.key) : false;
  const head = button("work-head");
  head.setAttribute("aria-expanded", String(open));
  if (waiting) {
    head.append(element("strong", "", "Waiting for your answer"));
  } else if (live) {
    head.append(element("span", "live"), element("strong", "", "Working"), clockNode());
  } else {
    const seconds = worked(turn, final);
    head.append(element("strong", "", seconds === null ? "Worked on this" : "Worked for " + duration(seconds)));
  }
  const commands = steps.filter(entry => entry.kind === "command").length;
  if (commands && !waiting) head.append(element("span", "", commands === 1 ? "Ran 1 command" : "Ran " + commands + " commands"));
  const list = element("div", "steps");
  list.hidden = !open;
  for (const entry of steps) {
    // Your answer to a command request shows in the request itself ("You ran them.").
    if (entry.role === "user" && answered(turn, entry)) continue;
    list.append(entryNode(entry, turn, {step: true}));
  }
  // Open, the head stays at the top while the steps scroll under it (chat.css): it closes from anywhere.
  const bar = element("div", "work-bar");
  bar.append(head);
  head.addEventListener("click", () => {
    const opening = head.getAttribute("aria-expanded") !== "true";
    // Closed from further down, the head stays where it was clicked, with the reply under it.
    const pinned = !opening && box.getBoundingClientRect().top < conversation.getBoundingClientRect().top;
    const was = head.getBoundingClientRect().top;
    folds.set(turn.key, opening);
    head.setAttribute("aria-expanded", String(opening));
    list.hidden = !opening;
    if (pinned) conversation.scrollTop += head.getBoundingClientRect().top - was;
    pinHeads();
  });
  box.append(bar, list);
  return box;
}

function pinHeads() {
  // An open fold's head held at the top, below where it sits, while its steps scroll under it gets an
  // edge (chat.css).
  const top = conversation.getBoundingClientRect().top;
  for (const bar of conversation.querySelectorAll(".work-bar")) {
    const open = bar.firstElementChild.getAttribute("aria-expanded") === "true";
    if (!open && !bar.classList.contains("pinned")) continue;
    const box = bar.getBoundingClientRect();
    bar.classList.toggle("pinned", open && box.top > bar.parentElement.getBoundingClientRect().top + 0.5 && box.bottom > top);
  }
}

function worked(turn, final) {
  // From your message to the reply, less the time a command request waited for your answer.
  const start = turn.question && Number(turn.question.at);
  const end = final && Number(final.at);
  if (!start || !end || end < start) return null;
  let waited = 0;
  turn.items.forEach((entry, index) => {
    if (entry.kind !== "approval" || entry.auto) return;  // Auto-approve waited for no one.
    const answer = turn.items.slice(index + 1).find(item => item.role === "user");
    if (answer && Number(answer.at) >= Number(entry.at)) waited += Number(answer.at) - Number(entry.at);
  });
  return Math.max(0, end - start - waited);
}

function clockNode() {
  const node = element("span", "");
  node.dataset.clock = "";
  node.textContent = workingSince ? clock(Math.max(0, Math.floor((Date.now() - workingSince) / 1000))) : "";
  return node;
}

// Messages ----------------------------------------------------------------------------------

function question(entry, last) {
  if (editing && editing.id === entry.id) return editor(entry, last);
  const article = element("article", "message user");
  article.dataset.id = entry.id;
  article.append(element("div", "label", "You"));
  if (Array.isArray(entry.images) && entry.images.length) {
    const images = element("div", "images");
    for (const image of entry.images) {
      if (!/^[0-9a-f]{16,64}$/.test(String(image && image.id))) continue;
      const img = element("img");
      img.src = "/api/images/" + image.id;
      img.alt = "Image you sent";
      img.loading = "lazy";
      images.append(img);
    }
    article.append(images);
  }
  const text = String(entry.text || "");
  if (text) article.append(element("div", "body", text));
  const actions = element("div", "actions");
  if (text) actions.append(copyAction(text));
  if (editable.has(entry.id)) {
    const edit = action("edit", "Edit", () => {
      editing = {id: entry.id, text};
      renderLog();
    });
    edit.dataset.needsIdle = "";
    actions.append(edit);
  }
  if (actions.childNodes.length) article.append(actions);
  return article;
}

function editor(entry, last) {
  const form = element("form", "editor");
  const area = element("textarea");
  area.value = editing.text;
  area.setAttribute("aria-label", "Edit your message");
  const note = element("p", "", last ? "Sending replaces Veyra’s reply." : "Sending replaces Veyra’s reply and everything after this message.");
  const cancel = button("", null, () => { editing = null; renderLog(); }, "Cancel");
  const save = element("button", "", "Send");
  save.type = "submit";
  const row = element("div", "row");
  row.append(cancel, save);
  form.append(area, note, row);
  const fit = () => { area.style.height = "auto"; area.style.height = area.scrollHeight + "px"; };
  area.addEventListener("input", () => { editing.text = area.value; save.disabled = !available() || !area.value.trim(); fit(); });
  area.addEventListener("keydown", event => {
    if (event.key === "Escape") { event.preventDefault(); cancel.click(); }
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing && !coarse()) { event.preventDefault(); form.requestSubmit(); }
  });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    const text = area.value.trim();
    // A question with images may be sent again without text.
    if ((!text && !(Array.isArray(entry.images) && entry.images.length)) || save.disabled) return;
    if (await send(text, null, {replace: entry.id})) editing = null;
    renderLog();
  });
  window.requestAnimationFrame(() => {
    fit();
    if (!form.contains(document.activeElement)) {
      area.focus({preventScroll: true});
      area.setSelectionRange(area.value.length, area.value.length);
    }
  });
  save.disabled = !available();
  return form;
}

function entryNode(entry, turn, {step = false, last = false, finalReply = false} = {}) {
  if (entry.role === "user") return answerNode(entry);
  if (entry.kind === "approval") return approvalNode(entry, turn);
  if (entry.role === "tool") return toolNode(entry);
  if (entry.kind === "update") return updateNode(entry);
  if (entry.kind === "error") return errorNode(entry);
  if (entry.role === "system") return noteNode(entry);
  const article = element("article", "message reply");
  article.dataset.kind = /^[a-z_]{1,32}$/.test(entry.kind || "") ? entry.kind : "message";
  article.append(element("div", "label", "Veyra"));
  const body = element("div", "body");
  const text = String(entry.text || "");
  const reply = entry.kind === "message" || !entry.kind;
  if (reply) {
    body.classList.add("md");
    body.append(window.VeyraMarkdown.render(text));
  } else {
    body.classList.add("plain");
    appendText(body, text);
  }
  article.append(body);
  if (entry.search && typeof entry.search === "object") article.append(searchSources(entry.search));
  if (entry.kind === "setup" || entry.kind === "key_request") setupActions(article, entry);
  if (entry.kind === "sign_in") signInActions(article);
  if (!step && reply && text) {
    const actions = element("div", "actions");
    actions.append(copyAction(text));
    if (finalReply && last && turn.question && editable.has(turn.question.id)) {
      const retry = action("retry", "Ask again", () => send(String(turn.question.text || ""), null, {replace: turn.question.id}));
      retry.dataset.needsIdle = "";
      actions.append(retry);
      actions.classList.add("keep");
    }
    article.append(actions);
  }
  return article;
}

function answerNode(entry) {
  const approved = /approve/i.test(String(entry.text || ""));
  const article = element("article", "message system answer");
  article.append(element("div", "body", approved ? "You approved the commands." : "You declined the commands."));
  return article;
}

function approvalCommands(entry) {
  if (Array.isArray(entry.commands)) return entry.commands.map(String);
  return String(entry.text || "").split("\n").filter(line => line.startsWith("$ ")).map(line => line.slice(2));
}

function approvalNode(entry, turn) {
  const commands = approvalCommands(entry);
  const count = commands.length === 1 ? "1 command" : commands.length + " commands";
  const pending = !entry.auto && Boolean(entry.approval_id) && entry.approval_id === status.approval_id;
  const article = element("article", "message approval" + (pending ? "" : " past"));
  article.dataset.kind = "approval";
  article.append(element("div", "label", (pending ? "Veyra wants to run " : "Veyra asked to run ") + count + " on this computer"));
  article.append(element("div", "body", commands.map(command => "$ " + command).join("\n")));
  if (pending) {
    const actions = element("div", "approval-actions");
    const run = element("button", "approve", commands.length === 1 ? "Run 1 command" : "Run " + commands.length + " commands");
    const skip = element("button", "", "Don’t run");
    for (const [node, answer] of [[run, "Approve these commands."], [skip, "Deny these commands."]]) {
      node.type = "button";
      node.dataset.approval = entry.approval_id;
      node.addEventListener("click", () => send(answer, entry.approval_id));
      actions.append(node);
    }
    article.append(actions);
  } else if (entry.auto) {
    article.append(element("p", "outcome", "Auto-approve ran them."));
  } else {
    const index = turn.items.indexOf(entry);
    const answer = turn.items.slice(index + 1).find(item => item.role === "user");
    article.append(element("p", "outcome", !answer ? "This request is no longer active."
      : /approve/i.test(String(answer.text || "")) ? "You ran them." : "You didn’t run them."));
  }
  return article;
}

function toolNode(entry) {
  const article = element("article", "message tool");
  article.dataset.kind = entry.kind === "command" ? "command" : "output";
  article.append(element("div", "label", entry.kind === "command" ? "Command" : "Output"));
  const body = element("div", "body");
  appendText(body, String(entry.text || ""));
  article.append(body);
  return article;
}

function updateNode(entry) {
  const article = element("article", "message reply");
  article.dataset.kind = "update";
  article.append(element("div", "label", COMMIT.test(entry.commit || "") ? "Veyra is now version " + entry.commit.slice(0, 7) : "Veyra has a new version"));
  if (entry.title) article.append(element("p", "milestone-title", entry.title));
  const body = element("div", "body");
  appendText(body, String(entry.text || ""));
  article.append(body, releaseLinks(entry.links));
  if (loaded) article.classList.add("arrived");
  return article;
}

function errorNode(entry) {
  const article = element("article", "message error");
  article.dataset.kind = "error";
  article.append(element("div", "label", "Veyra ran into a problem"));
  const body = element("div", "body");
  appendText(body, String(entry.text || ""));
  article.append(body);
  return article;
}

function noteNode(entry) {
  const article = element("article", "message system");
  article.dataset.kind = /^[a-z_]{1,32}$/.test(entry.kind || "") ? entry.kind : "message";
  const body = element("div", "body");
  appendText(body, String(entry.text || ""));
  article.append(body);
  return article;
}

function action(kind, label, onClick) {
  const node = button("act", label, onClick);
  node.dataset.act = kind;
  return node;
}

function copyAction(text) {
  const node = action("copy", "Copy", () => {
    window.VeyraMarkdown.copy(text).then(() => flashAction(node, "Copied"), () => flashAction(node, "Couldn’t copy"));
  });
  return node;
}

function flashAction(node, label) {
  node.classList.add("done");
  node.title = label;
  node.setAttribute("aria-label", label);
  window.clearTimeout(node.flashTimer);
  node.flashTimer = window.setTimeout(() => {
    node.classList.remove("done");
    node.title = "Copy";
    node.setAttribute("aria-label", "Copy");
  }, 1600);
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
    .filter(query => typeof query === "string" && query.trim());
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

function signInLink() {
  const link = element("a");
  link.dataset.signinLink = "";
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  link.hidden = true;
  return link;
}

function setupActions(article, entry) {
  const actions = element("div", "setup-actions");
  if (entry.kind === "setup") {
    actions.append(signInLink());
    for (const [service, name] of Object.entries(SUBSCRIPTIONS)) {
      const node = button("", null, () => send(node.dataset.message), "Continue with " + name);
      node.dataset.subscription = service;
      actions.append(node);
    }
  }
  actions.append(button("", null, () => openApiKeys(entry.provider), "Private API key form"));
  article.append(actions);
  if (entry.kind === "setup") {
    const help = element("p", "setup-help");
    help.dataset.signinHelp = "";
    article.append(help);
  }
}

// A sign-in that ends with a code: the link opens on any device, and the code its page shows
// comes back through this form. Only the newest form is shown while that sign-in waits.
let codeForms = 0;
let codeTyped = "";     // A turn can be drawn again; what was typed in its code box stays.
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
  field.value = codeTyped;
  const submit = element("button", "", "Finish sign-in");
  submit.type = "submit";
  const row = element("div", "code-row");
  row.append(field, submit);
  const problem = element("p", "code-problem");
  problem.setAttribute("role", "alert");
  problem.hidden = true;
  field.addEventListener("input", () => { codeTyped = field.value; problem.hidden = true; refresh(); });
  form.addEventListener("submit", event => { event.preventDefault(); sendSignInCode(form); });
  form.append(label, row, problem);
  article.append(form);
}

// Drawing the chat --------------------------------------------------------------------------

const shown = new Map();    // turn key -> {node, signature}
const live = element("article", "message reply writing");
live.append(element("div", "label", "Veyra"), element("div", "body md"));
let liveText = null;
const pending = element("article", "message pending");

function renderLog() {
  const follow = following && !touching;
  const turns = turnsOf(entries);
  const keep = new Set();
  let previous = null;
  turns.forEach((turn, index) => {
    const last = index === turns.length - 1;
    const mark = signature(turn, last);
    let item = shown.get(turn.key);
    if (!item || item.signature !== mark) {
      const node = renderTurn(turn, last);
      if (item) item.node.replaceWith(node);
      item = {node, signature: mark};
      shown.set(turn.key, item);
    }
    keep.add(turn.key);
    const expected = previous ? previous.nextSibling : log.firstChild;
    if (expected !== item.node) log.insertBefore(item.node, expected);
    previous = item.node;
  });
  for (const [key, item] of shown) {
    if (!keep.has(key)) { item.node.remove(); shown.delete(key); }
  }
  renderLive(turns);
  $("#welcome").hidden = viewing === null || !(viewing === 0 || (loaded && !entries.length));
  if (follow) scrollToLatest();
  pinHeads();
  showJump();
  refresh();
}

function renderLive(turns) {
  // While Veyra works in this chat: the reply as it is written, or a clock until it starts.
  const turn = turns.length ? shown.get(turns[turns.length - 1].key) : null;
  const here = Boolean(workingHere() && turn);
  const draft = here && status.draft && status.draft.chat === viewing ? String(status.draft.text || "") : "";
  if (draft) {
    if (liveText !== draft) {
      const body = live.lastChild;
      body.replaceChildren(window.VeyraMarkdown.render(draft));
      // The caret sits at the end of the text so far, inside its paragraph, item or cell.
      let target = body;
      while (target.lastChild && target.lastChild.nodeType === Node.ELEMENT_NODE && !/^(BR|HR|IMG)$/.test(target.lastChild.tagName)) {
        target = target.lastChild;
      }
      target.append(element("span", "caret"));
      liveText = draft;
    }
    if (turn.node.lastChild !== live) turn.node.append(live);
  } else {
    live.remove();
    liveText = null;
  }
  if (here && !draft && !turn.node.querySelector(".work")) {
    if (!pending.firstChild) pending.append("Working ", clockNode());
    if (turn.node.lastChild !== pending) turn.node.append(pending);
  } else {
    pending.remove();
    pending.replaceChildren();
  }
}

function tick() {
  if (!status.busy || !workingSince) return;
  const text = clock(Math.max(0, Math.floor((Date.now() - workingSince) / 1000)));
  $$("[data-clock]").forEach(node => { if (node.textContent !== text) node.textContent = text; });
}
window.setInterval(tick, 1000);

function showTitle() {
  const title = viewing === 0 ? "New chat" : chat ? chat.title || "New chat" : "";
  $("#chat-title").textContent = viewing === null ? "" : title;
  document.title = viewing && title ? title + " – Veyra" : "Veyra";
  $("#new-chat").setAttribute("aria-current", String(viewing === 0));
}

// The chat list -----------------------------------------------------------------------------

let chatsTimer = null;
function scheduleChats(delay = 700) {
  if (chatsTimer !== null) return;
  chatsTimer = window.setTimeout(() => { chatsTimer = null; loadChats(); }, delay);
}

async function loadChats() {
  try {
    const response = await fetch("/api/chats", {cache: "no-store"});
    if (!response.ok) return;
    const data = await response.json();
    chats = Array.isArray(data.chats) ? data.chats : [];
    const found = chats.find(item => item.id === viewing);
    if (found) chat = {...(chat || {}), ...found};
    renderChats();
    showTitle();
  } catch {
    // The next change asks again.
  }
}

function group(updated) {
  const day = new Date(updated * 1000);
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const days = Math.round((today - new Date(day.getFullYear(), day.getMonth(), day.getDate())) / 86400000);
  return days <= 0 ? "Today" : days === 1 ? "Yesterday" : days < 7 ? "Previous 7 days" : "Older";
}

function renderChats() {
  const list = $("#chat-list");
  if (renaming !== null && list.querySelector(".chat-rename")) return;  // Don't redraw under the owner's typing.
  const focused = list.contains(document.activeElement) ? document.activeElement.dataset.focusKey : null;
  list.replaceChildren();
  if (!chats.length) {
    list.append(element("p", "no-chats", "Your chats appear here."));
    return;
  }
  let heading = null;
  let ul = null;
  for (const item of chats) {
    const name = group(item.updated);
    if (name !== heading) {
      heading = name;
      list.append(element("h2", "", name));
      ul = element("ul");
      list.append(ul);
    }
    const li = element("li", "chat-item");
    li.setAttribute("aria-current", String(item.id === viewing));
    if (renaming === item.id) {
      li.append(renameField(item));
      ul.append(li);
      continue;
    }
    const open = button("chat-open", null, () => openChat(item.id));
    open.dataset.focusKey = "open-" + item.id;
    open.append(element("span", "", item.title));
    open.title = item.title;
    if (item.id === status.approval_chat && status.approval_id) {
      open.dataset.state = "approval";
      open.setAttribute("aria-description", "A command request waits");
    } else if (status.busy && item.id === status.working_chat) {
      open.dataset.state = "working";
      open.setAttribute("aria-description", "Veyra is working");
    }
    const more = button("chat-more", "More for “" + item.title + "”", event => openChatMenu(item, event.currentTarget));
    more.dataset.focusKey = "more-" + item.id;
    more.setAttribute("aria-haspopup", "menu");
    more.setAttribute("aria-expanded", String(menuChat === item.id && !chatMenu.hidden));
    li.append(open, more);
    ul.append(li);
  }
  if (focused) list.querySelector(`[data-focus-key="${focused}"]`)?.focus({preventScroll: true});
}

function renameField(item) {
  const field = element("input", "chat-rename");
  field.value = item.title;
  field.maxLength = 200;
  field.setAttribute("aria-label", "Chat name");
  let done = false;
  const finish = save => {
    if (done) return;
    done = true;
    renaming = null;
    const title = field.value.trim();
    if (save && title && title !== item.title) renameChat(item.id, title);
    else renderChats();
  };
  field.addEventListener("keydown", event => {
    if (event.key === "Enter") { event.preventDefault(); finish(true); }
    if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); finish(false); }
  });
  field.addEventListener("blur", () => finish(true));
  window.requestAnimationFrame(() => { field.focus(); field.select(); });
  return field;
}

function openChat(id) {
  closeSidebar();
  if (id === viewing) return;
  generation += 1;
  viewing = id;
  chat = id ? chats.find(item => item.id === id) || null : null;
  cursor = 0;
  entries = [];
  editable = new Set();
  loaded = false;
  editing = null;
  folds.clear();
  shown.clear();
  log.replaceChildren();
  following = true;
  window.history.replaceState(null, "", id ? "/?chat=" + id : "/");
  controller.abort();
  controller = new AbortController();
  renderChats();
  renderLog();
  if (!coarse()) input.focus({preventScroll: true});
}

function adopt(id) {
  // A new chat just started on the server: keep showing it, now under its id.
  if (viewing === id) return;
  generation += 1;
  viewing = id;
  chat = {id, title: "", updated: Date.now() / 1000};
  cursor = 0;
  entries = [];
  loaded = false;
  window.history.replaceState(null, "", "/?chat=" + id);
  controller.abort();
  controller = new AbortController();
  showTitle();
}

async function chatRequest(path, payload) {
  const response = await fetch("/api/chats/" + path, {method: "POST", headers: headers(true), body: JSON.stringify(payload)});
  const result = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(result.error || "Veyra couldn’t do that. Try again.");
  return result;
}

async function renameChat(id, title) {
  try {
    await chatRequest("rename", {chat: id, title});
  } catch (error) {
    notice = error.message;
    refresh();
  }
  await loadChats();
}

function openChatMenu(item, anchor) {
  if (menuChat === item.id && !chatMenu.hidden) return closePopovers();
  closePopovers(false);
  menuChat = item.id;
  chatMenu.hidden = false;
  anchor.setAttribute("aria-expanded", "true");
  popoverAnchor = anchor;
  const box = anchor.getBoundingClientRect();
  chatMenu.style.top = Math.min(box.bottom + 4, window.innerHeight - chatMenu.offsetHeight - 8) + "px";
  chatMenu.style.left = Math.max(8, Math.min(box.right - chatMenu.offsetWidth, window.innerWidth - chatMenu.offsetWidth - 8)) + "px";
  chatMenu.querySelector("button").focus();
}

chatMenu.addEventListener("click", event => {
  const choice = event.target.closest("[data-chat-action]");
  if (!choice) return;
  const item = chats.find(entry => entry.id === menuChat);
  closePopovers(false);
  if (!item) return;
  if (choice.dataset.chatAction === "rename") {
    renaming = item.id;
    renderChats();
  } else {
    confirmDelete(item);
  }
});

let deleting = null;
const deleted = new Set();  // chats deleted here: no notice when their page hears they're gone
function confirmDelete(item) {
  deleting = item;
  $("#delete-title").textContent = "Delete “" + item.title + "”?";
  $("#delete-status").textContent = "";
  $("#delete-confirm").disabled = false;
  deleteDialog.showModal();
}
$("#delete-cancel").addEventListener("click", () => deleteDialog.close());
$("#delete-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (!deleting || saving.chat) return;
  saving.chat = true;
  $("#delete-confirm").disabled = true;
  try {
    deleted.add(deleting.id);
    await chatRequest("delete", {chat: deleting.id});
    const gone = deleting.id;
    deleteDialog.close();
    if (viewing === gone) openChat(0);
    await loadChats();
  } catch (error) {
    $("#delete-status").textContent = error.message;
    $("#delete-confirm").disabled = false;
  } finally {
    saving.chat = false;
  }
});
deleteDialog.addEventListener("close", () => { deleting = null; });

// Popovers: the service picker and a chat's menu --------------------------------------------

let popoverAnchor = null;
function closePopovers(restore = true) {
  const anchor = popoverAnchor;
  serviceMenu.hidden = true;
  chatMenu.hidden = true;
  $("#service-button").setAttribute("aria-expanded", "false");
  $$(".chat-more[aria-expanded=true]").forEach(node => node.setAttribute("aria-expanded", "false"));
  menuChat = null;
  popoverAnchor = null;
  if (restore && anchor && anchor.isConnected) anchor.focus({preventScroll: true});
}

function openServiceMenu() {
  if (!serviceMenu.hidden) return closePopovers();
  closePopovers(false);
  serviceMenu.hidden = false;
  const anchor = $("#service-button");
  anchor.setAttribute("aria-expanded", "true");
  popoverAnchor = anchor;
  refresh();
  loadModels();
  placeServiceMenu();
  (serviceMenu.querySelector("[aria-checked=true]:not(:disabled)") || serviceMenu.querySelector("button:not(:disabled)"))?.focus();
}

function placeServiceMenu() {
  const box = $("#service-button").getBoundingClientRect();
  serviceMenu.style.left = Math.max(8, Math.min(box.left, window.innerWidth - serviceMenu.offsetWidth - 8)) + "px";
  serviceMenu.style.top = Math.max(8, box.top - serviceMenu.offsetHeight - 8) + "px";
}
$("#service-button").addEventListener("click", openServiceMenu);

// The models of the service in use, listed under the services. Asked each time the picker
// opens, since an API's list can change.
let modelsAsked = 0;
async function loadModels() {
  const box = $("#model-choices");
  const service = status.service || {};
  if (!service.connected) {
    box.hidden = true;
    return;
  }
  const mine = ++modelsAsked;
  box.hidden = false;
  box.replaceChildren(element("p", "popover-title", "Model"), element("p", "popover-note", "Loading the models…"));
  let data;
  try {
    const response = await fetch("/api/models", {cache: "no-store"});
    data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "Veyra couldn’t list the models.");
  } catch (error) {
    if (mine === modelsAsked) box.lastChild.textContent = error.message;
    return;
  }
  if (mine !== modelsAsked || serviceMenu.hidden) return;
  const models = Array.isArray(data.models) ? data.models.filter(model => typeof model === "string") : [];
  box.replaceChildren(element("p", "popover-title", "Model"));
  if (!models.length) {
    box.append(element("p", "popover-note", (SHORT[data.provider] || "This service") + " uses " + (data.model || "its own model") + ". It doesn’t list others to choose from."));
    return;
  }
  const current = models.find(model => model === data.chosen)
    || models.find(model => model === data.model) || models.find(model => String(data.model || "").includes(model));
  for (const model of models) {
    const choice = button("", null, () => chooseModel(model), model);
    choice.setAttribute("role", "menuitemradio");
    choice.setAttribute("aria-checked", String(model === current));
    choice.dataset.needsIdle = "";
    choice.disabled = !available();
    box.append(choice);
  }
  box.append(element("p", "popover-note", "Changing the model starts it fresh in the open chat."));
  placeServiceMenu();
}

async function chooseModel(model) {
  if (!available()) return;
  saving.message = true;
  notice = "";
  refresh();
  try {
    const response = await fetch("/api/model", {method: "POST", headers: headers(true), body: JSON.stringify({model})});
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.error || "Veyra couldn’t change the model.");
    status.service = {...status.service, model: result.model};
    closePopovers();
  } catch (error) {
    notice = error.message;
  } finally {
    saving.message = false;
    refresh();
  }
}

for (const menu of [serviceMenu, chatMenu]) {
  menu.addEventListener("keydown", event => {
    const items = [...menu.querySelectorAll("button")].filter(node => !node.disabled && !node.hidden);
    const index = items.indexOf(document.activeElement);
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const step = event.key === "ArrowDown" ? 1 : -1;
      items[(index + step + items.length) % items.length]?.focus();
    } else if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      closePopovers();
    } else if (event.key === "Tab") {
      closePopovers(false);
    }
  });
}
document.addEventListener("pointerdown", event => {
  if (serviceMenu.hidden && chatMenu.hidden) return;
  if (event.target.closest(".popover, #service-button, .chat-more")) return;
  closePopovers(false);
});
window.addEventListener("resize", () => closePopovers(false));
$("#chat-list").addEventListener("scroll", () => { if (!chatMenu.hidden) closePopovers(false); }, {passive: true});

// The chat list on narrow screens -----------------------------------------------------------

function openSidebar() {
  document.body.classList.add("sidebar-open");
  $("#scrim").hidden = false;
  $("#open-sidebar").setAttribute("aria-expanded", "true");
  $("#new-chat").focus({preventScroll: true});
}
function closeSidebar() {
  if (!document.body.classList.contains("sidebar-open")) return;
  document.body.classList.remove("sidebar-open");
  $("#scrim").hidden = true;
  $("#open-sidebar").setAttribute("aria-expanded", "false");
}
$("#open-sidebar").addEventListener("click", openSidebar);
$("#close-sidebar").addEventListener("click", () => { closeSidebar(); $("#open-sidebar").focus(); });
$("#scrim").addEventListener("click", closeSidebar);
$("#new-chat").addEventListener("click", () => openChat(0));
$("#new-chat-top").addEventListener("click", () => openChat(0));
document.addEventListener("keydown", event => {
  if (event.key !== "Escape" || event.defaultPrevented) return;
  if (settings.open) closeSettings();
  else if (document.body.classList.contains("sidebar-open")) { closeSidebar(); $("#open-sidebar").focus(); }
});

// Following the newest entry ------------------------------------------------------------

let following = true;
let touching = false;
let touchTimer;
let conversationHeight = conversation.clientHeight;

function scrollToLatest() {
  following = true;
  conversation.scrollTop = conversation.scrollHeight;
  showJump();
}

function showJump() {
  const far = conversation.scrollHeight - conversation.clientHeight - conversation.scrollTop > 160;
  $("#jump").hidden = following || !far;
}

conversation.addEventListener("scroll", () => {
  pinHeads();
  // A keyboard or composer resize changes the scroll range, not the reader's intent.
  if (conversation.clientHeight !== conversationHeight) return;
  following = conversation.scrollHeight - conversation.clientHeight - conversation.scrollTop <= 32;
  showJump();
}, {passive: true});
conversation.addEventListener("touchstart", () => { window.clearTimeout(touchTimer); touching = true; }, {passive: true});
for (const type of ["touchend", "touchcancel"]) {
  conversation.addEventListener(type, () => { touchTimer = window.setTimeout(() => { touching = false; }, 250); }, {passive: true});
}
$("#jump").addEventListener("click", () => {
  const smooth = !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  conversation.scrollTo({top: conversation.scrollHeight, behavior: smooth ? "smooth" : "auto"});
  following = true;
  $("#jump").hidden = true;
});

// Phones: size the chat to the visible viewport, so the composer stays above the keyboard.
let viewportFrame = null;
let restingHeight = window.innerHeight;
function syncViewport() {
  viewportFrame = null;
  const viewport = window.visualViewport;
  if (viewport && Math.abs(viewport.scale - 1) > .01) return;  // Let pinch zoom magnify without reflow.
  const height = viewport ? viewport.height : window.innerHeight;
  const typing = document.activeElement?.matches("input, textarea, select, [contenteditable='true']");
  if (!typing && !document.body.classList.contains("keyboard-open")) restingHeight = height;
  document.body.classList.toggle("keyboard-open", Boolean(typing && restingHeight - height > 120));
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
new ResizeObserver(() => {
  conversationHeight = conversation.clientHeight;
  if (following && !touching) scrollToLatest();
}).observe(conversation);
syncViewport();

// Status and controls -------------------------------------------------------------------

window.VeyraUpdates.configure({poll: false, canReload: () =>
  !settings.open && !input.value && !attachments.length && !editing && renaming === null
  && !saving.message && !saving.password && !saving.key && !saving.code && !saving.search && !saving.chat
  && ![...$$("[data-code-form] input")].some(field => field.value)});
window.addEventListener("veyra:update", refresh);

function serviceLine() {
  const service = status.service || {};
  if (!SERVICES[service.provider]) return "No service chosen yet";
  return SERVICES[service.provider] + (service.model ? ", " + service.model : ", waiting for sign-in");
}

function chatName(id) {
  const found = chats.find(item => item.id === id);
  return found ? "“" + found.title + "”" : "another chat";
}

function activityLine() {
  if (window.VeyraUpdates.pending) return "An update is ready. Finish your draft or close settings to load it automatically.";
  if (notice) return notice;
  if (!connected) return "Reconnecting to Veyra…";
  if (!status.ready) return "Veyra is starting…";
  if (status.busy && (stopping || status.stopping)) return "Stopping…";
  if (status.busy && status.working_chat && status.working_chat !== viewing) {
    return "Veyra is working in " + chatName(status.working_chat) + ". You can write here when it finishes.";
  }
  if (status.approval_id && status.approval_chat && status.approval_chat !== viewing) {
    return "A command request waits in " + chatName(status.approval_chat) + ". Answer it there first.";
  }
  return "";
}

function refresh() {
  const open = available();
  const service = status.service || {};
  const working = connected && status.ready && status.busy;
  if (!status.busy) stopping = false;
  const stopHere = working && (status.working_chat === viewing || !status.working_chat);
  sendButton.hidden = stopHere;
  stopButton.hidden = !stopHere;
  stopButton.disabled = stopping || Boolean(status.stopping);
  sendButton.disabled = !open || (!input.value.trim() && !attachments.length);
  $$("[data-message], [data-starter], [data-subscription-start], [data-needs-idle]").forEach(node => { node.disabled = !open; });
  $$("[data-approval]").forEach(node => { node.disabled = !open || node.dataset.approval !== status.approval_id; });
  $$(".editor").forEach(form => {
    form.querySelector("[type=submit]").disabled = !open || !form.querySelector("textarea").value.trim();
  });
  $("#activity").textContent = activityLine();
  const online = connected && status.ready;
  $("#connection").textContent = online ? "Connected" : connected ? "Starting" : "Reconnecting";
  $("#connection").classList.toggle("online", online);
  $("#settings-status").textContent = serviceLine();
  $("#service-name").textContent = SHORT[service.provider] || "Choose a service";
  $("#service-model").textContent = SHORT[service.provider] ? (service.model || "waiting for sign-in") : "";
  $("#version").textContent = COMMIT.test(status.commit || "") ? "Version " + status.commit.slice(0, 7) : "";
  $$("[data-provider]").forEach(node => {
    const active = node.dataset.provider === service.provider;
    node.classList.toggle("active", active);
    if (node.getAttribute("role") === "menuitemradio") node.setAttribute("aria-checked", String(active));
    else if (active) node.setAttribute("aria-current", "true"); else node.removeAttribute("aria-current");
  });
  const ready = Boolean(service.connected);
  $("#starters").hidden = !ready;
  $("#choose-service").hidden = ready || !status.ready;
  const blind = service.connected && service.images === false;
  $("#attach").disabled = !connected || blind;
  $("#attach").title = blind ? (SHORT[service.provider] || "This service") + " can’t read images" : "Add images";
  $$("[data-theme-choice]").forEach(node => node.setAttribute("aria-checked", String(node.dataset.themeChoice === window.VeyraTheme.get())));
  signInControls(open, service);
  searchControls(service);
  approveControls(service);
  showTitle();
}

function signInControls(open, service) {
  const waiting = service.provider in SUBSCRIPTIONS && !service.connected;
  // Every subscription sign-in ends with a paste: a code the service's page shows, or for
  // ChatGPT the address of its last page, which only loads on the computer running Veyra.
  const pasting = Boolean(waiting && service.pastes);
  const address = service.pastes === "address";
  const linkReady = Boolean(waiting && service.sign_in_url);
  $$("[data-signin-link]").forEach(link => {
    link.hidden = !linkReady;
    link.textContent = "Continue with " + (SUBSCRIPTIONS[service.provider] || "ChatGPT");
    if (linkReady) link.href = service.sign_in_url; else link.removeAttribute("href");
  });
  $$("[data-subscription]").forEach(node => {
    const name = SUBSCRIPTIONS[node.dataset.subscription];
    const signing = waiting && node.dataset.subscription === service.provider;
    node.hidden = signing && linkReady;
    node.textContent = "Continue with " + name;
    node.dataset.message = signing ? "Sign in with " + name + "." : "Use my " + name + " subscription.";
    node.disabled = !open;
  });
  $$("[data-signin-help]").forEach(help => {
    help.hidden = !waiting;
    help.textContent = address
      ? "Sign in in any browser, on any device. On the computer running Veyra it then finishes on its own; "
        + "anywhere else the last page won’t load, so paste its address here."
      : "Sign in in any browser, on any device. " + (service.code_shown_by || "The sign-in page")
        + " then shows a code to paste here.";
  });
  // Only the newest sign-in entry waits, like its code box below.
  const preparing = pasting && !linkReady;
  const waits = [...$$("[data-signin-wait]")];
  waits.forEach((node, index) => {
    node.hidden = !(preparing && index === waits.length - 1);
    node.textContent = "Continue with " + (SUBSCRIPTIONS[service.provider] || "sign-in");
  });
  const steps = [...$$("[data-signin-step]")];
  steps.forEach((step, index) => {
    const visible = preparing && index === steps.length - 1;
    step.hidden = !visible;
    if (visible) step.textContent = service.sign_in_step || "Preparing sign-in…";
  });
  const forms = [...$$("[data-code-form]")];
  forms.forEach((form, index) => {
    const visible = Boolean(linkReady && pasting && index === forms.length - 1);
    if (form.hidden === visible) form.hidden = !visible;
    form.querySelector("label").textContent = address ? "Address of the page that didn’t load"
      : "Sign-in code from " + (service.code_shown_by || "the sign-in page");
    form.elements.code.placeholder = address ? "http://127.0.0.1:…/auth/callback?code=…" : "Paste the code here";
    form.querySelector("button").disabled = saving.code || !form.elements.code.value.trim();
    form.elements.code.readOnly = saving.code;
  });
}

function searchControls(service) {
  const searching = service.web_search !== false;
  // While it saves it ignores presses but keeps focus. Like /search, it waits while Veyra works
  // or a command request waits for an answer, and says why.
  const wait = !connected || !status.ready ? ""
    : status.busy ? "Veyra is working. You can change this when it finishes."
    : status.approval_id ? "Answer the command request first, then change this." : "";
  $$("[data-web-search]").forEach(node => {
    node.setAttribute("aria-checked", String(searching));
    node.querySelector("small").textContent = wait && node.closest(".popover") ? "Wait until Veyra finishes" : searching ? "On" : "Off";
    node.setAttribute("aria-disabled", String(saving.search));
    node.disabled = !connected || !status.ready || Boolean(wait);
  });
  $("#web-search-wait").textContent = wait;
  $("#web-search-wait").hidden = !wait;
}

function approveControls(service) {
  // Resin, like a command request: on means commands run without asking. It can change any time.
  const on = service.auto_approve === true;
  const switchNode = $("#auto-approve");
  switchNode.setAttribute("aria-checked", String(on));
  switchNode.querySelector("small").textContent = on ? "On" : "Off";
  switchNode.setAttribute("aria-disabled", String(saving.approve));
  switchNode.disabled = !connected || !status.ready;
  $("#auto-approve-on").hidden = !on;
  $("#auto-approve-off").disabled = saving.approve || !connected;
}

// Talking to the server -----------------------------------------------------------------

function headers(json = false) {
  return json ? {"Content-Type": "application/json"} : {};
}

let waitNext = false;   // After the first answer for a chat, ask the server to wait for news.
async function load() {
  const mine = generation;
  const signal = controller.signal;
  let more = true;
  let wait = waitNext;
  while (more) {
    const saves = searchSaves;
    const query = new URLSearchParams({after: String(cursor)});
    if (viewing !== null) query.set("chat", String(viewing));
    if (wait && Number.isInteger(status.version)) query.set("seen", String(status.version));
    wait = false;
    const response = await fetch("/api/events?" + query, {cache: "no-store", headers: headers(), signal});
    if (response.status === 401) {
      // This device's session ended (signed out, or the password changed elsewhere).
      window.location.assign("/sign-in");
      return;
    }
    if (mine !== generation) return;
    if (response.status === 404) {
      // The chat was deleted, here or on another device.
      notice = viewing && !deleted.has(viewing) ? "That chat no longer exists." : "";
      openChat(0);
      return;
    }
    if (!response.ok) throw new Error("Veyra is unavailable");
    const data = await response.json();
    if (mine !== generation) return;
    if (window.VeyraUpdates.check(data.status)) return;
    if (viewing === null) {
      viewing = data.chat ? data.chat.id : 0;
      if (viewing) window.history.replaceState(null, "", "/?chat=" + viewing);
    }
    if (data.chat) chat = data.chat;
    const before = entries.length;
    for (const event of data.events) {
      if (event.kind === "rewind") {
        entries = entries.filter(entry => entry.id < event.start);
        if (editing && editing.id >= event.start) editing = null;
      } else {
        entries.push(event);
      }
    }
    if (data.events.length || before !== entries.length) scheduleChats();
    cursor = data.cursor;
    editable = new Set(Array.isArray(data.editable) ? data.editable : []);
    if (saves !== searchSaves || saving.search) {
      // Fetched before the switch saved: keep what the switch saved.
      data.status.service = {...data.status.service, web_search: (status.service || {}).web_search};
    }
    const was = status;
    status = data.status;
    if (status.busy && Number.isFinite(status.working_seconds)) workingSince = Date.now() - status.working_seconds * 1000;
    if (!status.busy) workingSince = null;
    if (was.working_chat !== status.working_chat || was.busy !== status.busy || was.approval_id !== status.approval_id) scheduleChats(0);
    more = data.has_more;
  }
  connected = true;
  loaded = true;
  waitNext = true;
}

async function poll() {
  for (;;) {
    if (saving.password) { await sleep(500); continue; }
    const started = Date.now();
    try {
      await load();
    } catch (error) {
      if (error && error.name === "AbortError") { waitNext = false; continue; }  // Another chat opened.
      connected = false;
      waitNext = false;
      refresh();
      await sleep(1500);
      continue;
    }
    renderChats();
    renderLog();
    // While a reply streams, news comes many times a second; leave the server a moment.
    const spent = Date.now() - started;
    if (spent < 150) await sleep(150 - spent);
  }
}

async function send(text, approvalId = null, extra = {}) {
  if (!available()) return false;
  saving.message = true;
  notice = "";
  refresh();
  try {
    const payload = {text, approval_id: approvalId, ...extra};
    if (viewing !== null) payload.chat = viewing || null;
    const response = await fetch("/api/messages", {method: "POST", headers: headers(true), body: JSON.stringify(payload)});
    const result = await response.json().catch(() => ({}));
    if (result.open_api_keys) {
      clearDraft();
      openApiKeys();
    }
    if (!response.ok) throw new Error(result.error || "Could not send your message.");
    status = {...status, busy: true, working_chat: result.chat};
    workingSince = Date.now();
    if (Number.isInteger(result.chat)) adopt(result.chat);
    settings.open = false;
    closePopovers(false);
    scheduleChats(0);
    scrollToLatest();
    return true;
  } catch (error) {
    notice = error.message;
    return false;
  } finally {
    saving.message = false;
    refresh();
  }
}

async function sendSignInCode(form) {
  // The code or address finishes the sign-in waiting for it and never enters the chat log.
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
    if (!response.ok) throw new Error(result.error || "Could not finish sign-in.");
    field.value = "";
    codeTyped = "";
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
  attachments = [];
  showAttachments();
}

// The composer --------------------------------------------------------------------------

$("#composer").addEventListener("submit", async event => {
  event.preventDefault();
  const text = input.value.trim();
  const images = attachments.slice();
  if (!text && !images.length) return;
  const answersApproval = APPROVAL_ANSWER.test(text);
  const extra = images.length ? {images: images.map(image => ({type: image.type, data: image.data.split(",", 2)[1]}))} : {};
  if (await send(text, answersApproval ? status.approval_id : null, extra)) {
    if (input.value.trim() === text) clearDraft();
  }
  input.focus({preventScroll: true});
});
input.addEventListener("keydown", event => {
  // On phones Enter adds a line, as in other chat apps; the send button sends.
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && !coarse()) {
    event.preventDefault();
    if (!sendButton.disabled) $("#composer").requestSubmit();
  }
});
input.addEventListener("input", () => {
  input.style.height = "auto";
  input.style.height = input.scrollHeight + "px";
  refresh();
});
$$("[data-message]").forEach(node => node.addEventListener("click", () => send(node.dataset.message)));
$$("[data-starter]").forEach(node => node.addEventListener("click", () => send(node.textContent.trim())));
$$("[data-subscription-start]").forEach(node => node.addEventListener("click", () =>
  send("Use my " + SUBSCRIPTIONS[node.dataset.subscriptionStart] + " subscription.")));
stopButton.addEventListener("click", stopRequest);

// Images: the + button, dropped files and pasted images. Each is drawn again at most
// IMAGE_SIDE pixels a side, which keeps it within every service's limits and drops its metadata.
$("#attach").addEventListener("click", () => $("#files").click());
$("#files").addEventListener("change", () => { addImages($("#files").files); $("#files").value = ""; });
input.addEventListener("paste", event => {
  const files = [...(event.clipboardData?.files || [])].filter(file => file.type.startsWith("image/"));
  if (files.length) { event.preventDefault(); addImages(files); }
});
const composer = $("#composer");
const main = $("#main");
let dragDepth = 0;
const carriesFiles = event => [...(event.dataTransfer?.types || [])].includes("Files");
main.addEventListener("dragenter", event => {
  if (!carriesFiles(event)) return;
  dragDepth += 1;
  composer.classList.add("dropping");
});
main.addEventListener("dragleave", event => {
  if (!carriesFiles(event)) return;
  dragDepth = Math.max(0, dragDepth - 1);
  if (!dragDepth) composer.classList.remove("dropping");
});
main.addEventListener("dragover", event => { if (carriesFiles(event)) event.preventDefault(); });
main.addEventListener("drop", event => {
  if (!event.dataTransfer?.files?.length) return;
  event.preventDefault();
  dragDepth = 0;
  composer.classList.remove("dropping");
  addImages(event.dataTransfer.files);
});

async function addImages(files) {
  if ($("#attach").disabled) {
    notice = $("#attach").title + ".";
    refresh();
    return;
  }
  for (const file of [...files]) {
    if (!file.type.startsWith("image/")) {
      notice = "Only images can be added.";
      continue;
    }
    try {
      attachments.push(await redraw(file));
      notice = "";
    } catch {
      notice = "Veyra couldn’t read " + (file.name || "that image") + ".";
    }
  }
  showAttachments();
  refresh();
}

function redraw(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = reject;
    reader.onload = () => {
      const picture = new Image();
      picture.onerror = reject;
      picture.onload = () => {
        const scale = Math.min(1, IMAGE_SIDE / Math.max(picture.naturalWidth, picture.naturalHeight));
        const canvas = document.createElement("canvas");
        canvas.width = Math.max(1, Math.round(picture.naturalWidth * scale));
        canvas.height = Math.max(1, Math.round(picture.naturalHeight * scale));
        const context = canvas.getContext("2d");
        const type = file.type === "image/png" ? "image/png" : "image/jpeg";
        if (type === "image/jpeg") { context.fillStyle = "#ffffff"; context.fillRect(0, 0, canvas.width, canvas.height); }
        context.drawImage(picture, 0, 0, canvas.width, canvas.height);
        resolve({type, data: canvas.toDataURL(type, .9)});
      };
      picture.src = reader.result;
    };
    reader.readAsDataURL(file);
  });
}

function showAttachments() {
  const box = $("#attachments");
  box.replaceChildren();
  attachments.forEach((image, index) => {
    const item = element("div", "attachment");
    const img = element("img");
    img.src = image.data;
    img.alt = "Image " + (index + 1) + " to send";
    const remove = button("", "Remove image " + (index + 1), () => {
      attachments.splice(index, 1);
      showAttachments();
      refresh();
      input.focus({preventScroll: true});
    });
    item.append(img, remove);
    box.append(item);
  });
  box.hidden = !attachments.length;
}

// Web search ----------------------------------------------------------------------------

// The switch saves the setting that /search on and /search off change, without a chat message.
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
    if (!settings.open) notice = error.message;
  } finally {
    saving.search = false;
    refresh();
  }
}
$$("[data-web-search]").forEach(node => node.addEventListener("click", () => setWebSearch((status.service || {}).web_search === false)));

// Auto-approve ---------------------------------------------------------------------------

const approveDialog = $("#auto-approve-dialog");

async function setAutoApprove(enabled) {
  if (saving.approve) return false;
  const problem = $("#auto-approve-error");
  problem.hidden = true;
  problem.textContent = "";
  saving.approve = true;
  refresh();
  try {
    let response;
    try {
      response = await fetch("/api/auto-approve", {method: "POST", headers: headers(true), body: JSON.stringify({enabled})});
    } catch {
      throw new Error("Couldn’t reach Veyra, so auto-approve wasn’t changed. Please try again.");
    }
    const result = await response.json().catch(() => ({}));
    if (!response.ok || typeof result.auto_approve !== "boolean") {
      throw new Error(result.error || "Couldn’t change auto-approve. Please try again.");
    }
    status.service = {...status.service, auto_approve: result.auto_approve};
    return true;
  } catch (error) {
    if (approveDialog.open) {
      $("#auto-approve-status").textContent = error.message;
    } else {
      problem.textContent = error.message;
      problem.hidden = false;
      if (!settings.open) notice = error.message;
    }
    return false;
  } finally {
    saving.approve = false;
    refresh();
  }
}

// Turning it on asks first; turning it off doesn't.
$("#auto-approve").addEventListener("click", () => {
  if (saving.approve) return;
  if ((status.service || {}).auto_approve === true) {
    setAutoApprove(false);
    return;
  }
  $("#auto-approve-status").textContent = "";
  $("#auto-approve-confirm").disabled = false;
  approveDialog.showModal();
});
$("#auto-approve-cancel").addEventListener("click", () => approveDialog.close());
$("#auto-approve-form").addEventListener("submit", async event => {
  event.preventDefault();
  $("#auto-approve-confirm").disabled = true;
  if (await setAutoApprove(true)) approveDialog.close();
  else $("#auto-approve-confirm").disabled = false;
});
$("#auto-approve-off").addEventListener("click", () => setAutoApprove(false));

// Settings drawer -----------------------------------------------------------------------

function closeSettings() {
  settings.open = false;
  $("#open-settings").focus();
}
$("#open-settings").addEventListener("click", () => {
  closeSidebar();
  settings.open = true;
  settings.querySelector(".menu-close").focus();
});
settings.querySelector(".menu-close").addEventListener("click", closeSettings);
settings.addEventListener("click", event => { if (event.target === settings) settings.open = false; });
$$("[data-theme-choice]").forEach(node => node.addEventListener("click", () => {
  window.VeyraTheme.set(node.dataset.themeChoice);
  refresh();
}));

// API keys ------------------------------------------------------------------------------

let canSaveKeys = false;
$$("[data-api-keys]").forEach(node => node.addEventListener("click", () => openApiKeys()));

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
    showKeyForm(true);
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

// Signing in --------------------------------------------------------------------------------
// Veyra keeps the password, the sessions and the soft lock (agent/access.py).

async function account(path, payload) {
  const response = await fetch("/api/" + path, payload === undefined ? {cache: "no-store"} :
    {method: "POST", cache: "no-store", headers: headers(true), body: JSON.stringify(payload)});
  const result = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(result.error || "Veyra couldn’t do that. Try again.");
  return result;
}

function minutesLeft(until) {
  const minutes = Math.max(1, Math.ceil((until * 1000 - Date.now()) / 60000));
  return minutes + (minutes === 1 ? " more minute" : " more minutes");
}

function showAccess() {
  const locked = Boolean(access.locked_until && access.locked_until * 1000 > Date.now());
  $("#password-summary").textContent = locked ?
    "Sign-in is locked for " + minutesLeft(access.locked_until) + " after too many wrong passwords" :
    "Every browser signs in with it";
}

async function loadAccess() {
  try {
    access = await account("access");
    $("#access-problem").hidden = true;
  } catch (error) {
    $("#access-problem").textContent = error.message;
    $("#access-problem").hidden = false;
  }
  showAccess();
}
settings.addEventListener("toggle", () => { if (settings.open) loadAccess(); refresh(); });

$("#password-settings").addEventListener("click", () => {
  settings.open = false;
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
  saving.password = true;
  $("#password-status").textContent = "Saving…";
  $("#password-save").disabled = $("#password-cancel").disabled = true;
  refresh();
  // The old session ends with the change; don't let a waiting poll land in between.
  controller.abort();
  controller = new AbortController();
  try {
    await account("password", {current_password: $("#current-password").value, new_password: password});
    notice = "Password changed. Every other browser was signed out.";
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

$("#sign-out").addEventListener("click", async () => {
  try {
    await account("sign-out", {});
    window.location.assign("/sign-in");
  } catch (error) {
    notice = error.message;
    refresh();
  }
});

loadAccess();
loadChats();
refresh();
poll();
