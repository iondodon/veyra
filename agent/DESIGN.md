# Veyra interface design

Veyra is a personal agent that lives on its owner's computer and rewrites its own code when asked.
Every change becomes a new version (a Git commit), and every shell command waits for the owner's
approval unless they turn on auto-approve. One person uses it, on desktop and phone, mostly to talk,
approve commands, and check that the new version works.

The interface is that person's **working log with Veyra**. Follow these rules when adding pages or features.

## Principles

1. **A chat app first, a working log inside it.** The page works like the chat apps people already
   know: chats in a sidebar, your messages in bubbles on the right, Veyra's replies at full width, and
   a large rounded composer at the bottom. What Veyra did on the way to a reply (commands, their
   output, notes) folds under one line, such as "Worked for 40s" beside "Ran 2 commands", that opens
   onto the working log.
2. **The rail is Veyra's signature.** Every list that happens over time hangs on the same 2px line,
   and its markers carry information, never decoration. In Veyra's work: a command (evergreen
   square), a permission request (resin diamond), a note (grey dash), an error (rust disc), a step of
   the reply (ring). In the chat list: a ring for each chat, filled for the open one, a jade dot while
   Veyra works in it, a resin diamond while a command request waits there. On the welcome screen the
   starter questions sit on it with the jade ring your requests carry. Any future chronological list
   reuses the same rail.
3. **Two voices.** You speak in the sans face, in a tinted bubble. Veyra answers in the serif, with no
   bubble; the folded-V mark stands where Veyra's part of the turn begins (the fold's head, or the
   reply when nothing was folded).
4. **Boldness in one place: new versions.** When Veyra restarts as a new version, the thread passes
   through an evergreen band carrying the version id and the release notes. Nothing else gets a dark,
   full-width treatment.
5. **Permission is resin.** Anything that will run on the computer appears in a resin slip that lists
   the exact commands. Its buttons name the action: "Run 2 commands", "Don't run".
6. **Quiet chrome.** Panels sit on hairlines without shadows; only what floats over the page (menus,
   dialogs, the phone sidebar) casts one. The bar names the chat and nothing else: the connection
   appears, in rust, only when it is lost. Nothing explains what every chat app already does.
7. **Plain words.** Sentence case everywhere. No eyebrow labels, no all-caps labels, no middle-dot
   meta strings, no arrows appended to buttons. Monospace is only for commands, output and code.

## Tokens

| Name | Hex | Use |
|---|---|---|
| Evergreen | `#142F2A` | Headings, primary buttons, version bands, code blocks |
| Fog | `#E9EFEB` | App ground |
| Paper | `#F8FAF7` | Panels, inputs, the composer |
| Jade | `#36B995` / ink `#1B7A60` | Live status, focus ring, the reply caret; ink for links and text |
| Mint | `#9AEBD4` | Only on evergreen; in the dark theme, the main buttons, focus and live markers |
| Resin | `#D9962B` / ink `#5C3A00` / wash `#FAEED4` | Permission requests and auto-approve |
| Rust | `#A3402A` / wash `#F6E4DE` | Errors and destructive actions |
| Moss | `#53635B` | Secondary text |

**Dark theme** (Settings → Appearance: Match this device, Light or Dark). Evergreen and paper trade
places: the ground is evergreen `#0F2420`, panels `#163029`, text `#E2ECE7`, and the main buttons
turn mint `#9AEBD4` with evergreen text. Headings stay in ink `#EEF4F1`: mint is kept for what acts or
is live, so the dark page never becomes a dark ground with one bright green accent. Resin and rust
keep their hue with darker washes. Version bands and code blocks stay dark in both themes. The choice is kept in the browser.

Type (bundled in `agent/web/fonts`, SIL Open Font License):

- **Noto Sans Condensed Bold**: display only: the welcome line, version bands, dialog and panel titles.
- **Noto Serif**: Veyra's voice and longer explanations, 17px on 1.65 line height, at most about 70 characters per line.
- **Noto Sans**: the interface and your messages.
- **JetBrains Mono**: commands, output and code.

Scale: 13, 14, 16, 17, 20, 25, 31, 39, 49px. Corners grow with the size of the thing: 6px for chips,
10px for controls and slips, 12px for code blocks and images, 18px for bubbles, 24px for the
composer. Panels have a 1px line and no shadow; only floating layers (menus, dialogs, the phone
sidebar) cast one.

## Layout

```
Wide                                                       Phone
┌────────────┬─────────────────────────────────────────┐   ┌──────────────────┐
│ V Veyra    │ Chat title                              │   │ ≡  Chat title  + │
│ + New chat │                                         │   ├──────────────────┤
│ │ Today    │                  ( your request, sans ) │   │   ( request )    │
│ ● Chat one │ V Worked for 40s  Ran 2 commands ▸      │   │ Worked for 40s ▸ │
│ ◆ Chat two │   Veyra's reply, serif, full width      │   │ reply, serif     │
│ │ Yesterday│   ◆ resin slip: Run 2 commands          │   │ ◆ resin slip     │
│ ○ …        │ ████ Veyra is now version d633fd0 ████  │   │██ version band ██│
│            │ ╭─────────────────────────────────────╮ │   │╭────────────────╮│
│            │ │ Message Veyra                       │ │   ││ Message Veyra  ││
│ Settings   │ │ +  Claude sonnet ˅               (↑)│ │   ││ +  Claude ˅ (↑)││
│ Version …  │ ╰─────────────────────────────────────╯ │   │╰────────────────╯│
└────────────┴─────────────────────────────────────────┘   └──────────────────┘
```

