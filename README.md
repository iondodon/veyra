# Veyra

A local AI agent you shape through conversation. Chat with it, approve the commands it wants to run,
and ask it to build and test improvements to itself. Each version is a Git commit.

## Start

Requires Python 3 with `venv`.

```bash
./supervisor/supervisor
```

Open **http://localhost:3000**. In **Settings**, choose a ChatGPT subscription, a Claude subscription
(needs the official Claude Code client), or the OpenAI or Anthropic API. There is no default service
and Veyra never switches to API billing on its own. Finish subscription sign-in on the computer running
Veyra. Save API keys only in **Settings → API keys** on localhost, never in chat.

## Use

Describe what you want in chat. Veyra proposes commands for your approval, implements the change, tests
it, and commits the next version. The new version starts automatically and tells you what changed.

Web search is on for every service. When a question needs current information, the service searches the
web itself, and the sources appear under the reply. The OpenAI and Anthropic APIs bill searches
separately. Turn it off in **Settings → Web search** or with `/search off`.

Replies have no time limit. While Veyra works, **Stop** replaces **Send** and ends the request at once:
the model request or the running command stops, nothing more runs for it, and the model never sees the
stopped reply or command output.

From another device on your private network, open `http://COMPUTER_IP:3000`. The first network login is
`veyra` / `veyra`; change it in **Settings**. HTTP is unencrypted, so use an encrypted tunnel on networks
you don't trust.

## Stop and recover

Stop the supervisor with **Ctrl+C**. If a version won't start, open **http://127.0.0.1:3001** on the
Veyra computer to retry, discard uncommitted changes, or return to the last working version. Recovery
works without the agent; don't expose its port to the network.

- `agent/`: the app and its connections to the services
- `supervisor/`: starting, restarting and recovering the agent
- `state/`: chat history, settings and credentials, ignored by Git
- `workspace/`: a local development area, ignored by Git

`ARCHITECTURE.md` explains how the parts fit together.
