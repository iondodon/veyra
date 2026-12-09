# Recovery pages design

The supervisor serves two pages on its own port (3001 unless `VEYRA_RECOVERY_PORT` says otherwise),
from `supervisor/page/`: recovery and its sign-in. The owner opens them when the agent is broken,
often from a phone, so they are calm, plain and complete on their own. They must work while the
agent can't start, so they load nothing from outside `supervisor/page/`: no bundled fonts, no
scripts or styles from anywhere else, and they never link to the agent.

## Principles

1. **One job per page.** Recovery shows where the agent stands and the ways back; sign-in asks for
   the recovery password. Nothing else.
2. **Say what happens next.** Every state, error and confirmation names the next step: "Retry
   startup, or go back to the last working version", "After 2 more wrong tries, sign-in locks for 5
   minutes".
3. **Changes to code ask first.** Discarding and restoring open a dialog that lists the affected
   files and says what is kept. Restoring shows them on a resin slip. Discarding loses work, so its
   rust button turns on only after a checkbox.
4. **Plain words.** Sentence case everywhere. No eyebrow labels, no all-caps labels, no middle-dot
   meta strings, no arrows appended to buttons. Monospace is only for versions, file names and output.

## Tokens

| Name | Hex | Use |
|---|---|---|
| Evergreen | `#142F2A` | Headings, primary buttons, the logo |
| Fog | `#E9EFEB` | Page ground |
| Paper | `#F8FAF7` | Panels and inputs |
| Jade | `#36B995` / ink `#1B7A60` | Running status, the focus ring; ink for text |
| Mint | `#9AEBD4` | Only on evergreen |
| Resin | ink `#5C3A00` / wash `#FAEED4` | The slip in the restore dialog |
| Rust | `#A3402A` / wash `#F6E4DE` | Errors, failed status and destructive actions |
| Moss | `#53635B` | Secondary text |

Type comes from system stacks, led by the Noto families when the computer has them: a condensed bold
sans for titles, a serif for the one or two lines that explain, a sans for the interface, and a
monospace for versions, file names and output.

Scale: 13 to 15px for the interface, 17px for serif lines, 22px for the logo, 25, 31 and 39px for
titles. Corners grow with the size of the thing: 10px for controls and slips, 16px for panels.
Panels have a 1px line and no shadow; only the dialog casts one.

## Pages

- **Top bar.** The logo and "Veyra recovery" on the left. On recovery, the agent's state (a jade,
  grey or rust dot with a short label; the dot alone on phones) and a quiet moss Sign out sit on the
  right. Sign out ends only this browser's recovery session and lands on sign-in.
- **Sign-in** is one narrow paper panel on fog: the display title "Sign in to recovery", one serif
  line saying where the password comes from, then a password field with an evergreen "Sign in"
  button beside it (stacked on phones). Problems appear under the row in rust and say what happens
  next. When no password is set, the same panel becomes "Set the recovery password": a serif line
  saying it should be set now, two stacked password fields and an evergreen "Set password" button.
  The note under the panel says how long the browser stays signed in.
- **Recovery** is one paper panel: a display title saying where the agent stands ("Veyra is
  running", "Veyra couldn't start"), a serif line saying what to do, a short rail from the last
  working version to the current one (and any uncommitted agent files), then the actions: an
  evergreen "Use last working version", "Retry startup", and a rust "Discard uncommitted changes"
  only when there are some. Recent output folds away under the actions. A footnote says the page has
  its own password and works even when the agent can't start.

Motion: nothing moves unprompted; the page only updates its text as the agent's state changes. The
dialog rises briefly when it opens. Everything respects `prefers-reduced-motion`.
