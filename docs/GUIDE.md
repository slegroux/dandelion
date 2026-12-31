# Dandelion guide

The full reference: setup, every feature, and how the pieces fit. For the short
version, see the [README](../README.md).

- [The core idea](#the-core-idea)
- [What's here](#whats-here)
- [Quick start](#quick-start)
- [Setup](#setup)
- [The bundled kernel server](#the-bundled-kernel-server)
  - [Run it like a Mac app](#run-it-like-a-mac-app)
  - [How cells run, compared with Jupyter](#how-cells-run-compared-with-jupyter)
  - [Connecting to a SolveIt server](#connecting-to-a-solveit-server)
- [Two dependency groups: the server vs your coding stack](#two-dependency-groups-the-server-vs-your-coding-stack)
- [Models & API keys](#models--api-keys)
  - [Which tools the AI may use](#which-tools-the-ai-may-use)
- [Use it](#use-it)
  - [Editable cells](#editable-cells)
- [Your work is saved](#your-work-is-saved)
- [Building a Python library from your dialogs](#building-a-python-library-from-your-dialogs)
  - [Step by step](#step-by-step)
  - [How it works](#how-it-works)
- [Reading papers (and web pages)](#reading-papers-and-web-pages)
  - [Or step through it, the way Jeremy Howard does](#or-step-through-it-the-way-jeremy-howard-does)

## The core idea

A **target** is just the server URL the client points at, so "laptop vs H100" is
a dropdown, not a different setup:

```
┌──────────────┐      kernel → http://localhost:5055                 (laptop)
│ Dandelion UI │ ───► h100   → http://localhost:5101 ⇢ SSH ⇢ H100:5001
└──────────────┘      (the H100's port is tunnelled to localhost,
                       so it never touches the public internet)
```

Same UI, same client code, every target. The only difference is the active
profile in `targets.yaml`.

## What's here

| File | Purpose |
|------|---------|
| `targets.yaml`        | Define the `kernel`, `local` and `h100` targets (URL, token, SSH) |
| `dandelion/targets.py` | Load/resolve profiles (token from env, graceful if unset) |
| `dandelion/tunnel.py`  | Open/close the SSH tunnel to the H100, wait until live |
| `dandelion/doctor.py`  | Diagnose connection/setup (DNS, port, token, `/test_route`) |
| `dandelion/client.py`  | One `connect()` over the bundled kernel, `solveit_client`, and an in-memory mock |
| `dandelion/app.py`     | The web UI (FastHTML), styled like the Claude desktop app |
| `dandelion/cli.py`     | `python -m dandelion.cli targets / doctor / up / serve` |

The mock fallback means the UI runs **with no server at all** — handy for
trying the interface or developing it away from the H100. When a real target is
reachable it talks to it directly.

## Quick start

The only prerequisite is [uv](https://docs.astral.sh/uv/) — it manages Python and
every dependency for you, so you never touch `pip` or a venv by hand.

```bash
# 1. install uv (once)
curl -LsSf https://astral.sh/uv/install.sh | sh

# 2. get the repo
git clone https://github.com/slegroux/dandelion.git && cd dandelion

# 3. install EVERYTHING up front — the base app, the kernel's numpy/torch/… stack,
#    `paper` (marker — REQUIRED to open PDFs: structure, sections, equations,
#    figures), and `web` (trafilatura) for clean web-page → markdown. This is
#    the step that's easy to skip: the app runs without it, but the kernel
#    server won't start, the UI silently falls back to the in-memory mock (so
#    your saved dialogs don't load), and PDFs won't open at all. torch is
#    large — let it finish once.
uv sync --extra kernel --extra paper --extra web

# 4. run it (needs `just` — `brew install just`). Starts the kernel server AND the
#    web UI in the background, then opens the browser:
just start        # → kernel on :5055, UI on http://localhost:8000  (stop: just stop)
```

No `just`? Run the two processes yourself in two terminals:

```bash
# terminal 1 — the kernel server (executes your code)
uv run --extra kernel python -m server.kernel_server --port 5055
# terminal 2 — verify the connection, then launch the UI
uv run python -m dandelion.cli doctor kernel     # every check should pass
DANDELION_TARGET=kernel uv run python -m dandelion.cli serve   # → http://localhost:8000
```

**Is it live?** Look at the LED in the top-right: **green** = the UI reached the
kernel (your dialogs load, code runs for real); **amber** = it fell back to the mock
(only the `demo/welcome` dialog, nothing executes). Amber almost always means the
kernel server on `:5055` isn't up — check `~/Library/Logs/Dandelion/kernel.log`
and run `uv run python -m dandelion.cli doctor kernel` to see exactly what's missing.

## Setup

This project uses [uv](https://docs.astral.sh/uv/). Install it once
(`curl -LsSf https://astral.sh/uv/install.sh | sh`), then you never run `pip`
or manage a venv by hand — `uv run` reads `pyproject.toml`, creates the venv, and
installs deps on first use.

```bash
# H100 token (your _solveit cookie value; see solveit_client README to grab it)
export SOLVEIT_H100_TOKEN='...'
```

Edit `targets.yaml` and set the `h100.ssh.host` to your H100 (an entry in
`~/.ssh/config`, or `user@1.2.3.4`).

### Signing in to Claude

The **Claude** models in Ask AI run through the `claude` CLI on your Claude Pro or
Max plan, so they bill the plan, never API credits. Install
[Claude Code](https://claude.com/claude-code), then sign in once:

```bash
claude auth login      # opens the browser
claude auth status     # "loggedIn": true
```

**Make the sign-in last.** `claude auth login` keeps a short-lived session that the
CLI renews in the background. A renewal can fail, for example when several
`claude` processes renew at once, and Ask AI then answers
`[Claude (Max plan) error: Failed to authenticate: OAuth session expired and could
not be refreshed]` until you sign in again. A long-lived token avoids renewals:

```bash
claude setup-token     # opens the browser once, prints a token (sk-ant-oat01-…)
# keep it in the Keychain rather than in a dotfile; a bare -w at the end prompts
# for the token, so it stays out of your shell history:
security add-generic-password -U -a "$USER" -s claude-oauth-token -w
```

The `claude` CLI uses the token when `CLAUDE_CODE_OAUTH_TOKEN` is set in its
environment, and Dandelion passes its own environment on. So the variable has to
be set where **Dandelion's servers start**, not only in your terminal:

| You start Dandelion with | Put the line below in |
|---|---|
| `just start`, `just dev`, a terminal, a script or a coding agent | `~/.zshenv` (zsh reads it for every shell; `~/.zshrc` only for interactive ones) |
| `Dandelion.app` | `~/.secrets.env` (apps opened from the Finder read no shell files; the launcher sources this one) |

```bash
[ -n "${CLAUDE_CODE_OAUTH_TOKEN-}" ] || export CLAUDE_CODE_OAUTH_TOKEN="$(security find-generic-password -s claude-oauth-token -w 2>/dev/null)"
```

The token then applies to every `claude` you run, Claude Code in your terminal
included, which is usually what you want. Over SSH the Keychain is locked and the
variable stays empty; `claude` then falls back to `claude auth login`.

Then restart Dandelion, from a **new** terminal (or after `source ~/.zshenv`):
`just stop && just start`. Servers already running keep the environment they
started with, and so does a terminal opened before the edit. With `Dandelion.app`,
run `just stop`, then open the app again: it skips servers that are already up.
**⚙ Settings** shows `✓ long-lived token set` once the servers have it. Settings
can't tell whether the token still works; if Ask AI answers
`Failed to authenticate. API Error: 401 OAuth access token is invalid`, the token
has expired or been revoked: run `claude setup-token` again and store the new one
with the same `security` command.

## The bundled kernel server

Code runs on a small **kernel server** that ships with Dandelion and genuinely
executes Python. It's the fastest way to see the interface go *live* (green LED)
end-to-end:

```bash
# one command — start the kernel server AND the UI together (Ctrl+C stops both):
just dev        # → kernel on :5055, UI on http://localhost:8000

# …or the two steps by hand:
# terminal 1 — start the kernel server (--extra kernel adds numpy/torch/etc.)
uv run --extra kernel python -m server.kernel_server --port 5055
# terminal 2 — verify and launch
uv run python -m dandelion.cli doctor kernel      # -> all checks pass
DANDELION_TARGET=kernel uv run python -m dandelion.cli serve
```

> `just dev` needs [`just`](https://github.com/casey/just) (`brew install just`).
> `just dev` runs in the **foreground** (Ctrl+C stops). To run it like a service,
> use the background pair **`just start`** / **`just stop`**. Run `just` to see all
> recipes (`start`, `stop`, `dev`, `app`, `kernel`, `ui`, `test`, `doctor`).

### Run it like a Mac app

`just app` builds a double-click **`Dandelion.app`** launcher: it starts the
kernel server and the UI (if not already running), then opens the browser to the
app; the servers keep running after that (stop them with `just stop`). Drag it to `/Applications` and
your Dock. It's a thin launcher around the same servers (not a native wrapper),
so it stays light; logs go to `~/Library/Logs/Dandelion/`. Re-run `just app`
if you move the project (the path is baked into the bundle). To stop everything
from the terminal: `just stop`.

The LLM SDKs (anthropic/openai/zai-sdk) are in the base install, so Ask AI works
as soon as you add a key in Settings — no extra flag needed.

The bundled `kernel` target (`backend: kernel` in `targets.yaml`) runs real Python
in a persistent per-dialog namespace — variables carry across cells, just like a
notebook. On the **H100**, run the same server there and `uv run python -m dandelion.cli up h100`
tunnels it back.

> **Security.** `/exec` runs arbitrary code, so the kernel server is secure by
> default: on loopback it's open (local dev), but it **refuses to bind a
> non-loopback host without `--token`** (or `DANDELION_KERNEL_TOKEN`), after which
> every request must carry a matching `_solveit` cookie. The H100 flow keeps it on
> `127.0.0.1` and reaches it through the SSH tunnel, so no token is needed; only
> pass `--token` if you expose the port directly. The UI server
> has no login, so it answers only this machine: a request from another address gets a
> 403, even with `DANDELION_HOST=0.0.0.0`. The one exception is your own tailnet, when
> `DANDELION_TRUST_TAILNET=1` is set.

### How cells run, compared with Jupyter

The bundled kernel is not IPython. It runs each cell with Python's own `exec()`,
in the dialog's namespace, and code written for Jupyter mostly works, with these
differences:

| | Jupyter (ipykernel) | Dandelion's bundled kernel |
|---|---|---|
| Where a cell runs | IPython, on the kernel's main thread | `exec()` on a worker thread, one per run; never the main thread |
| What shows inline | the last expression, and `display()` anywhere in a cell | the last expression's value, plus any open matplotlib figures; there is no `display()` |
| Rich output | the IPython display protocol, ipywidgets | `_repr_png_`, `_repr_jpeg_`, `_repr_svg_`, `_repr_html_`, plus `_repr_audio_wav_` for sound (Dandelion's own hook); HTML that carries scripts runs in a closed-off frame, without network |
| Sound | `IPython.display.Audio` (rendered as HTML) | an object whose `_repr_audio_wav_` returns a base64 WAV, or `IPython.display.Audio`; it keeps playing while other cells run |
| Animations | the animation's HTML, if you ask for it | a matplotlib animation as the last line plays as a video (a GIF where `ffmpeg` isn't installed) |
| Magics, `!shell`, top-level `await` | yes | no |
| Run a second cell meanwhile | queued | queued ("Waiting to run", with a button to take it out); an error or Stop drops the cells still waiting, and says so |
| Run all | queues every cell, stops at an error | the same; a bar over the cells shows how far it is, with a Stop |
| Close the page during a run | the output is lost | the run goes on, its output is saved, and the queued cells follow |
| Stop | an interrupt signal to the main thread | a `KeyboardInterrupt` raised in the cell's thread; it lands at the next Python step, so a call blocked inside C code finishes first |

What this means for your code:

- **Return what you want shown** as the cell's last line, rather than calling `display()`.
- **Libraries that need the main thread** (macOS windows and GUI toolkits) can't
  open a window from a cell. Run that work in a separate process and bring the
  result back. [Kiln](https://github.com/slegroux/kiln) does this for you: after
  `uv sync --inexact --extra kiln` (Apple Silicon Macs; free for noncommercial use), `kiln.show`
  and `kiln.listen` show a sketch's frames and sound in the cell, and `kiln.launch`
  opens it live in a window. ⋯ → Restart Python closes the windows its dialog opened.
- **Long waits stay stoppable** if they poll in short steps (`queue.get(timeout=0.1)`
  in a loop) instead of one long blocking call.

This describes the bundled `kernel` backend. A SolveIt server runs cells its own way.

### Connecting to a SolveIt server

The kernel server speaks the same API as Answer.AI's `solveit_client`, so
Dandelion can also talk to a SolveIt server: install the `solveit` extra and point
the `local` or `h100` target at it (`backend: solveit`). `solveit_client` defaults
to `http://localhost:5001` and accepts a dummy token on localhost; for a hosted
instance, set the target's `url` to it and drop the SSH tunnel.

## Two dependency groups: the server vs your coding stack

Dandelion keeps two kinds of dependency apart, because they serve different jobs:

- **The server** (base install) — what *runs* dandelion: FastHTML, uvicorn, the
  markdown/code renderers, and the AI SDKs. Light by design.
- **The coding environment** (`kernel` extra) — what your *notebook code* imports:
  numpy, pandas, matplotlib, scikit-learn, scipy, torch. Kept separate because
  torch is large, and because the kernel server is a standalone HTTP process —
  this stack belongs wherever the kernel actually runs.

| Extra | Installs | Where it belongs |
|-------|----------|------------------|
| (base) | FastHTML, uvicorn, mistune, pygments, AI SDKs | wherever the **app** runs |
| `kernel` (alias `ml`) | numpy, pandas, matplotlib, scikit-learn, scipy, torch | wherever the **kernel** runs |
| `paper` | marker-pdf | app, for high-quality PDF → markdown |
| `web` | trafilatura | app, for clean web-page/blog → markdown |
| `solveit` | solveit_client | app, to connect to a SolveIt server |
| `all` | kernel + paper + web + solveit + nbdev | a full local workstation |

```bash
# one machine, one venv: give the kernel the coding stack
uv run --extra kernel python -m server.kernel_server --port 5055
```

Because the kernel talks to the app over HTTP, you can also **separate the
environments entirely**: run the kernel server in its own venv (or on the H100)
with `[kernel]` installed, and keep the app's venv lean — the app never imports
torch, only the kernel does. (This is exactly the laptop-app ↔ H100-kernel split.)

matplotlib defaults to the headless `Agg` backend on the server, so
`plt.savefig(...)` works without a display.

## Models & API keys

The default **Codex CLI** model uses your installed `codex` command at `high`
reasoning, on the model Codex recommends for your account (or the one set in your
Codex config), so it needs no Dandelion API key. Open the **⚙ Settings** page (gear, top-right) to paste API
keys for the direct SDK providers — Anthropic (Claude) and Zhipu (GLM). Keys are stored in
`~/.config/dandelion/secrets.json` (chmod 600, gitignored); an environment
variable of the same name always overrides the file.

To choose the model Dandelion starts on, set **Settings → Default model**. It is kept in
`~/.config/dandelion/settings.json` on this computer, wins over `default_model` in
`targets.yaml`, and is included in backups. The picker under the text box changes the model
until the next restart.

The picker follows your accounts. Dandelion asks each provider which models your
sign-in or key can use (it sends no prompt, so this uses none of your plan), lists those
with their current version, and leaves out the ones you can't use. A new model shows up by
itself: the list is asked for at start, every few hours, when you open Settings and when you
save a key. Earlier versions are at the end of the list, at `high`; for another effort, add
the id to `targets.yaml`, such as `claude-opus-5-5-low`. If a provider can't be asked, the
names in `targets.yaml` are shown as they are.

The Claude models come in two groups:

| In the picker | Runs on | Version |
|---|---|---|
| **Claude · …** | your Claude subscription, through Claude Code | the one named; the entries at the top move to a new version when your plan and your `claude` command have it (`claude update`) |
| **Claude API · …** | an `ANTHROPIC_API_KEY`, billed per token | the one named |

### Which models see images

Plots and other image outputs reach the AI on the **Claude CLI** models only: up
to the 5 newest (or pinned) PNG or JPEG outputs, each at most 8000 px and 3.5 MB;
SVG is skipped. Mute and Pin work as they do for text. The **Codex CLI** is
text-only: it sees the code and text around an image but not the image, and the
reply starts with a one-line note saying how many were not sent. The Claude API
and GLM models are text-only too, without that note.

### Which tools the AI may use

The Claude CLI Ask AI routes run as a `claude` agent, so they *could* have the
full tool set. What they may and may not do is declarative — one file,
`~/.config/dandelion/tools.json` (override with `DANDELION_TOOLS`). The
Codex CLI route stays read-only at the filesystem/shell layer and gets only the
notebook-cell MCP tools described below.

```json
{
  "allow": ["WebSearch", "WebFetch"],
  "deny":  ["Write", "Edit", "Bash"]
}
```

The **defaults** (no file needed) keep the AI a thinking partner: **web research
is allowed**, so the AI can ground answers in current facts instead of its
training cutoff — while the **executor's hands are denied** (`Write`/`Edit`/`Bash`:
running code or working off-screen is your job, not the AI's). Edit the lists to
taste; set `"deny": []` to fully open it up. The cell-editing tools are wired
separately (they need the local MCP server) and gated by `DANDELION_CELL_TOOLS`.

## Use it

```bash
# 1. (remote only) open the tunnel to the H100 in one terminal
uv run python -m dandelion.cli up h100

# 2. check a target is healthy
uv run python -m dandelion.cli doctor h100

# 3. launch the UI on that target (on a laptop: DANDELION_TARGET=kernel)
DANDELION_TARGET=h100 uv run python -m dandelion.cli serve   # http://localhost:8000
```

One server per data folder: `serve` refuses to start while another Dandelion
server uses the same `DANDELION_DATA`, because two would overwrite each other's
dialogs. For a second server, give it its own folder and port, e.g.
`mkdir -p /tmp/dandelion-test && touch /tmp/dandelion-test/.dandelion-store && DANDELION_DATA=/tmp/dandelion-test DANDELION_PORT=8002 DANDELION_TARGET=kernel uv run python -m dandelion.cli serve` (the marker file lets a new folder save).

In the UI, the top-right dropdown switches between `kernel`, `local` and `h100`. A green LED =
live server; amber = running on the mock (with a banner telling you why).

### Editable cells

Every message is a live cell, like a notebook:

- **Rendered by default, click to edit** — notes show as **markdown**, code as
  **syntax-highlighted** Python, prompts show their question + the AI's markdown
  answer. Click any cell to drop into a raw editor; **Save/Run/Ask** commits,
  **Cancel** discards. All rendering and highlighting is server-side (mistune +
  Pygments) so it works offline, no CDN.
- **Run / re-run** — hover a cell for **Run**, **＋** (insert a cell) and **⋯**
  (everything else: change type, what the AI sees, copy, delete), or press **Cmd/Ctrl+Enter** while editing. Code re-executes in the
  persistent kernel namespace; an *Ask AI* cell re-asks with the edited prompt.
- **Errors** show the line that failed, how the code got there (also through functions
  from earlier cells), and the error itself last.
- **Folders** keep dialogs together in the sidebar. The folder icon next to **Dialogs** makes
  one, with a first empty dialog in it (a folder exists while it holds a dialog), and the **+**
  on a folder adds a dialog there. To move a dialog, drag it onto a folder, or choose
  **Move to folder…** in its **⋯** menu and pick one or type a new name. For several, Shift- or
  ⌘-click them, or choose **Select several** in the **⋯** menu. A folder's own **⋯** menu
  renames, moves or deletes it, and it can be dragged onto another folder.
- **A new dialog names itself** after its first question or a note's first heading
  (`why-does-attention-scale`), in the folder it is in. Until then it is called `dialog-1` or
  `untitled`. It happens once, and never to a name you gave. To change it, edit the title at
  the top, or choose **Rename** in its **⋯** menu.
- **Recent** lists the five dialogs changed last.
- **Deleting a dialog** (its **⋯** menu in the sidebar, or `Cmd`/`Ctrl`+`Backspace` for the
  highlighted one, or for all those selected) asks first and can be undone: **Undo** stays at
  the top of the page for 10 minutes, or until Dandelion restarts.

Edits and runs swap only the conversation (via htmx), so re-running a cell never
reloads the whole page.

#### Collapsible sections

A **note that starts with a markdown heading** (`#`, `##`, …) becomes a section
header with a **▾ caret**: click it to fold every cell beneath it, down to the
next heading of the **same or higher level** (so collapsing a `#` folds its `##`
subsections too). The header shows an **"N hidden"** pill, and the collapsed state
is **remembered per dialog**. Folding is **view-only** — hidden cells still run
and still count toward the AI context (use **Mute** to drop a cell from context).

#### Link to any cell

Every cell has a stable id, and you can link to it. Hover a cell
and choose **⋯ → Copy link** to copy its **`#_<id>` anchor** (that's exactly the
string you paste to reference it — the copy button *is* the id-getter, so you
never hunt for one).

Two ways to write a link in a note or AI prompt:

- **Bare reference** — type **`#_<id>`** and it becomes a clickable link.
- **Markdown link with your own label** — `[jump to the setup](#_<id>)`, the
  ordinary markdown syntax you already know.

Either way, clicking a **same-dialog** link scrolls to that cell in place (with a
brief highlight) — no reload, and it won't trip the cell's click-to-edit. Prefix a
dialog path — **`#folder/dialog/_<id>`** or `[label](#folder/dialog/_<id>)` — to
link **across dialogs**: clicking opens that dialog at the cell. References inside
code blocks are left alone, so a `#`-comment in your Python isn't turned into a
link, and ordinary links (`[docs](https://…)`, `[heading](#section)`) are
untouched. Because the AI sees each cell tagged with its id, it can drop these
references into its answers too — "as we set up in `#_a1b2c3d4`…" becomes a real
link. This is the substrate for treating your dialogs as a **linked, navigable
knowledge base**.

#### Keyboard shortcuts (Jupyter-style)

The notebook has a **command mode** and an **edit mode**, like Jupyter:

| Key | Action |
|-----|--------|
| `Enter` | enter edit mode on the selected cell |
| `Esc` | leave edit mode back to command mode (no edits lost); a note or an AI answer is saved |
| `↑` / `↓` or `k` / `j` | select the previous / next cell |
| `a` / `b` | insert a cell of the same type above / below (the ＋ menu offers the others) |
| `y` / `m` / `i` | convert the cell to **code** / **note** (markdown) / **Ask AI** |
| `dd` | delete the selected cell |
| `z` | undo the last delete |
| `Cmd`/`Ctrl`/`Shift`+`Enter` | run the cell |
| `Cmd`/`Ctrl`+`Backspace` | delete the dialog(s) highlighted in the sidebar, when no cell is selected and you aren't typing |

The **selected** cell shows a green bar on its left. Command-mode keys only fire
when no editor or input is focused, so they never interrupt typing. Each cell's
hover toolbar also has a **＋ menu** to insert **Code / Note / Ask AI** above or
below, and **⋯ → Turn into** to change its type — so the shortcuts are
discoverable. Converting a cell keeps its source text (a prompt's question
becomes the new source) and clears any stale output.

Text you are typing stays put when another cell finishes, an answer arrives or you
pin, mute or run something else. If you leave the page with an unsaved cell, the
browser asks first. An unsent message in the box at the bottom is there again when
you come back to that dialog in the same tab. You can keep several dialogs open in
several tabs: each tab acts on the dialog it shows.

#### Code completion

In a code cell, completion suggestions appear **as you type** —
or press **`Ctrl+Space`** to summon them. **`Tab`** (or `Enter`) accepts the
highlighted one; `Esc` dismisses. It's **namespace-aware**: completions come from
the kernel's live state via [jedi](https://github.com/davidhalter/jedi), so after
you run `import numpy as np`, typing `np.ar` offers `arange`; after `df =
pd.read_csv(...)`, `df.` offers its columns and methods. Like Jupyter, it
completes against what you've actually **run** — variables you've typed but not
executed are inferred from the source where possible. Completion needs the
**kernel** backend (it introspects a real namespace); the mock/Claude-only
targets don't offer it, and it's part of the `kernel` extra.

#### The AI sees the notebook

**Stop** next to an answer being written ends it; what has arrived stays, marked "stopped".
It works for the models on your Claude or ChatGPT plan, not for the API-key ones.

An *Ask AI* cell isn't answered in isolation — the
**cells above it** (notes, code, code output, prior Q&A) are sent as context, so
you can ask "what did that return?" or "why is this slow?" and it knows.

To keep within the model's token window, context is managed two ways:

- **Truncation (automatic)** — long outputs are middle-out truncated, and if the
  whole notebook exceeds a budget the **oldest** cells drop first (newest are most
  relevant). Tune with `DANDELION_CTX_OUT_TRUNC` and `DANDELION_CTX_MAX_CHARS`.
- **Hide from AI (manual)** — in each cell's **⋯** menu. Hiding (muting) a cell drops
  it from what the AI sees (it dims, but still runs) — the lever for steering
  context and staying under the limit.

Each cell shows an estimated **token count**, and a live meter at the foot of the
dialog reads out the total context (`AI context ≈ N tokens · M/K cells in`) — so
you can see yourself approaching the limit. **Always include** (⋯ menu) pins a cell,
so it stays in context even when older cells are trimmed.
On every cell but the first, the **⋯** menu also has **Hide all cells above**, to start
fresh from there (always-included cells stay), and **Show all cells above**, which brings
them all back (including cells you hid one by one). A cell's header says when it is
hidden from the AI or always included.

This applies to the bundled **kernel** backend. On a **solveit** target,
the server assembles the dialog context itself.

#### Inject live values into a prompt

Put `` $`expr` `` anywhere in an *Ask AI* prompt and it's replaced with the value
of that Python expression — evaluated against the **live kernel namespace, fresh
each time you send**. So after you run
`df = pd.read_csv(...)`, asking

> Why might `` $`df.shape` `` rows drop to `` $`len(df.dropna())` `` after dropna?

sends the AI the *actual* numbers, not the literal text. It's the same idea as an
f-string, in the prompt: a bare name (`` $`n` ``) injects its current value, and a
full expression (`` $`len(items)` ``, `` $`df.columns.tolist()` ``) is computed on
the spot. Only the text the AI receives is filled in — the cell keeps the raw
`` $`…` `` so it re-evaluates on every re-ask. A lone `$` (e.g. `$5`) is left
alone, and an expression that errors (a typo'd name) becomes a visible
`` [unresolved `…`] `` marker instead of aborting the prompt, so the AI still sees
the rest of your question.

This needs the **kernel** backend (the expression runs in its namespace); the
mock target leaves `` $`…` `` literal, and a **solveit** target does its own
injection server-side. Oversized values are truncated so one big object can't blow
the prompt open.

#### AI modes — learning / concise / standard

The model picker lists the models your sign-ins and keys can use on this computer. A model
that needs another sign-in or key appears once you set it up in **Settings**.

Next to it in the composer is a **mode** dropdown
(**Learning · hints**, **Concise · short**, **Standard · full**) that tunes *how* the AI responds. The
small-steps persona is always on underneath; the mode layers a directive on top:

- **learning** (default) — favours your understanding over a finished answer. It
  asks a short guiding question or gives a hint and leaves room for you to try;
  when you're stuck it shows the smallest unblocking piece and the idea behind it,
  rather than handing over a whole solution. This is the point of the tool.
- **concise** — minimal prose, compact runnable code, no boilerplate or recap.
- **standard** — answers fully, with complete code and explanation when you ask.

The chosen mode is remembered and stored on each prompt (like the model), so a
re-ask uses the mode it was sent with. Switching mode mid-dialog takes effect on
the next turn. On the subscription Claude CLI path a mode change starts a
fresh session so the new directive actually applies (a resumed session can't
rewrite its own system prompt). The Codex CLI path also keeps a conservative
read-only session per dialog when the notebook is append-only; if earlier cells
change, mode/model/tool settings change, or the session can't be resumed safely,
Dandelion starts a fresh `codex exec --json` turn and re-sends the full notebook
context. The notebook stays the source of truth. Works on every backend: the
persona/mode is built app-side and sent as the model's system preamble or prompt
envelope. After installing or changing Codex addons/plugins, start a new dialog
or otherwise force a fresh Codex session if the current dialog is still
resuming.

#### The AI can edit cells

Ask AI doesn't only *answer* — it can **edit the notebook for you**. Ask it to
"fix the bug in **cell 3**," "vectorise this loop," or "add a test below," and it
rewrites the target cell (or inserts a new one) in place; the notebook refreshes
to show the change. It runs through the local
[MCP server](../server/mcp_cells.py) exposing `list_cells` / `update_cell` /
`str_replace` / `insert_cell`. The tools are available to the Codex and Claude
CLI model choices; Codex uses the installed `codex` CLI, while Claude uses your
**Claude Pro or Max subscription** (no API credits) via the `claude` CLI.

**Pointing it at a cell.** Each cell shows a small **number** in its gutter, and
the AI sees that same number — every cell reaches it tagged `n="3" id="…"`. So
you can say "fix cell 3," or just describe it ("the `add` function"), and it
targets the right one without you ever typing an id. Numbers are positional, so
they renumber when you insert, delete, or reorder cells.

It only touches cells when you **explicitly ask**; an ordinary question is still
answered in text. The tools are loopback-only and token-guarded, and active only
on local CLI models (Codex and Claude CLI choices). Set `DANDELION_CELL_TOOLS=0`
to turn them off (e.g. for the leanest time-to-first-token).

#### …but the right hands, not a free-roaming agent

Notice what those cell tools have in common: they edit the **shared notebook you
can see**, and they never *run* code — you still press run yourself. That's
deliberate: the human is the agent; the AI is a thinking partner working in small
steps.

The catch is that the Max-plan path shells out to `claude -p`, which is the full
Claude Code **agent** — so out of the box it *also* has Write/Edit/Bash. Left
alone it does what agents do: writes the whole solution to a scratchpad file and
executes it off-screen, taking the executor's seat you're supposed to hold and
steamrolling the small-steps [persona](../dandelion/claude_cli.py) we append. So
Dandelion launches it with `--disallowed-tools Write Edit Bash`
([dandelion/claude_cli.py](../dandelion/claude_cli.py)). The line it draws: the AI may
make **visible, in-notebook** edits when asked, but it can't run code or work
off-screen. This strips only the *spawned assistant's* hands — your own Claude
Code tools are untouched.

#### Rich output

Code cells render **plots and rich values inline**, not just text: matplotlib
figures are captured as images, and anything implementing the notebook display
protocol (`_repr_html_` for DataFrames, `_repr_png_` for images) renders too. A
trailing `;` suppresses the last expression's value, Jupyter-style.

#### Export a dialog as a folder

The download menu's **Export folder…** opens the macOS folder picker (only when you
use Dandelion on the Mac it runs on) and writes `<dialog>.md`, `<dialog>.ipynb`
and a `<dialog>_files/` folder holding every plot (`.png`, `.jpg`, `.svg`), linked
relatively from the Markdown, so the folder renders with its images on GitHub.
It starts the `.md` with an `<!-- exported by Dandelion -->` marker and refuses to overwrite a
same-named file that lacks it (re-exporting the same dialog is fine).
The plain **Markdown (.md)** download still embeds images inline.

## Your work is saved

Dialogs on the bundled **kernel** backend are persisted to disk — one JSON file
per dialog, in a folder per target at `~/.config/dandelion/dialogs-<target>.d/`
(override the directory with `DANDELION_DATA`). One file per dialog means a sync
conflict (a pCloud "conflicted copy", two Macs) can only ever touch one dialog,
and a save rewrites only the dialogs you changed; a conflicted copy is skipped
with a notice and left where it is. Dialogs marked **Keep local only**, and
the list of their names, live in `dialogs-<target>.local.d/` and
`dialogs-<target>.private` in the same place. If you choose another data folder,
which may sync, they stay out of it, in `private-dialogs/` under
`~/.config/dandelion` on that Mac only; ones an older version left in the folder
are moved out the first time Dandelion opens it there, and `just backup` includes
them either way. A notebook saved by an older version
(`dialogs-<target>.json`) is imported the first time it is opened and kept as
`dialogs-<target>.json.pre-split`. To go back to an older Dandelion, stop the
app and run `dandelion store --to-single`, which writes `dialogs-<target>.json`
again; this version splits it again the next time it starts, so use it only
when switching versions (`--to-folder` splits right away). So your notebook survives a restart, and it
survives the backend being rebuilt when you save Settings or switch targets.
Cells, outputs, plots, and pin/mute flags are all restored. (The mock fallback
used when no server is reachable stays ephemeral; a **solveit** target keeps
its dialogs on that server.)

Everything you create stays **local to the machine and out of git**: notebooks,
papers, the recall schedule, libraries and the blog project all live under that
one directory. To keep a copy somewhere safe, open **Settings → Backups**, choose a
folder (one on a cloud drive keeps a copy off this computer) and press **Back up now**.
The page shows when the last backup was made and where it is. It includes dialogs marked
"keep local only", but not API keys. The same from a terminal, and how to restore on a new install:

```bash
just backup ~/pCloud/            # one timestamped .tar.gz (API keys left out)
just backup ~/x --with-secrets   # include secrets.json too; keep that archive private
just stop && just restore ~/pCloud/dandelion-backup-….tar.gz   # on the new install
```

Restore keeps any file that already exists unless you pass `--force`, and it
refuses to run while the app is up (stop it with `just stop` first).

**Choosing the data folder.** Open Settings, **Data folder**, type an absolute path
and press **Use this folder**; it applies after you restart. The choice is saved in
`~/.config/dandelion/data-root`, and `DANDELION_DATA`, when set, overrides it.
Nothing is moved or copied: to bring your dialogs along, run `just backup` before
(with `DANDELION_DATA` set to the folder you use now, once the pointer is saved)
and `just restore` after the restart. API keys and the Ask AI tool policy always
stay in `~/.config/dandelion`, never in the data folder. A folder other than the
default needs a `.dandelion-store` marker, which **Use this folder** writes; without
it (an unmounted drive, say pCloud not running) Dandelion refuses the folder, writes
nothing there, and shows a banner until you pick another folder or use this one. The folder in use is fixed at start, so a change in Settings (or a drive that
mounts late) only counts after a restart. An existing store that has no marker yet is
marked automatically when the folder comes from `DANDELION_DATA` (or the default folder is a link);
for a folder chosen in Settings, "Use this folder" writes the marker. With `DANDELION_DATA` you can also
`touch <folder>/.dandelion-store`.

**Using one data folder from two Macs.** A synced folder (pCloud, say) can be the data
folder on two Macs, but only one should edit at a time. While Dandelion runs, it keeps
a small `.dandelion-lease` file in the folder saying which Mac has it open, refreshed
every minute. Macs are told apart by their hardware id (two Macs can share a hostname),
and the banner names them by their computer name (System Settings → General → Sharing).
If you start Dandelion on the other Mac meanwhile, it opens the folder read-only and
shows *In use by <Mac> since <time> (last seen <n> min ago). Dandelion is read-only
here.* ("last seen" comes from the other Mac's clock.) You can read everything, but
nothing you type is saved. Quit Dandelion on the first Mac, wait for the sync, and press
**Check again**: once that Mac's lease is gone, or this Mac has watched it go unchanged
for 5 minutes, this one takes over and reloads the dialogs from the folder, so it starts
from what the first Mac saved. Edits the read-only Mac could not save are kept first
in an `unsaved-<time>-….json` file on that Mac only (in `~/.config/dandelion`, or in
`~/Library/Application Support/dandelion` when that folder is a link into a cloud
drive; never synced or backed up), and the message names it. If the first Mac
crashed, **Check again** tells you when it can take over: once its lease has stayed
unchanged for 5 minutes since this Mac first looked. A lease more than an hour old is taken at start without asking;
the page then says *Took over the data folder from <Mac> (last seen …)*. **Take over**
takes it straight away; use it only when the other Mac is not running Dandelion on
this folder, since edits there that have not synced yet may be lost. Neither button
works while an AI answer is still coming in.

The Mac that loses the lease (the other one pressed **Take over**) goes read-only at
its next refresh, within a minute: the banner appears on the next thing you do in the
page, or within 30 s on a page left alone. A Mac that slept (or lost the folder) for
more than 4 minutes stops saving the moment it wakes, since the other Mac may have
taken over meanwhile: it shows that its hold lapsed, and **Check again** (after about
45 s, so the other Mac's changes can sync in) takes the folder back if nobody else did.
If the folder did not change meanwhile, what you typed on waking is kept and saved;
if it did, the dialogs are reloaded and your typing goes to the `unsaved-…` file. None
of this applies to the default folder, `~/.config/dandelion`: it is never synced, so
sleep never makes it read-only.
Settings shows which Mac has the folder open. Each Mac sees the other's lease only
after the sync, so this is a warning, not a lock: two Macs that start within one sync
delay of each other can both think the folder is free.

The notebook store also protects itself. Every save keeps the previous version
of each dialog as `<dialog file>.json.bak`, and while you work a timestamped copy
of each dialog goes to `backups/` every 15 minutes, newest 20 per dialog kept (`DANDELION_SNAPSHOT_MINUTES`,
`DANDELION_SNAPSHOT_KEEP`). If a dialog's file is ever unreadable, the app sets that
file aside as `….corrupt-<time>`, reopens the newest good copy, and says
so in a banner instead of starting empty. Which
cells are collapsed and the table-of-contents state are per browser and are not
part of a backup. An older checkout that kept dialogs in the repo's `data/`
folder is moved into the local directory the first time the UI server starts.

**Coming from Pappus or SolveIt Sidekick?** The first start moves `~/.config/pappus`
(or `~/.config/solveit-sidekick`) to `~/.config/dandelion` and leaves a link at the
old path; converted papers keep their cache. If an older server is still running,
it leaves your data where it is and says so: stop it with `just stop`, then start
again. Notebook code that imported
`pappus.*` modules (e.g. `from pappus.audio import play`) now imports `dandelion.*`.

## Building a Python library from your dialogs

Your dialogs are where you *learn*; a **library** is how you *ship* what you
worked out — and the two stay separate (see
[docs/design/graph-vs-tree.md](design/graph-vs-tree.md)). Rather than one
notebook = one package, libraries are **cell-centric**: tag any cell, in any
dialog, into a library.

### Step by step

1. **Tag cells.** On a code cell, hover for the **Lib** picker → choose a library
   and a module (or type the directive yourself). Cells from *different* dialogs
   can feed the same library.

   ```python
   #| export audiolib:layers      # this cell → library `audiolib`, module `layers`
   class Conv1d: ...
   ```

   A plain `#| export <module>` with no `lib:` prefix stays dialog-local, as before.
2. **Register the library.** Open **⋯ → Libraries** (top bar) → *New library* (a
   name; package name and target dir are optional). Each card shows a live
   **"N cells · M modules"** count of what's tagged to it, and its on-disk path.
3. **Build.** Click **Build** on the card — or, from the CLI, across all dialogs:

   ```bash
   uv run python -m dandelion.cli library build audiolib ./audiolib
   ```

   Dandelion gathers every cell tagged `audiolib:*`, groups them by module, and
   tangles them into a real `.py` package. The banner reports the result
   (`✓ built with nbdev`) and where it landed.
4. **Use it.** Click **Use in kernel**, then `import audiolib` in any code cell —
   no `sys.path` boilerplate. (Or `pip install -e <the dir>` to use it elsewhere.)
5. **Improve.** Each generated function links back to its source cell (see
   *Provenance* below); click through, edit the cell, then **Build** again.

### How it works

Dandelion owns the *cells → notebooks* step; **nbdev** owns *notebooks → package +
docs + tests*. It projects the tagged cells into an nbdev project (one notebook per
module) and runs `nbdev-export`.

On the *first* build to a fresh dir, Dandelion generates a real nbdev
`pyproject.toml` (full `[tool.nbdev]`, entry-points, setuptools config) with
[nbdev](https://nbdev.fast.ai)'s own `nbdev_create_config` — **offline**;
*rebuilds* reuse the existing project and just refresh the notebooks, then
`nbdev-export` tangles them into the `.py` package. This deliberately avoids
`nbdev-new`, whose one-time template download hits the *unauthenticated* GitHub
API (hardcoded, so a token can't fix it) and gets rate-limited — `nbdev_create_config`
touches no network, so Build never rate-limits. The tradeoff: the template extras
`nbdev-new` adds (`LICENSE`, `.github` CI, docs styling) aren't generated — run
`nbdev-new` yourself once if you want them. If nbdev isn't installed, Build falls
back to a minimal `pyproject.toml` (still tangles to `.py`); `DANDELION_NBDEV_SCAFFOLD=0`
forces that path. Install nbdev with the `nbdev` extra
(`uv sync --inexact --extra nbdev`).

Two nice properties fall out:

- **Cross-dialog assembly** — a module can draw cells from several unrelated
  learning dialogs. `audiolib/layers.py` might hold a `Conv1d` from your `conv1d`
  dialog and a `Conv2d` from your `u-net` dialog.
- **Provenance** — each generated function carries a `# source: <dialog> #<id>`
  comment that is also a [message-ID link](#link-to-any-cell) back to the cell you
  wrote it in. The built library points home to the dialogs it came from.

The dialog cells are the source of truth; the notebooks and `.py` are generated
(never hand-edited), so you keep improving the library by editing the cells and
rebuilding.

**Use it back in a dialog.** After Build, click **Use in kernel** on the library's
card — Dandelion puts the built package on the kernel's path, so `import <pkg>`
just works in any code cell (no `sys.path` boilerplate). That closes the loop:
build a library from your cells, import it back, use it, and — via the provenance
links — click straight back to the source cell when you want to change something.
(Kernel backend only; on a solveit target you'd install the package yourself.)

## Reading papers (and web pages)

Open a source with the **📄** button — **choose a PDF** or **paste any URL** — and
it appears in a left reading column. The URL field **auto-detects** what you give
it:

- An **arXiv** link (`arxiv.org/abs/…`), a **`.pdf`** link, or anything served as
  `application/pdf` is **downloaded and run through marker** (the PDF pipeline —
  equations as LaTeX, tables, structure). So pasting `arxiv.org/abs/1706.03762`
  imports the *paper*, not the abstract page.
- Any other page (a **blog/article**) is fetched and reduced to just the main
  content (no nav/ads/footer): **trafilatura** with the **`web`** extra
  (`uv sync --inexact --extra web`), or a built-in **bs4 + markdownify**
  fallback without it.

Either way the source becomes markdown in the same reader, so the stepper,
highlight-import, and TOC all work the same. **Highlight any passage** and a small
toolbar pops up:

- **→ Notebook** — import the highlighted passage as a **note**, followed by an
  **empty code cell that opens focused**, so you can *reimplement that idea
  yourself*. This is the cherry-pick flow: pull in only the parts that matter,
  skip the rest of the paper.
- **Ask AI ↗** — drop the quoted passage into the composer (Ask AI mode), so your
  next question carries it as context.

Each dialog has its own paper: another dialog, in this tab or another, shows the one
opened there, or none. Importing takes the paper along to the dialog it creates.

You can hide the paper text with the **▾** toggle (the header — name, controls —
stays put) to give the notebook more room. Closing the panel entirely (**✕**)
isn't one-way either: once a paper's cells have been imported, its dialog
remembers the source, and a **📖** button in the top bar **reopens the paper**
whenever you're back in that dialog — the conversion is cached, so it's instant.

### Or step through it, the way Jeremy Howard does

Prefer to go front-to-back? The **Next section ▸** button works the paper the
*dialogue-engineering* way — small steps, deep understanding — instead of dumping
the whole thing. Each click brings the **next section** into the notebook as a
**note** + a focused **code cell** to reimplement, and a counter (`2/3`) tracks
your progress (the AI sees everything above, so "is my version equivalent?" just
works). Prefer it all at once? The **¶** / **§** buttons bulk-import every
paragraph or section as notes — the paper stays open alongside, so you can keep
highlighting passages into the same dialog (close it with **✕** when done).

PDFs are converted to markdown and rendered with the same math/code pipeline as
the rest of the app. The reader is **marker** — **required** for PDFs: install
the **`paper`** extra (`uv sync --inexact --extra paper`, also in
`[all]`). It preserves structure, tables, **equations as LaTeX** (rendered via
KaTeX), and **figures/diagrams** — extracted images are saved next to the
conversion cache and render inline, both in the reading panel and in the note
cells you import (papers converted before figure support pick it up on
re-conversion: delete their cached `.md` under the papers cache). marker is
heavy (torch + model downloads, GPL-3.0) and slow, so conversions run in the
background and are cached to disk. Without it, opening a PDF shows the install
hint in the panel — there's deliberately no degraded text-only fallback —
though already-converted papers still open from the cache. Web pages don't
need it.

Papers are **local, like everything else**: the uploaded PDFs, their converted
markdown, extracted figures, and the dialog→source index live in
`~/.config/dandelion/papers` (set `DANDELION_PAPERS` to move it) and are
included in `just backup`.
