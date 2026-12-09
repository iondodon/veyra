# Veyra interface design

Veyra is a personal agent that lives on its owner's computer and rewrites its own code when asked.
Every change becomes a new version (a Git commit), and every shell command waits for the owner's
approval unless they turn on auto-approve. One person uses it, on desktop and phone, mostly to talk,
approve commands, and check that the new version works.

The interface is that person's **working log with Veyra**. Follow these rules when adding pages or features.

## Principles

1. **The log is the product.** Chat is one thread of typed entries. A rail runs down the left of the
   thread, and its marker says what kind of entry each one is: your request (jade ring), Veyra's reply
   (the folded-V mark), a command (evergreen square), a permission request (resin diamond), a note
   (grey dash), or an error (rust disc). Any future chronological list should reuse the same rail.
2. **Two voices, no bubbles.** You speak in the sans face; Veyra answers in the serif.
3. **Boldness in one place: new versions.** When Veyra restarts as a new version, the thread passes
   through an evergreen band carrying the version id and the release notes. Nothing else gets a dark,
   full-width treatment.
4. **Permission is resin.** Anything that will run on the computer appears in a resin slip that lists
   the exact commands. Its buttons name the action: "Run 2 commands", "Don't run".
5. **Plain words.** Sentence case everywhere. No eyebrow labels, no all-caps labels, no middle-dot
   meta strings, no arrows appended to buttons. Monospace is only for commands, output and code.

## Tokens

| Name | Hex | Use |
|---|---|---|
| Evergreen | `#142F2A` | Headings, primary buttons, version bands |
| Fog | `#E9EFEB` | App ground |
| Paper | `#F8FAF7` | Panels, inputs, the composer |
| Jade | `#36B995` / ink `#1B7A60` | Live status, focus ring, your markers; ink for links and text |
| Mint | `#9AEBD4` | Only on evergreen |
| Resin | `#D9962B` / ink `#5C3A00` / wash `#FAEED4` | Permission requests and auto-approve |
| Rust | `#A3402A` / wash `#F6E4DE` | Errors and destructive actions |
| Moss | `#53635B` | Secondary text |

Type (bundled in `agent/web/fonts`, SIL Open Font License):

- **Noto Sans Condensed Bold**: display only: the welcome line, version bands, dialog and panel titles.
- **Noto Serif**: Veyra's voice and longer explanations, 17px on 1.65 line height, at most about 70 characters per line.
- **Noto Sans**: the interface and your messages.
- **JetBrains Mono**: commands, output and code.

Scale: 13, 14, 16, 17, 20, 25, 31, 39, 49px. Corners grow with the size of the thing: 6px for chips,
10px for controls and slips, 16px for panels. Panels have a 1px line and no shadow; only floating
layers (settings drawer, menus) cast one.

## Layout

```
Wide                                                    Phone
┌──────────────────────────────────────────────────┐    ┌──────────────────┐
│ V Veyra  version d633fd0               ● Connected│    │ V Veyra       ●  │
├──────────────────────────────────────────────────┤    ├──────────────────┤
│           ┃ What should we build?                │    │┃ request (sans)  │
│           ○ your request (sans)                  │    │V reply (serif)   │
│           V Veyra's reply (serif)                │    │■ $ command       │
│           ■ $ command / output slab              │    │◆ resin slip      │
│           ◆ resin slip: Run 2 commands           │    │██ version band ██│
│  ████████ Veyra is now version d633fd0 ███████   │    ├──────────────────┤
├──────────────────────────────────────────────────┤    │ [ message ][Send]│
│           [ message Veyra…              ] [Send] │    │ service  Settings│
│           Claude subscription, sonnet  Settings  │    └──────────────────┘
└──────────────────────────────────────────────────┘
```

Text is left-aligned. The thread column is at most 46rem wide and centered. The slim top bar holds the
logo, the running version and the connection. If a second page is ever added, give the top bar text
links, with the current page underlined in evergreen. Settings open as a drawer from the right (a
bottom sheet on phones).

On/off settings are switches that save as soon as they flip: no Save button, nothing added to the
log. The track sits on the right and fills jade ink when on; a small line under the name says On or
Off. While a switch saves it dims but keeps focus. When it can't change yet (Veyra is working, or a
command request waits), it dims with a moss line saying why. A failed save leaves it as it was, with
a short rust line under it.

## Sign-in and sources

- **Sign-in by code.** When a sign-in link works on any device (Claude, Gemini), the setup entry keeps
  its Continue button and adds a sign-in code box under a hairline: a sans label naming who shows the
  code ("Sign-in code from Google"), a mono input, because the content is a code, and an evergreen
  "Finish sign-in" button. A problem appears under the row in rust, in plain words, and clears as the
  owner types. Only the newest box shows while that sign-in waits for its code. The code never enters
  the log. ChatGPT, whose link finishes only on the computer running Veyra, has no box.
- **Waiting is never blank.** Until a sign-in's link exists (the official client may be downloading
  for a minute or two), its Continue button stands dimmed in place with a moss line under it saying
  what Veyra is doing: "Downloading Claude Code: 48 of 112 MB", "Starting Claude sign-in…". The
  numbers use tabular figures so they don't jitter. The changing count is the only sign of life: no
  spinner, per the motion rule below.
- **Sources** sit under the reply that used them: the pages as jade-ink links with their host, then,
  for replies grounded in Google Search, a row of 6px chips with the suggested searches, led by
  "Google Search suggestions". Google's terms require the row; keep it plain and keep each chip a link
  to that search.

## Access and recovery

Veyra's sign-in page is `web/sign-in.html`, styled from `chat.css`. The supervisor serves recovery and
its own sign-in page on port 3001 from `supervisor/page/`, with the same tokens and system font stacks,
because they must work when the agent can't start. Both sign-in pages share one layout.

- **Sign-in** is one narrow paper panel on fog: the display title ("Sign in to Veyra", or "Sign in to
  recovery" on the supervisor's), one serif line saying where the password comes from, then a password
  field with an evergreen "Sign in" button beside it (stacked on phones). Problems appear under the row
  in rust and say what happens next ("After 2 more wrong tries, sign-in locks for 5 minutes"). When no
  password is set, the same panel becomes "Set Veyra's password" (or "Set the recovery password"): a
  serif line saying every browser will sign in with it and that it should be set now, two stacked
  password fields and an evergreen "Set password" button. The note under the panel says how long the
  browser stays signed in.
- **Recovery** has the top bar's text links, Open Veyra (to port 3000 of the same computer) and
  Recovery, with the current page underlined in evergreen. Sign out sits at the far right after the
  agent's status, as quiet as the links; it ends only recovery's session. Below 360px the logo mark
  alone stands for Veyra, so the bar stays on one line. The page says its password is separate from
  Veyra's.
- **Settings → Keys and access** lists Change password (its moss line says every browser signs in with
  it, or how long sign-in stays locked), Sign out, and Recovery as a link to the recovery port, styled
  like the rows around it; its moss line says it asks for the recovery password. Every browser sees the
  same rows.

Motion: the only unprompted animation is a new version band unfolding once when it arrives. Panels
may animate when the owner opens them. Everything respects `prefers-reduced-motion`.
