# How Veyra is built

Veyra has two programs that live in this repository:

- **The supervisor** (`supervisor/`) manages versions: it runs the agent from the checked-out Git
  commit, restarts it when `HEAD` changes, and serves the recovery page on its own port, 8398, with its
  own password. It never imports agent code and never touches the agent's traffic, so it stays the
  same whatever shape the agent takes.
- **The agent** (`agent/`) is Veyra itself: its web app and sign-in on port 8397, the conversation with
  the model, and the connections to the six services. Veyra rewrites this part of itself.

Nothing outside the Python standard library is needed except `PyJWT[crypto]`, which verifies
ChatGPT sign-in tokens. `agent/START` keeps a virtual environment in `.venv/` for it, installing pip
first (from Python's `ensurepip`, else from `bootstrap.pypa.io`) when the system's Python has none.
The Claude and Gemini subscriptions run official clients that Veyra downloads itself (below).

Veyra runs on Linux and macOS with Python 3.10 or newer; `agent/START` and the supervisor refuse an
older one. On Windows it runs inside WSL, where it is on Linux. A GitHub workflow
(`.github/workflows/tests.yml`) runs every test on Linux and macOS with Python 3.10 for each push to
`main`, and on macOS with the newest Python too.

## The contract between them

The supervisor knows only this much about the agent, and the agent nothing about the supervisor:

1. `agent/` is a real directory, tracked by Git, with no uncommitted changes.
2. `agent/START` is an executable that the supervisor runs with no arguments, in its own process
   group, with `agent/` as the working directory. Its stdout and stderr are diagnostics, shown on the
   recovery page.
3. Its environment is the supervisor's own, without the supervisor's `VEYRA_RECOVERY_PORT`, plus
   `NOTIFY_SOCKET`: a private datagram socket for that run. Once the agent serves, it sends `READY=1`
   there, the way any service tells systemd (systemd's notify protocol). Other notify messages are
   ignored.
4. The agent stops on SIGTERM within five seconds, or its process group is killed.

Everything else is the agent's own: its address (port 8397 unless its own `VEYRA_WEB_PORT` says
otherwise), its pages, its sign-in, its protocols. The supervisor never reads the agent's traffic, and
neither links to the other, so anything the agent grows into needs nothing from the supervisor.

A new commit is a new version: the supervisor stops the running agent and starts the new one. A
version that says `READY=1` and keeps running for ten seconds is recorded as the last working
version, which the recovery page can restore. A version that never says it keeps running but is never
recorded as working; after a minute the supervisor notes that in its log. The supervisor doesn't go
back to an older version on its own: the owner decides that on the recovery page.

## Supervisor modules

| File | Job |
|---|---|
| `supervisor` | Entry point: the single-instance lock, the recovery server, then the main loop. |
| `lifecycle.py` | Validates each new commit, starts and stops `agent/START`, listens for `READY=1`, restarts it after a crash. |
| `repository.py` | Read-only Git questions: the checked-out commit and changes under `agent/`. |
| `recovery.py` | Retry, discard and restore, each confirmed through a short-lived preview. |
| `recovery_server.py` | Port 8398: host and origin checks, recovery's sign-in, and the recovery page and its API. Nothing else. |
| `access.py` | The recovery password, signed session cookies (`veyra_recovery`) and the soft lock. |
| `journal.py` | Diagnostics for the page and `supervisor.log`. |
| `page/` | Recovery's page and its sign-in page. They use no agent files, so they work when the agent can't start. |

## State

`state/` is ignored by Git and survives every version change.

| Path | Owner | Holds |
|---|---|---|
| `state/supervisor/` | supervisor | `lock` (one supervisor per repository), `supervisor.log`, `last_working.json`, `access.json` (the recovery password's hash, the session key and the soft lock; 0600; deleting it forgets the recovery password) |
| `state/veyra.db` | agent | The chats (`chats`: title, times and the model's saved memory of each; `chat_events`: their entries) and settings (chosen service, model per service, web search). No secrets. |
| `state/chat-images/` | agent | Images sent with messages, each once under the SHA-256 of its bytes (`<sha256>.png` or `.jpg`), removed with the last chat that names it. No secrets, but private to the owner (0700/0600). |
| `state/secrets/` | agent | `sign-in.json`: Veyra's password hash, session key and soft lock (deleting it forgets Veyra's password). `vault.db`: API keys and ChatGPT tokens. `claude/`: Claude Code's own sign-in. `gemini/`: the Antigravity CLI's private home with its Google sign-in. Private to the owner (0700/0600). |
| `state/tools/` | agent | Official clients Veyra downloaded: `claude-code/` and `antigravity/`, each a version folder and a `current` file naming it. No secrets. |

Never read, print or copy anything under `state/secrets/`.

## Agent modules

| Module | Job |
|---|---|
| `app.py` | Entry point. Wires the store, vault, conversation, sign-in and web server; says `ready`; runs messages one at a time; `--self-test`. |
| `access.py` | Veyra's password, signed session cookies (`veyra_session`) and the soft lock, in `state/secrets/sign-in.json`. |
| `store.py` | `Store`: the chats, their entries and memories, and settings in `state/veyra.db`. |
| `pictures.py` | `Pictures`: checks images sent with a message (PNG or JPEG, by their bytes) and keeps them in `state/chat-images/`. |
| `vault.py` | `Vault`: secrets in `state/secrets/vault.db`, API keys, redaction of keys from text. |
| `conversation.py` | `Conversation`: what Veyra does with each message: setup phrases, choosing a service, sign-in, approvals, running commands, asking the model. |
| `intents.py` | `parse_intent(text)`: recognises setup phrases such as "Use my Claude subscription" without a model. |
| `commands.py` | `run_command(command)`: runs one approved shell command from the repository root, with no time limit and its whole output. |
| `cancellation.py` | Stopping the message being handled: blocking work registers how to end itself (kill a process group, shut down a socket), and `Cancelled` is raised where it was waiting. |
| `release_notes.py` | Validates `release_notes.json`, shown once each new version is ready. |
| `server.py` | The HTTP server on `VEYRA_WEB_PORT`: host and origin checks, sign-in, pages, JSON API, update monitor injection. |
| `providers/` | The six services behind one interface (below). |
| `web/` | The chat page (`chat.html`, `chat.css`, `chat.js`), `markdown.js` (formats replies and colours code), `theme.js` (light or dark), fonts, and `updates.js`. |

### Services (`providers/`)

```python
from providers import create, signed_in, Context, Reply, CommandResult, ProviderError

context = Context(env=os.environ, vault=vault, claude_dir=state / "secrets/claude",
                  gemini_dir=state / "secrets/gemini", tools_dir=state / "tools")
provider = create("claude", context)        # "chatgpt", "claude", "gemini_plan", "openai", "anthropic", "gemini_api"
reply = provider.ask(instructions, "Hello", web_search=True)  # Reply(text="…", commands=["ls"], search=…)
reply = provider.ask(instructions, "What is this?", images=[("image/png", base64_data)])  # if provider.images
reply = provider.report(instructions, [CommandResult(...)], web_search=True)  # results of reply.commands
provider.forget()                           # drop the conversation's context
history = provider.remember()               # JSON-ready; provider.recall(history[:n]) continues it
provider.models()                           # the models it can switch to, e.g. ["opus", "sonnet", "haiku"]
```

- `chatgpt.py`: ChatGPT plan sign-in (OAuth with PKCE, tokens in the vault) and plan model catalog.
  The sign-in's loopback callback finishes it on the computer running Veyra; from another device the
  owner pastes the callback's address, which must carry this sign-in's port and state.
- `responses.py`: the OpenAI Responses API, used by the ChatGPT plan and the OpenAI API.
- `anthropic_api.py`: the Anthropic Messages API, streamed, allowing each model's own output maximum (from the Models API).
- `gemini_api.py`: the Gemini API (`generateContent`, `GEMINI_API_KEY`), replaying model turns exactly
  so their thought signatures survive.
- `claude_code.py`: the Claude subscription through the official Claude Code client.
- `antigravity.py`: the Gemini subscription through Google's official Antigravity CLI (`agy`). Each
  request is one headless `agy` run with a Veyra agent file that grants only `finish` and, with
  search on, `search_web`; settings deny every local tool. Veyra stops a run whose `init` event doesn't
  name that agent in review mode, or whose model starts any other tool (`init.tools` lists every tool
  the CLI has, so it isn't checked). The CLI keeps its Google sign-in in its own home under
  `state/secrets/gemini`; Veyra never reads or reuses those tokens.
- `desktop.py`: keeps both clients off this computer's desktop. BROWSER runs nothing, so a sign-in
  link never opens here. On macOS each client runs under `sandbox-exec` with a profile that refuses
  `/usr/bin/open`, and for `agy` `/usr/bin/security` too: its keyring library reaches the Keychain only
  through that tool, so its login stays in its home folder, as on Linux, where an unreachable session
  bus does the same. Claude Code keys its own Keychain entry to its config folder.
- `code_sign_in.py`: `CodeSignIn`, shared by both clients' sign-in: runs the client's login, shows only
  a link it has validated, and writes the code the owner pasted back to the client, which finishes the
  sign-in itself (PKCE).
- `installs.py`: downloads Claude Code and the Antigravity CLI from their publishers' release manifests
  into `state/tools/`, checking each against its published SHA-256 and size or SHA-512 before it runs.
  Updates are checked at each sign-in; a failed update keeps the working copy. `VEYRA_CLAUDE_BIN` and
  `VEYRA_AGY_BIN` point at another copy instead.
- `web_search.py`: reads each service's own search records into a `Search` (searches, failures,
  sources, and Google Search suggestions).
- `http.py`: small JSON, streaming and server-sent-event helpers over `urllib`. A model request waits as long as the service takes; TCP keepalive notices a dead connection.

Each provider keeps its own conversation history and only adds to it after a reply succeeds. Errors
are `ProviderError`; `sign_in_required=True` means the subscription needs signing in again.

**Chats.** Each chat keeps its entries and the model's memory of it (`remember()`, with the service,
model and web search setting it was made with, and where each question starts). Opening another chat
gives the model that chat's memory with `recall()`; a memory made with another service, model or web
search setting is dropped, and the model starts that chat afresh. Editing a question or asking it
again rewinds the memory to where that question started and hides it and everything after it from
the chat. A chat is named after its first question that isn't a setup phrase or a slash command.

**Writing as it comes.** While a provider writes a reply it passes each new piece of text to
`providers.emit()`, which reaches the page as the status's `draft`: the Responses API's
`output_text.delta`, Anthropic's `text_delta`, and Claude Code's partial messages (`--include-partial-messages`,
reading the `text` field of its JSON reply as it grows). The Gemini API and the Antigravity CLI hand
over the reply when it is done.

**Images.** ChatGPT and the OpenAI, Anthropic and Gemini APIs read images sent with a question
(`input_image`, `image` blocks and `inlineData`). Claude Code and the Antigravity CLI take a text
prompt here, so the page turns its + off for them and the server refuses images with a 409. The page
draws each image again at most 2048 pixels a side, which also drops its metadata.

**Models.** Each provider lists what it can switch to with `models()`: the ChatGPT plan's catalog, the
OpenAI, Anthropic and Gemini APIs' own lists (chat models only), Claude Code's `opus`, `sonnet` and
`haiku`; the Antigravity CLI lists none. The owner's choice is saved per service and stands in for the
service's model variable (`CHATGPT_MODEL`, `CLAUDE_SUBSCRIPTION_MODEL`, `OPENAI_MODEL`, …); a chosen
model the service no longer offers is forgotten and its default used.

Web search is each service's own: the `web_search` tool of the Responses API, Anthropic's
`web_search_20260209` (or `web_search_20250305` on older models) with paused turns resumed, Claude
Code's built-in WebSearch as its only tool, the Gemini API's `googleSearch` grounding, and the
Antigravity CLI's `search_web`. Replies grounded in Google Search carry up to five search suggestions,
which the page must show (Google's terms). The service runs the searches; nothing runs locally, so
searches need no approval. The `web_search` setting (on unless the owner turns it off with `/search off`
or Settings → Web search) is passed with every request. Changing it calls `forget()`, because a
history with search calls in it may not replay without the search tool. `reply.search` reaches the
chat log as the reply's `search` field, which the page lists under the reply.

## Signing in

Veyra and recovery each have their own password, sign-in and session cookie (`veyra_session` and
`veyra_recovery`: browsers send cookies to every port of a host, so the names must differ). Both follow
the same rules. Each listens on every interface. Hosts must be IP addresses or `localhost`, never DNS
names, and POSTs must come from the page's own origin. Every browser, the computer running Veyra
included, signs in and then carries an HttpOnly, SameSite=Strict session cookie for 30 days; without
it, pages redirect to `/sign-in` and API calls get 401. There is no default password: while none
exists, `/sign-in` asks the first visitor to set one, and that browser is signed in. Five wrong
passwords in a row lock sign-in for five minutes, doubling up to an hour; the lock runs out on its own.

Both serve the same sign-in routes:

| Route | Purpose |
|---|---|
| `GET /sign-in` | The sign-in page. Open to everyone, like its script, styles and the two routes below. |
| `GET /api/access` | `{signed_in, password_set, locked_until}`. |
| `POST /api/sign-in` | `{password}`. Sets the session cookie. |
| `POST /api/sign-out` | `{}`. Ends this browser's session. |
| `POST /api/password` | `{new_password, current_password?}`. Open to anyone while there is no password, which sets the first one; after that it needs a session and the current password. Every other browser is signed out; the caller gets a fresh session. |

## Recovery API

Port 8398 (`VEYRA_RECOVERY_PORT` changes it); it serves nothing but these and the sign-in routes.

| Route | Purpose |
|---|---|
| `GET /` | The recovery page. |
| `GET /api/recovery` | The supervisor's status: `running`, `ready`, `busy`, `error`, the revisions, uncommitted changes and recent diagnostics. |
| `POST /api/recovery/preview` and `/action` | Retry, discard and restore, each confirmed through a short-lived preview. |

## Web API

The agent's routes on port 8397. Without a session only the sign-in routes, the sign-in page and the
files it needs, `/api/version`, `/updates.js` and `/_health` answer.

| Route | Purpose |
|---|---|
| `GET /` and assets | The chat page. Every HTML response gets the update monitor injected. |
| `GET /api/events?after=N&chat=C&seen=V` | Chat `C`'s entries after id `N` (the chat in use when `chat` is left out; only the status for `chat=0`, a new chat), which of its questions can be edited or asked again, and the status. With `seen`, it first waits up to 20 seconds for anything newer than status version `V`, so open pages hear news at once without polling. The status carries `draft`, the reply being written, and its `service` says whether it reads `images`. |
| `GET /api/chats` | The chats, newest first, with the one in use and the one Veyra works in. |
| `GET /api/models` | `{provider, model, chosen, models}`: the models the service in use offers. The APIs are asked for their list each time. |
| `GET /api/images/<id>` | An image sent with a message. |
| `GET /api/version` | `{ready, ui_version}` for the update monitor. |
| `GET /_health` | `{ready, busy}`. |
| `GET /api/keys` | Which API keys are saved. |
| `POST /api/messages` | `{text, approval_id?, chat?, replace?, images?}`. `chat` is the chat to answer in, `null` for a new one (the answer names it); `replace` is a question's id, to edit it or ask it again (the model forgets from there); `images` are `[{type, data}]`, PNG or JPEG in base64. |
| `POST /api/chats/rename` and `/delete` | `{chat, title}` and `{chat}`. Deleting removes the chat's entries, memory and images; 409 while Veyra works in it. |
| `POST /api/model` | `{model}`: the composer's model picker, saved per service for every chat. The open chat's model starts afresh, since one model's memory can't be handed to another; 409 while Veyra works or a command request waits. |
| `POST /api/cancel` | `{}`. Stops the message being handled; 409 when Veyra is idle. Status shows `stopping` and `working_seconds`. |
| `POST /api/keys` | `{provider, key}`. |
| `POST /api/sign-in-code` | `{code}`. The code a Claude or Google sign-in page showed, for the sign-in waiting for one; 409 says why it wasn't accepted. It never enters the chat log. |
| `POST /api/auto-approve` | `{enabled}`: the Settings → Auto-approve switch. Each new command request runs at once, in every chat; one already waiting still waits. Kept in memory only, so every start of Veyra begins with it off. |
| `POST /api/web-search` | `{enabled}`: the Settings → Web search switch. Saves the setting `/search on` and `/search off` change, without a chat message; 409 while Veyra works or a command request waits. |

Each agent start is a new session with a new `ui_version`; open pages reload once their drafts are
safe (`web/updates.js`, `window.VeyraUpdates`).
