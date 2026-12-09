# Veyra

A local AI agent you shape through conversation. Chat with it, approve the commands it wants to run,
and ask it to build and test improvements to itself. Each version is a Git commit.

## Start

Requires Python 3 with `venv`.

```bash
./supervisor/supervisor
```

`agent/START` prepares Python's environment, installing pip first if the system's Python has none.

Open **http://localhost:3000** and set Veyra's password right away (see [Signing in](#signing-in)).
In **Settings**, choose a ChatGPT, Claude or Gemini subscription, or the OpenAI, Anthropic or Gemini
API. There is no default service and Veyra never switches to API billing on its own. Save API keys
only in **Settings → API keys**, never in chat.

Claude and Gemini subscriptions sign in from any device: open the link Veyra shows, sign in, and paste
the code the page gives you into the sign-in code box in the chat. They run through the official
clients, Claude Code and Google's Antigravity CLI. On first sign-in Veyra downloads the client from its
publisher into `state/tools/` and checks it against the publisher's checksum; later sign-ins update it.
Finish ChatGPT sign-in on the computer running Veyra.

## Use

Describe what you want in chat. Veyra proposes commands for your approval, implements the change, tests
it, and commits the next version. The new version starts automatically and tells you what changed.

Web search is on for every service. When a question needs current information, the service searches the
web itself, and the sources appear under the reply. The OpenAI, Anthropic and Gemini APIs bill searches
separately. Replies grounded in Google Search also show Google's search suggestions. Turn it off with
the **Web search** switch in Settings, or with `/search off`.

Replies have no time limit. While Veyra works, **Stop** replaces **Send** and ends the request at once:
the model request or the running command stops, nothing more runs for it, and the model never sees the
stopped reply or command output.

## Signing in

Every browser signs in with Veyra's password, the computer running Veyra included. There is no
default: the first person to open Veyra sets it, so open it and set the password right after starting
Veyra. Anyone who reaches the address before you could set it instead, so don't start Veyra for the
first time on a network you share with people you don't trust.

On other devices, open `http://COMPUTER_IP:3000`. A browser stays signed in for 30 days, or until the
password changes; **Settings → Change password** signs out every other browser. Five wrong passwords
lock sign-in for five minutes, doubling up to an hour, and the lock simply runs out. To forget a lost
password, delete `state/supervisor/access.json`; the next visitor sets a new one. HTTP is unencrypted,
so use an encrypted tunnel such as Tailscale on networks you don't trust, above all for API keys.

## Stop and recover

Stop the supervisor with **Ctrl+C**. If a version won't start, Veyra's address shows the recovery page
instead of the chat; it is also at **/recovery** and in Settings. Retry, discard uncommitted changes, or
return to the last working version. Recovery works without the agent, in any signed-in browser.

- `agent/`: the app and its connections to the services
- `supervisor/`: starting, restarting and recovering the agent
- `state/`: chat history, settings, credentials and the downloaded clients, ignored by Git
- `workspace/`: a local development area, ignored by Git

`ARCHITECTURE.md` explains how the parts fit together.
