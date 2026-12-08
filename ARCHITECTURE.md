# How Veyra is built

Veyra has two programs that live in this repository:

- **The supervisor** (`supervisor/`) runs the agent from the checked-out Git commit, restarts it when
  `HEAD` changes, and serves a recovery page on `http://127.0.0.1:3001`. It never imports agent code.
- **The agent** (`agent/`) is the web app on port 3000, the conversation with the model, and the
  connections to the six services. Veyra rewrites this part of itself.

Nothing outside the Python standard library is needed except `PyJWT[crypto]`, which verifies
ChatGPT sign-in tokens. `agent/START` keeps a virtual environment in `.venv/` for it, installing pip
first (from Python's `ensurepip`, else from `bootstrap.pypa.io`) when the system's Python has none.
The Claude and Gemini subscriptions run official clients that Veyra downloads itself (below).

## The contract between them

The supervisor knows only this much about the agent:

1. `agent/` is a real directory, tracked by Git, with no uncommitted changes.
2. `agent/START` is an executable that the supervisor runs with no arguments, in its own process
   group, with `agent/` as the working directory. Its stdout and stderr are diagnostics, shown on the
   recovery page.
3. The agent stops on SIGTERM within five seconds, or it is killed.

A new commit is a new version: the supervisor stops the running agent and starts the new one. If the
agent keeps running for ten seconds, its commit is recorded as the last working version, which the
recovery page can restore.

## Supervisor modules

| File | Job |
|---|---|
| `supervisor` | Entry point: the single-instance lock, the recovery server, then the main loop. |
| `lifecycle.py` | Validates each new commit, starts and stops `agent/START`, restarts it after a crash. |
| `repository.py` | Read-only Git questions: the checked-out commit and changes under `agent/`. |
| `recovery.py` | Retry, discard and restore, each confirmed through a short-lived preview. |
| `recovery_server.py` | The loopback-only recovery page and its JSON API. |
| `journal.py` | Diagnostics for the page and `supervisor.log`. |
| `page/` | The recovery page. It uses no agent files, so it works when the agent can't start. |

## State

`state/` is ignored by Git and survives every version change.

| Path | Owner | Holds |
|---|---|---|
| `state/supervisor/` | supervisor | `lock` (one supervisor per repository), `supervisor.log`, `last_working.json` |
| `state/veyra.db` | agent | The chat log and settings (chosen service). No secrets. |
| `state/secrets/` | agent | `vault.db`: API keys, the network password hash, ChatGPT tokens. `claude/`: Claude Code's own sign-in. `gemini/`: the Antigravity CLI's private home with its Google sign-in. Private to the owner (0700/0600). |
| `state/tools/` | agent | Official clients Veyra downloaded: `claude-code/` and `antigravity/`, each a version folder and a `current` file naming it. No secrets. |

Never read, print or copy anything under `state/secrets/`.

## Agent modules

| Module | Job |
|---|---|
| `app.py` | Entry point. Wires the store, vault, conversation and web server; runs messages one at a time; `--self-test`. |
| `store.py` | `Store`: the chat log (events) and settings in `state/veyra.db`. |
| `vault.py` | `Vault`: secrets in `state/secrets/vault.db`, API keys, redaction of keys from text. |
| `conversation.py` | `Conversation`: what Veyra does with each message: setup phrases, choosing a service, sign-in, approvals, running commands, asking the model. |
| `intents.py` | `parse_intent(text)`: recognises setup phrases such as "Use my Claude subscription" without a model. |
| `commands.py` | `run_command(command)`: runs one approved shell command from the repository root. |
| `cancellation.py` | Stopping the message being handled: blocking work registers how to end itself (kill a process group, shut down a socket), and `Cancelled` is raised where it was waiting. |
| `host_browser.py` | Opens the ChatGPT sign-in link in a browser on the computer running Veyra. |
| `release_notes.py` | Validates `release_notes.json`, shown once each new version is ready. |
| `server.py` | The HTTP server: pages, JSON API, network password, update monitor injection. |
| `providers/` | The six services behind one interface (below). |
| `web/` | The chat page, its styles and scripts, fonts, and `updates.js`. |

### Services (`providers/`)

```python
from providers import create, signed_in, Context, Reply, CommandResult, ProviderError

context = Context(env=os.environ, vault=vault, claude_dir=state / "secrets/claude",
                  gemini_dir=state / "secrets/gemini", tools_dir=state / "tools")
provider = create("claude", context)        # "chatgpt", "claude", "gemini_plan", "openai", "anthropic", "gemini_api"
reply = provider.ask(instructions, "Hello", web_search=True)  # Reply(text="…", commands=["ls"], search=…)
reply = provider.report(instructions, [CommandResult(...)], web_search=True)  # results of reply.commands
provider.forget()                           # drop the conversation's context
```

- `chatgpt.py`: ChatGPT plan sign-in (OAuth with PKCE, tokens in the vault) and plan model catalog.
- `responses.py`: the OpenAI Responses API, used by the ChatGPT plan and the OpenAI API.
- `anthropic_api.py`: the Anthropic Messages API.
- `gemini_api.py`: the Gemini API (`generateContent`, `GEMINI_API_KEY`), replaying model turns exactly
  so their thought signatures survive.
- `claude_code.py`: the Claude subscription through the official Claude Code client.
- `antigravity.py`: the Gemini subscription through Google's official Antigravity CLI (`agy`). Each
  request is one headless `agy` run with a Veyra agent file that grants only `finish` and, with
  search on, `search_web`; settings deny every local tool. Veyra stops a run whose `init` event doesn't
  name that agent in review mode, or whose model starts any other tool (`init.tools` lists every tool
  the CLI has, so it isn't checked). The CLI keeps its Google sign-in in its own home under
  `state/secrets/gemini`; Veyra never reads or reuses those tokens.
- `code_sign_in.py`: `CodeSignIn`, shared by both clients' sign-in: runs the client's login, shows only
  a link it has validated, and writes the code the owner pasted back to the client, which finishes the
  sign-in itself (PKCE).
- `installs.py`: downloads Claude Code and the Antigravity CLI from their publishers' release manifests
  into `state/tools/`, checking each against its published SHA-256 and size or SHA-512 before it runs.
  Updates are checked at each sign-in; a failed update keeps the working copy. `VEYRA_CLAUDE_BIN` and
  `VEYRA_AGY_BIN` point at another copy instead.
- `web_search.py`: reads each service's own search records into a `Search` (searches, failures,
  sources, and Google Search suggestions).
- `http.py`: small JSON, streaming and server-sent-event helpers over `urllib`.

Each provider keeps its own conversation history and only adds to it after a reply succeeds. Errors
are `ProviderError`; `sign_in_required=True` means the subscription needs signing in again.

Web search is each service's own: the `web_search` tool of the Responses API, Anthropic's
`web_search_20260209` (or `web_search_20250305` on older models) with paused turns resumed, Claude
Code's built-in WebSearch as its only tool, the Gemini API's `googleSearch` grounding, and the
Antigravity CLI's `search_web`. Replies grounded in Google Search carry up to five search suggestions,
which the page must show (Google's terms). The service runs the searches; nothing runs locally, so
searches need no approval. The `web_search` setting (on unless the owner turns it off with `/search off`
or Settings → Web search) is passed with every request. Changing it calls `forget()`, because a
history with search calls in it may not replay without the search tool. `reply.search` reaches the
chat log as the reply's `search` field, which the page lists under the reply.

## Web API

All routes need a local client (loopback address and a `localhost` or `127.0.0.1` Host header) or HTTP
Basic auth as `veyra` with the network password. POSTs must come from the page's own origin.

| Route | Purpose |
|---|---|
| `GET /` and assets | The chat page. Every HTML response gets the update monitor injected. |
| `GET /api/events?after=N` | Chat events after id `N` in this session, plus status. |
| `GET /api/version` | `{ready, ui_version}` for the update monitor. |
| `GET /_health` | `{ready, busy}`. |
| `GET /api/keys` | Which API keys are saved, and whether this client may save one. |
| `POST /api/messages` | `{text, approval_id?}`. |
| `POST /api/cancel` | `{}`. Stops the message being handled; 409 when Veyra is idle. Status shows `stopping` and `working_seconds`. |
| `POST /api/keys` | `{provider, key}`. Local clients only. |
| `POST /api/sign-in-code` | `{code}`. The code a Claude or Google sign-in page showed, for the sign-in waiting for one; 409 says why it wasn't accepted. It never enters the chat log. |
| `POST /api/password` | `{current_password, new_password}`. |
| `POST /api/web-search` | `{enabled}`: the Settings → Web search switch. Saves the setting `/search on` and `/search off` change, without a chat message; 409 while Veyra works or a command request waits. |

Each agent start is a new session with a new `ui_version`; open pages reload once their drafts are
safe (`web/updates.js`, `window.VeyraUpdates`).
