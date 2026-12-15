# Veyra

A local AI agent you shape through conversation. Chat with it, approve the commands it wants to run,
and ask it to build and test improvements to itself. Each version is a Git commit.

## Start

Veyra runs on Linux and macOS with Git and Python 3.10 or newer (with `venv`). On macOS, install a
newer Python than the built-in one, from [python.org](https://www.python.org/downloads/macos/) or
Homebrew, and let it accept incoming connections when asked. On Windows, run Veyra inside WSL, cloned
into your Linux home folder rather than under `/mnt/c`; for other devices, turn on WSL's
[mirrored networking](https://learn.microsoft.com/windows/wsl/networking#mirrored-mode-networking).

```bash
./supervisor/START
```

1. Open **http://localhost:8397** and set Veyra's password.
2. Open **http://localhost:8398** and set the recovery password.
3. In **Settings**, choose a ChatGPT, Claude or Gemini subscription, or the OpenAI, Anthropic or
   Gemini API. There is no default, and Veyra never switches to API billing on its own. Save API keys
   only in **Settings → API keys**, never in chat.

Set both passwords right away: whoever opens an address first sets its password. Other devices use
`http://COMPUTER_IP:8397` and `http://COMPUTER_IP:8398` once a firewall lets both ports through. HTTP
isn't encrypted, so on networks you don't trust, connect through a tunnel such as Tailscale.

## Use

Describe what you want. Veyra proposes commands for your approval, then builds, tests and commits the
next version, which starts on its own and tells you what changed. **Settings → Commands →
Auto-approve commands** runs commands without asking until Veyra restarts, and **Stop** ends a request
at any time.

The chat works like other chat apps: chats in a sidebar, formatted replies as they're written, edits
and new replies, images, a model picker, and light or dark. Web search is on for every service; the
APIs bill it separately. Veyra sets no limits of its own on replies or commands; only the services'
limits apply.

## When something breaks

If a version won't start, open recovery at port 8398 (Veyra doesn't link to it, so bookmark it) to
retry, discard uncommitted changes, or go back to the last working version. To reset a lost password,
delete `state/secrets/sign-in.json` for Veyra's or `state/supervisor/access.json` for recovery's; the
next visitor sets a new one. **Ctrl+C** stops Veyra.

[ARCHITECTURE.md](ARCHITECTURE.md) explains how `agent/`, `supervisor/` and `state/` fit together, with
the details of signing in, services, web search and recovery.