Text is left-aligned, except your bubbles, which sit on the right. The thread column is at most 46rem
wide and centered. The sidebar lists chats newest first in Today, Yesterday, Previous 7 days and
Older, on the rail; each has a menu to rename or delete it, and the open one is tinted with a
filled ring. On phones the sidebar is a
drawer over a dimmed chat. Settings open as a drawer from the right (a bottom sheet on phones).

- **The welcome.** A new chat shows the display line "What should we build?", one serif line on what
  Veyra is, and four starter questions on the rail, each with your jade ring, which fills as you point
  at it: the log before it begins, not a row of pills. Before a service is chosen, the starters give
  way to the service choice.
- **Replies are written as they come.** The reply grows in place with a small jade block at its end,
  and the composer's Send turns into Stop. Replies are formatted: headings, lists, quotes, tables
  with a hairline grid, inline code on fog, and code blocks as evergreen slabs with the language
  name, a Copy button and colours from the dark token set.
- **Actions sit under the message, quiet until hovered** (always shown on phones and on the last
  reply): Copy and Edit under your messages, Copy and Ask again under Veyra's last reply, Try again
  after a request that failed or was stopped. Editing turns the bubble into a box in place; sending it
  replaces that question and everything after it.
- **The composer** is one paper panel with 24px corners on a hairline, which turns jade ink while
  you type; it sits in the page and casts no shadow. Images arrive with +, a drop or a paste and
  wait above the text as 64px thumbnails with a remove button. Below the text sit + , the picker
  (the service and its model, opening a menu of models, services and the web search switch) and the
  round Send button. When the reader has scrolled up, a round "Jump to latest" button floats above it.
- **Work folds.** The fold is closed until the owner opens it, even while Veyra works: its head
  counts the seconds and the commands run ("Working 0:12", "Ran 2 commands"), and once the reply is
  written it reads "Worked for 40s" (time spent waiting for your approval doesn't count). A command
  request waiting for an answer shows below the closed fold, never inside it. A fold the owner
  opened or closed stays that way. Open, its head stays at the top while the steps scroll under it,
  with a hairline beneath, so it closes from anywhere; closed there, it keeps its place and the reply
  comes up under it.
- **Auto-approve** (Settings → Commands) runs each new command request at once, in every chat,
  until Veyra restarts; it is never saved. Turning it on asks first, in a dialog that says what it
  allows; turning it off doesn't. While it is on, a resin line at the top of the composer says
  "Auto-approve is on" with Turn off. Each request it ran stays in the fold as a resin slip that
  ends "Auto-approve ran them."

On/off settings are switches that save as soon as they flip: no Save button, nothing added to the
log. The track sits on the right and fills jade ink when on (resin for Auto-approve, a standing
permission); a small line under the name says On or Off. While a switch saves it dims but keeps focus. When it can't change yet (Veyra is working, or a
command request waits), it dims with a moss line saying why. A failed save leaves it as it was, with
a short rust line under it.

## Sign-in and sources

- **Sign-in by paste.** Every subscription's sign-in link works on any device, and Veyra never opens
  a browser itself. The setup entry keeps its Continue button and adds a box under a hairline: a sans
  label naming what to paste, a mono input, because the content is a code or an address, and an
  evergreen "Finish sign-in" button. Claude and Gemini end with a code ("Sign-in code from Google").
  ChatGPT's last page returns to the computer running Veyra, where it finishes on its own; anywhere
  else that page doesn't load, so the box asks for its address ("Address of the page that didn't
  load"). A problem appears under the row in rust, in plain words, and clears as the owner types.
  Only the newest box shows while that sign-in waits. What is pasted never enters the log.
- **Waiting is never blank.** Until a sign-in's link exists (the official client may be downloading
  for a minute or two), its Continue button stands dimmed in place with a moss line under it saying
  what Veyra is doing: "Downloading Claude Code: 48 of 112 MB", "Starting Claude sign-in…". The
  numbers use tabular figures so they don't jitter. The changing count is the only sign of life: no
  spinner, per the motion rule below.
- **Sources** sit under the reply that used them: the pages as jade-ink links with their host, then,
  for replies grounded in Google Search, a row of 6px chips with the suggested searches, led by
  "Google Search suggestions". Google's terms require the row; keep it plain and keep each chip a link
  to that search.

## Access

Veyra's sign-in page is `web/sign-in.html`, styled from `chat.css`.

- **Sign-in** is one narrow paper panel on fog: the display title "Sign in to Veyra", one serif line
  saying where the password comes from, then a password field with an evergreen "Sign in" button
  beside it (stacked on phones). Problems appear under the row in rust and say what happens next
  ("After 2 more wrong tries, sign-in locks for 5 minutes"). When no password is set, the same panel
  becomes "Set Veyra's password": a serif line saying every browser will sign in with it and that it
  should be set now, two stacked password fields and an evergreen "Set password" button. The note
  under the panel says how long the browser stays signed in.
- **Settings → Keys and access** lists Change password (its moss line says every browser signs in with
  it, or how long sign-in stays locked) and Sign out, styled like the rows around it. Every browser
  sees the same rows.

Motion: the only unprompted animation is a new version band unfolding once when it arrives; a reply
being written grows as text arrives, which is content, not decoration. Panels, menus and folds may
animate when the owner opens them. Everything respects `prefers-reduced-motion`.
