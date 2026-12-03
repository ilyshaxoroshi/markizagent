# MarkizAgent

A terminal coding agent with a beautiful TUI. Chat in plain language — it reads,
creates, edits, moves and deletes files in your workspace, searches the project
and runs shell commands.

Open source under the MIT license.

```
▌ markizagent   1.7.0                                  ready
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

## Installation

### Windows

Download `MarkizAgent-1.7.0-setup.exe` from the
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
`MarkizAgent-1.7.0-windows-x64.zip` in the same release.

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

Copy `.env.example` to `.env` and fill in:

```ini
MARKIZ_API_KEY=sk-...
MARKIZ_MODEL=gpt-4o-mini
# MARKIZ_BASE_URL=  (optional)
```

Any OpenAI-compatible provider is supported:

| Provider | `MARKIZ_BASE_URL` | Example model |
|---|---|---|
| OpenAI | *(empty)* | `gpt-4o-mini` |
| OpenRouter | `https://openrouter.ai/api/v1` | `anthropic/claude-sonnet-4` |
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat` |
| Ollama (local) | `http://localhost:11434/v1` | `qwen2.5-coder` |
| LM Studio | `http://localhost:1234/v1` | `qwen2.5-coder-7b-instruct` |

The model must support **function calling / tools**.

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
| `/new` | start a new conversation |
| `/clear` | clear the screen |
| `/models` | choose a model (OpenCode sync + endpoint models) |
| `/model <name>` | set the model id directly |
| `/attach <path>` | attach a file to the next message |
| `/unattach` | remove all attachments |
| `/tools` | list tools |
| `/yolo` | toggle auto-confirm |
| `/about` | session details |
| `/quit` | exit |

Keys: `Enter` sends, `↑/↓` navigate history, `Ctrl+O` opens the Windows file
picker, `Ctrl+Shift+O` opens the built-in attachment browser, `Esc` stops a
response (while the model is working) or clears attachments, `F2` opens the
model picker, `F3` opens API keys and providers, `Ctrl+Q` exits, `Ctrl+L`
clears the screen, `F1` shows help.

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
