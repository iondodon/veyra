"use strict";
// The shared update monitor. The server adds it to every page. When Veyra restarts as a new
// version, open pages reload, but never while the owner has an unsaved edit or an open dialog.
// Edits are tracked in memory only; nothing is written to browser storage.
(() => {
  const version = document.querySelector('meta[name="veyra-ui-version"]')?.content;
  const edits = new Map();  // field -> its value when editing began
  let options = {poll: true, headers: () => ({}), canReload: () => true};
  let pending = false;
  let reloading = false;

  const valueOf = field => field.matches('[type="checkbox"], [type="radio"]') ? field.checked
    : field.isContentEditable ? field.innerHTML : field.value;
  const editable = target => target instanceof Element && target.closest('input, textarea, select, [contenteditable="true"]');

  document.addEventListener("focusin", event => {
    const field = editable(event.target);
    if (field && !edits.has(field)) edits.set(field, valueOf(field));
  });
  for (const type of ["input", "change"]) {
    document.addEventListener(type, event => {
      const field = editable(event.target);
      if (field && !edits.has(field)) edits.set(field, field.defaultValue ?? "");
    });
  }
  document.addEventListener("reset", event => saved(event.target));

  /** Forget edits inside `scope` once they are saved or cancelled. */
  function saved(scope = document) {
    for (const field of edits.keys()) if (scope.contains(field)) edits.delete(field);
  }

  function editing() {
    if (document.querySelector("dialog[open]")) return true;
    for (const [field, initial] of edits) {
      if (!field.isConnected) edits.delete(field);
      else if (valueOf(field) !== initial) return true;
    }
    return false;
  }

  /** Compare the running version with this page's; reload when it is safe. True while reloading. */
  function check(status) {
    if (!status.ready) return reloading;
    pending = Boolean(version && status.ui_version && version !== status.ui_version);
    if (pending && !reloading && !editing() && options.canReload()) {
      reloading = true;
      window.location.reload();
    }
    window.dispatchEvent(new Event("veyra:update"));
    if (!document.querySelector("#activity")) showNotice();
    return reloading;
  }

  // Pages without the chat's activity line still explain why an update is waiting.
  function showNotice() {
    let notice = document.querySelector("#veyra-update-notice");
    if (pending && !notice) {
      notice = document.createElement("p");
      notice.id = "veyra-update-notice";
      notice.setAttribute("role", "status");
      notice.textContent = "An update is ready. Finish your edits or close settings to load it automatically.";
      document.body.prepend(notice);
    }
    if (notice) notice.hidden = !pending;
  }

  async function poll() {
    if (options.poll) {
      try {
        const response = await fetch("/api/version", {cache: "no-store", headers: options.headers()});
        if (response.ok) check(await response.json());
      } catch (_) { /* Wait through restarts and network gaps. */ }
    }
    if (!reloading) window.setTimeout(poll, 1000);
  }

  window.VeyraUpdates = {
    configure: settings => { options = {...options, ...settings}; },
    saved,
    check,
    get pending() { return pending; },
  };
  window.setTimeout(poll, 1000);
})();
