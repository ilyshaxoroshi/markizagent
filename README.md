# MarkizAgent

A terminal coding agent with a beautiful TUI. Chat in plain language — it reads,
creates, edits, moves and deletes files in your workspace, searches the project
and runs shell commands.

Open source under the MIT license.

**Website:** [ilyshaxoroshi.github.io/markizagent](https://ilyshaxoroshi.github.io/markizagent/) · **Releases:** [latest](https://github.com/ilyshaxoroshi/markizagent/releases/latest)

```
▌ markizagent   1.9.5                                  ready
D:\projects\my-app              deepseek-chat · api.deepseek.com
────────────────────────────────────────────────────────────────
you   14:32
  add an installation section to the README

deepseek-chat   14:33
  Done: the "Installation" section was added.
    ~ edit  README.md
      ok · 1 replacement
```

Model replies are labelled with the model name. Hover over a message to see the
model, response time and tokens per second. `you` messages are right-aligned;
model replies are left-aligned.

The header and the `markizagent` splash use an animated white-to-orange
gradient.

## Voice input

Press `F4` or type `/voice` to dictate a prompt with the microphone. Words
appear in the prompt while you speak: recording starts automatically, partial
results update in real time, and it stops after a short silence. Press `F4`
again to finish early.

Russian and English use the local Vosk engine, so audio never leaves the
machine. The small speech model (~46 MB) is downloaded once into
`%USERPROFILE%\.markizagent\models`. Other languages fall back to the free
Google Web Speech backend, which needs an internet connection.

The language follows the Windows UI language. Override it with
`MARKIZ_SPEECH_LANG` (for example `ru-RU` or `en-US`) and point at a custom
model with `MARKIZ_SPEECH_MODEL_PATH`. Optional tuning:
`MARKIZ_SPEECH_TIMEOUT` (seconds to wait for speech), `MARKIZ_SPEECH_LIMIT`
(maximum phrase length) and `MARKIZ_SPEECH_THRESHOLD`.

## Installation

### Windows

Download `MarkizAgent-1.9.5-setup.exe` from the
[Releases](https://github.com/ilyshaxoroshi/markizagent/releases) page and run
it. The installer does not require administrator rights: it places the app in
`%LOCALAPPDATA%\Programs\MarkizAgent` and adds that folder to your user `PATH`.

After installation, open a **new** `cmd` window and run:

```bat
markizagent
```

This launches the terminal version in the current folder — just like `opencode`.
If `cmd` says the command cannot be found, close and reopen it.

A portable build without an installer is available as
`MarkizAgent-1.9.5-windows-x64.zip` in the same release.

### Android (Termux)

MarkizAgent runs in [Termux](https://termux.dev) on Android. Install the
Termux app, open it and run:

```bash
pkg install -y git curl
git clone https://github.com/ilyshaxoroshi/markizagent.git
cd markizagent
bash install-termux.sh
markizagent
```

The script installs Python, git, `flac` and the Termux:API command-line
tools, then installs MarkizAgent with pip. On Android the heavy desktop
dependencies (the `openai` SDK with its Rust wheels, `vosk`, `sounddevice`)
are skipped automatically: the core is pure Python (Textual + Rich + httpx)
and model calls go through a built-in stdlib HTTP client. MCP stdio servers,
tabs, attachments (built-in browser — there is no Tk picker on Android),
tool use and shell commands (`sh -c`) all work.

Voice on Android is best-effort: with the
[Termux:API app](https://f-droid.org/packages/com.termux.api/) installed,
`F4` records via `termux-microphone-record` and transcribes through Google
(batch, not streaming — local Vosk is not available on Android). It needs an
internet connection and the `flac` package, both handled by the script when
possible.

Notes:

- Configure a provider with `F3`, a `.env` file, or OpenCode if you run it
  in Termux too — the same `~/.local/share/opencode/auth.json` sync applies.
- First install builds nothing heavy, but `pip` still needs network access
  for Textual/Rich/httpx wheels.
- On ARM Linux desktops (e.g. Raspberry Pi) you can opt back into the full
  stack with `pip install ".[sdk,voice]"` or `uv sync --extra sdk --extra voice`.

### Web GUI & Android app

The same agent also serves a polished mobile-first web GUI:

```powershell
markizagent --serve --port 8765          # desktop: http://localhost:8765
markizagent --serve --host 0.0.0.0 --port 8765   # reachable from your phone on the same Wi-Fi
```

Streaming replies, tool calls with Allow/Deny confirmations, tabs (chats),
model picker, file attachments, browser voice input, and a Settings panel
where you can paste an API key + base URL + model (saved to the same
`~/.markizagent/accounts.json` as the desktop F3 manager).

The **Android APK** (`MarkizAgent-<version>-android.apk` in Releases) is a
Capacitor WebView shell around this GUI. The agent engine itself runs
wherever you run `markizagent --serve` — on your PC, or in Termux on the
same phone (`http://localhost:8765`). In the app's Settings, set the server
URL accordingly; API keys are entered there too and stored on the server
machine only.

Rebuild the APK from source (JDK 17+, Android SDK platform 36):

```powershell
npm install
npx cap sync android
cd android && .\gradlew.bat assembleDebug
```

### From source

You need Python 3.10+ and [uv](https://docs.astral.sh/uv/).

```powershell
cd path\to\markizagent
uv sync
uv run markizagent
```

Build the exe and the installer:

```powershell
.\build.ps1
$env:MAKENSIS = "C:\path\to\makensis.exe"
.\build-installer.ps1
```

## Configuration

MarkizAgent reuses the providers, models, base URLs and keys that are already
configured in **OpenCode** (`~/.config/opencode/opencode.json` and
`~/.local/share/opencode/auth.json`). You do not need a separate
`MARKIZ_API_KEY` and you do not need to paste keys again. Press `F2` and choose
an OpenCode-synced model.

When you are signed in to OpenCode, the **free models** section is included
automatically. It contains the current OpenCode Zen free coding models such as
`big-pickle`, `deepseek-v4.1-flash-free`, `mimo-v2.6-flash-free` and the
Nemotron free models. A fresh install with no saved model starts on
`big-pickle`. Free models are limited-time offers from OpenCode;
if one disappears, run `/models` and pick another free model.

If you are not using OpenCode, any OpenAI-compatible provider is supported.
`.env` is optional:

```ini
MARKIZ_API_KEY=sk-...
MARKIZ_MODEL=gpt-4o-mini
# MARKIZ_BASE_URL=  (optional)
```

| Provider | `MARKIZ_BASE_URL` | Example model |
|---|---|---|
| OpenAI | *(empty)* | `gpt-4o-mini` |
| OpenRouter | `https://openrouter.ai/api/v1` | `anthropic/claude-sonnet-4` |
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat` |
| Ollama (local) | `http://localhost:11434/v1` | `qwen2.5-coder` |
| LM Studio | `http://localhost:1234/v1` | `qwen2.5-coder-7b-instruct` |

The model must support **function calling / tools**. Keys added manually with
`F3` are stored locally and are optional; they are only needed for providers
that OpenCode does not already know about.

## Running

```powershell
uv run markizagent                  # current folder
uv run markizagent -w D:\projects\x # another folder
uv run markizagent -m gpt-4.1       # another model
uv run markizagent --yolo           # no confirmations (use with care)
```

Or use `run.ps1` (it creates the environment automatically):

```powershell
.\run.ps1
```

## Commands

| Command | Action |
|---|---|
| `/help` | show help |
| `/new` | open a new session tab |
| `/close` | close the current tab |
| `/clear` | clear the screen |
| `/models` | choose a model (free models, OpenCode sync, endpoint models) |
| `/model <name>` | set the model id directly |
| `/compact` | summarize the conversation into a detailed checkpoint |
| `/context` | show context window, tokens and cost |
| `/mcp` | list MCP servers and tools (`/mcp reload` reconnects) |
| `/init` | create `AGENTS.md` |
| `/memory` | show loaded `AGENTS.md` / `MARKIZ.md` files |
| `@path` | include a file or folder in the next message |
| `/attach <path>` | attach a file to the next message |
| `/unattach` | remove all attachments |
| `/tools` | list tools |
| `/yolo` | toggle auto-confirm |
| `/about` | session details |
| `/quit` | exit |

Keys: `Enter` sends, `↑/↓` navigate history, `Ctrl+N` / `Ctrl+T` opens a new
session tab, `Ctrl+W` closes it, `Ctrl+Tab` cycles tabs, `Ctrl+O` opens the
Windows file picker, `Ctrl+Shift+O` opens the built-in attachment browser, `Esc`
stops a response (while the model is working) or clears attachments, `F2` opens
the model picker, `F3` opens the optional provider manager, `Ctrl+Q` exits,
`Ctrl+L` clears the screen, `F1` shows help.

Tabs are shown at the very top. Each tab is an independent conversation with its
own model, attachments and context accounting. Switching is disabled while a
reply is streaming, so output never lands in the wrong tab.

## Context and compaction

Context limits are resolved from **models.dev**, so MarkizAgent knows the real
window of the selected model (for example, `deepseek-flash` is
1,048,576 tokens). The current usage is shown above the input and in `/context`.

When the conversation reaches `MARKIZ_COMPACT_AT` (default `85%`) of the window,
the older messages are replaced with a detailed handoff summary made by the
model: goals, decisions, exact file paths, code snippets, commands, test
results, errors and open tasks. The newest user request is kept verbatim. Use
`/compact` to do the same thing manually. Set `MARKIZ_CONTEXT_WINDOW` to
override the detected limit.

## Attachments

Press `+ attach` on the right side of the input, or `Ctrl+O`, to open the
**native Windows file picker** (multiple selection is supported). It remembers
the last folder, so you don't have to navigate to it again.

`Ctrl+Shift+O` opens the built-in browser for sorting, attaching whole folders
and finding recent files by date. You can attach images, videos, GIFs and
regular files — counters appear above the input:

```
Pasted 2 Images
Pasted 1 Video
Pasted 1 File
```

Only non-empty categories are shown. You can drag a file into the terminal
window or paste a path into an empty prompt — it will be attached instead of
sent as text. `Esc` clears attachments.

In the picker, files are sorted **by modification date, newest first**, and
grouped by day (`Today`, `Yesterday`, `This week`, …). Folders are at the
bottom so they don't get in the way. Controls:

- `Ctrl+S` — cycle sorting: date → name → type → size;
- `Ctrl+R` — reverse the order;
- `Ctrl+D` — attach all files from the selected folder;
- `+ attach all N files here` — attach all files from the current folder;
- `Enter` — open a folder or attach a file.

The sort order is remembered between runs.

Text files are added to the model context in full (up to ~24k characters).
Images are sent inline to models with vision support (gpt-4o, claude, gemini,
qwen-vl and similar; force it with `MARKIZ_VISION=1`). Videos and GIFs are sent
as a path plus metadata — most chat APIs do not accept them.

## Stopping a response

While the model is responding, `■ stop` appears on the right side of the input
and the hint shows `esc stop`. Press `Esc` or click `stop` to cancel generation.
The conversation keeps working normally afterwards.

## Providers and keys (F3)

`F3` opens the provider list. It includes official presets — **DeepSeek**,
OpenAI, OpenRouter, Groq, Mistral, Google Gemini, xAI, Ollama, LM Studio — and
lets you add a custom OpenAI-compatible provider. Choose a provider, paste the
API key, check the base URL and model, and press Enter.

- If a key is already saved, the key field is empty — leave it empty to keep it.
- `Ctrl+D` in the provider form deletes the saved key.
- Keys are stored locally in `~/.markizagent/accounts.json`.
- `active` shows which provider is currently in use.
- After saving a key, the app switches to that provider immediately.

The official DeepSeek preset is also available in `F2`: its models appear in
the `providers` / `saved providers` groups even if OpenCode does not know about
it.

## Model picker

`F2` or `/models` opens the picker (similar to OpenCode):

- **SYNCED FROM OPENCODE** — models from
  `~/.config/opencode/opencode.json` (provider, baseURL and keys are read from
  there; nothing is copied).
- **SAVED PROVIDERS** — providers whose keys were added via `F3`.
- **PROVIDERS** — official presets such as DeepSeek (if there is no key yet,
  selecting one prompts you to press `F3`).
- **FROM CURRENT ENDPOINT** — a live `GET /v1/models` list from the current
  provider.
- **MANUAL** — enter any model id and press Enter.

Search by name/provider, use `↑↓` and `Enter` to select. The choice is saved in
`~/.markizagent/config.json` and survives restarts (it overrides `.env`, but not
the `-m/--base-url` flags). OpenCode keys are resolved again at startup.

## MCP

MCP servers configured in OpenCode are discovered automatically — including
local stdio servers and remote streamable-HTTP servers. You can also use a
MarkizAgent-specific file:

`~/.markizagent/mcp.json` (global) or `<workspace>/.markizagent/mcp.json`
(project). Both shapes are accepted:

```json
{
  "servers": {
    "filesystem": {
      "type": "local",
      "command": ["npx", "-y", "@modelcontextprotocol/server-filesystem", "."],
      "environment": {"TOKEN": "${TOKEN}"}
    },
    "remote": {
      "type": "remote",
      "url": "https://example.com/mcp",
      "headers": {"Authorization": "Bearer ${TOKEN}"}
    }
  }
}
```

Use `/mcp` to see server and tool status, and `/mcp reload` after editing the
configuration. Discovered tools are exposed to the model as
`mcp__<server>__<tool>` and go through the same approval flow as built-in tools.

## Project instructions

MarkizAgent loads `AGENTS.md` and `MARKIZ.md` from the workspace,
`.markizagent/`, and the global `~/.markizagent/` directory. They are appended
to the system prompt, so project conventions, commands and safety notes are
always visible to the agent. `/init` creates a starter `AGENTS.md`; `/memory`
lists the files that were loaded.

## Tools

`list_dir`, `read_file`, `write_file`, `append_file`, `edit_file`,
`delete_file`, `move_file`, `make_dir`, `search`, `run_command`.

## Safety

- All paths are confined to the workspace (`MARKIZ_WORKSPACE` / `-w`).
- `delete_file` and `run_command` require confirmation by default.
- `--yolo` / `MARKIZ_YOLO=1` disables confirmations — use it deliberately.
- The agent has no internet access except for the model API.
- API keys added via `F3` are stored in plain text in
  `~/.markizagent/accounts.json` — this is a local file; do not commit it or
  share it.

## License

MIT. See [LICENSE](LICENSE).
