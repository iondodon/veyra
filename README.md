# Veyra

A local AI agent you shape through conversation. Chat with it, approve the commands it wants to run,
and ask it to build and test improvements to itself. Each version is a Git commit.

## Start

Veyra runs on Linux and macOS. It needs Git and Python 3.10 or newer with `venv`.

- **macOS:** the `python3` that comes with macOS is too old. Install a newer one from
  [python.org](https://www.python.org/downloads/macos/) or with Homebrew (`brew install python`); Git
  comes with Apple's command line tools (`xcode-select --install`). When macOS asks whether Python may
  accept incoming connections, allow it, or other devices can't reach Veyra.
- **Windows:** run Veyra inside WSL, the Windows Subsystem for Linux. Install it from PowerShell with
  `wsl --install`, open Ubuntu, install Git and Python there (`sudo apt install git python3-venv`),
  and clone Veyra into your Linux home folder, not under `/mnt/c`: Veyra protects its passwords and
  keys with Linux file permissions, which Windows drives don't keep. Browsers on the same PC open
  Veyra at the usual addresses. For other devices, turn on WSL's
  [mirrored networking](https://learn.microsoft.com/windows/wsl/networking#mirrored-mode-networking)
  and allow ports 8397 and 8398 through the firewall.

```bash
./supervisor/supervisor
```

`agent/START` prepares Python's environment, installing pip first if the system's Python has none.

Open **http://localhost:8397** and set Veyra's password right away, then open
**http://localhost:8398** and set the recovery password (see [Signing in](#signing-in)).
In **Settings**, choose a ChatGPT, Claude or Gemini subscription, or the OpenAI, Anthropic or Gemini
API. There is no default service and Veyra never switches to API billing on its own. Save API keys
only in **Settings → API keys**, never in chat.

Every subscription signs in from any device: open the link Veyra shows and sign in. Claude and Gemini
then show a code; paste it into the box in the chat. ChatGPT's last page returns to the computer
running Veyra: there sign-in finishes on its own, and on any other device that page won't load, so
copy its address and paste it into the box instead. Claude and Gemini run through the official
clients, Claude Code and Google's Antigravity CLI. On first sign-in Veyra downloads the client from its
publisher into `state/tools/` and checks it against the publisher's checksum; later sign-ins update it.

## Use

Describe what you want in chat. Veyra proposes commands for your approval, implements the change, tests
it, and commits the next version. The new version starts automatically and tells you what changed.
To let commands run without asking, turn on **Settings → Commands → Auto-approve commands**; it lasts
until Veyra restarts, and Stop still ends a request.

The chat works like other chat apps. Keep as many chats as you like in the sidebar; each is named after
its first question and keeps its own memory with the model. Replies appear as they are written and are
formatted, with code you can copy. Edit a question you sent, or ask for a new reply, and the chat
continues from there. What Veyra did on the way to a reply folds under "Worked for …". Attach images
with **+**, a drop or a paste (ChatGPT and the three APIs read them), and choose the service's model in
the picker beside **+**. **Settings → Appearance** switches between light and dark.

Web search is on for every service. When a question needs current information, the service searches the
web itself, and the sources appear under the reply. The OpenAI, Anthropic and Gemini APIs bill searches
separately. Replies grounded in Google Search also show Google's search suggestions. Turn it off with
the **Web search** switch in Settings, or with `/search off`.

Veyra puts no limits of its own on a reply: no time limit, no length limit beyond each model's own
maximum, no cap on steps, searches, sources or proposed commands, and no limit on how long a message
you send can be. Commands run until they finish and their whole output is shown, so a command that
never ends (a server, say) keeps the reply running until you stop it. Only the services' own limits
apply: each model's maximum, and your plan's or API account's usage limits.

While Veyra works, **Stop** replaces **Send** and ends the request at once: the model request or the
running command stops, nothing more runs for it, and the model never sees the stopped reply or command
output.

## Signing in

Veyra and recovery have separate passwords, and every browser signs in to each, the computer running
Veyra included. There is no default: the first person to open each address sets its password, so set
both right after starting Veyra. Anyone who reaches an address before you could set it instead, so
don't start Veyra for the first time on a network you share with people you don't trust.

On other devices, open `http://COMPUTER_IP:8397` for Veyra and `http://COMPUTER_IP:8398` for recovery;
a firewall must let both ports through. A browser stays signed in for 30 days, or until the password
changes; changing a password signs out every other browser (Veyra's is in **Settings → Change
password**). Five wrong passwords lock sign-in for five minutes, doubling up to an hour, and the lock
simply runs out. To forget a lost password, delete `state/secrets/sign-in.json` for Veyra's or
`state/supervisor/access.json` for recovery's; the next visitor sets a new one. HTTP is unencrypted, so
use an encrypted tunnel such as Tailscale on networks you don't trust, above all for API keys.

## Stop and recover

Stop the supervisor with **Ctrl+C**. If a version won't start, open recovery at port 8398; Veyra
doesn't link to it, so bookmark it. Retry, discard uncommitted changes, or return to the last working
version. Recovery belongs to the supervisor, so it works even when Veyra itself can't start. The
supervisor never goes back to an older version on its own.

- `agent/`: the app and its connections to the services
- `supervisor/`: starting, restarting and recovering the agent; it manages versions and never touches
  Veyra's own traffic
- `state/`: chat history, settings, credentials and the downloaded clients, ignored by Git
- `workspace/`: a local development area, ignored by Git

`ARCHITECTURE.md` explains how the parts fit together.
