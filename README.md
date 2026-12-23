# ScriptPlayground

[![CI](https://github.com/Eandab0t/ScriptPlayground-Lab/actions/workflows/ci.yml/badge.svg)](https://github.com/Eandab0t/ScriptPlayground-Lab/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12-blue)](https://www.python.org/)
[![Discord.py](https://img.shields.io/badge/discord.py-2.7.1-5865F2)](https://discordpy.readthedocs.io/)
[![Desktop](https://img.shields.io/badge/platform-Windows%20%7C%20Electron-4B8BB4)](https://www.electronjs.org/)

**ScriptPlayground** is a local development environment for testing Discord bot interfaces and bot behavior without connecting to Discord.

Write and run ordinary `discord.py` or `discord.js` code, preview embeds and Components V2, interact with buttons and selects, submit modals, run slash commands, and replay saved scenarios in a Discord-style web or desktop interface.

> [!WARNING]
> ScriptPlayground executes code with the permissions of the current operating-system user. Scripts are not sandboxed and may read local files, access the network, or use available credentials. The local HTTP server is loopback-only and is not intended for remote deployment. Run only code you trust.

## Highlights

- **Offline Discord simulation** — no gateway or REST connection to Discord
- **Real discord.py integration** — bots run in isolated worker processes with mock transport
- **Discord.js workspaces** — run supported JavaScript bot folders through a bundled Node shim
- **Interactive UI preview** — embeds, Components V2, buttons, selects, modals, attachments, and slash commands
- **Scenario replay** — run repeatable JSON sequences for messages and interactions
- **Visual flows** — build JSON flows and generate runnable discord.py with the Flows tab
- **Desktop shell** — native Electron window with tray and notification support
- **DiscordEmbeder** — vendored visual Components V2 design builder
- **Environment inspection** — discover workspace dotenv files and redact secret values

## Quick Start

### Desktop app

The primary desktop experience is Electron.

**Windows release build:**

```powershell
npm install
npm run dist
```

The release is created at:

```text
release\win-unpacked\ScriptPlayground.exe
```

For development:

```powershell
npm install
npm start
```

Electron uses Node.js 24 and requires Python 3.11 or newer with the Python dependencies installed. See [Desktop build documentation](docs/DESKTOP_BUILD.md) for packaging details.

### Browser

**Requirements**

- Python 3.11 or newer
- A virtual environment is recommended

**Windows**

```powershell
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python main.py
```

**macOS or Linux**

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python main.py
```

The server opens `http://127.0.0.1:8741` by default.

```text
main.py options:
  --host 127.0.0.1
  --port 8741
  --no-browser
  --data-dir PATH
```

Example:

```bash
python main.py --host 127.0.0.1 --port 8742 --no-browser
```

## Running a Bot

### Discord Bot Mode

Paste an ordinary bot into the editor and press **Run**:

```python
import discord
from discord.ext import commands

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")

@bot.command()
async def ping(ctx):
    await ctx.send("Pong!")

bot.run("fake-token")
```

ScriptPlayground detects `commands.Bot`, `discord.Client`, and `bot.run(...)` usage and routes the source through the bot runtime.

The bot runs in an isolated worker process with its own event loop and filesystem sandbox. Discord gateway and REST traffic is intercepted; bot code never sends live traffic to Discord.

A new **Run** replaces the session's previous runtime. A standalone editor Run stops a hosted bot first and records the replacement in the console.

### Script Mode

Script Mode is intended for fast UI and interaction prototyping:

```python
async def main():
    await send("Hello from ScriptPlayground")

async def on_message(message):
    if message.content == "!ping":
        await message.reply("Pong!")

async def on_click(interaction, custom_id, values):
    if custom_id == "confirm":
        await interaction.response.send_message("Confirmed")
```

Script Mode exposes these hooks:

| Hook | Description |
|---|---|
| `async def main()` | Runs once when the script starts |
| `async def on_message(message)` | Runs for chat-composer messages |
| `async def on_click(interaction, custom_id, values)` | Runs for button and select interactions |
| `async def on_submit(interaction, values, modal_id)` | Runs when a modal is submitted |
| `@app_commands.command()` | Defines a slash command discovered from the source |

Injected helpers include `send`, `print`, `client`, `discord`, and `Session`.

For mode routing, event semantics, and execution limits, read [Discord compatibility](docs/COMPATIBILITY.md).

## Bot Workspaces

A workspace is a bot folder containing an entry file:

```text
bots/
└── ExampleBot/
    ├── bot.py
    ├── cogs/
    └── .env.example
```

Connect the folder with **Bot folder → Connect**. ScriptPlayground detects `main.py` or `bot.py`, loads the entry file, and runs the complete project offline.

Workspace support includes:

- discord.py setup hooks and cog loading
- Slash commands, Views, and Modals
- Message and gateway event dispatch
- dotenv discovery with secret redaction
- Python and Node.js bot folders

Live bot tokens are replaced with a placeholder when projects are copied into the worker sandbox. Missing environment values and secret names are visible in the **Env** panel, but secret values are never displayed.

## DiscordEmbeder

Open the Components V2 builder at:

```text
http://127.0.0.1:8741/embeder
```

Use **Test in playground** to send the current design to the editor. Saved designs use `.discordv2proj.json` files under `scripts/designs/`.

The vendored builder is a local build of [DiscordEmbeder](https://github.com/Eandab0t/DiscordEmbeder). Refresh it from another Embeder checkout with:

```bash
python scripts/vendor_embeder.py "path/to/DiscordEmbeder"
```

## Scenarios

Scenarios are repeatable, versioned JSON sequences stored in `scripts/scenarios/`.

```json
{
  "version": 1,
  "name": "Greeting",
  "steps": [
    {
      "action": "message",
      "content": "!hello",
      "as": "Alice"
    },
    {
      "assert": "message_exists",
      "content": "Hello"
    }
  ]
}
```

Supported actions include messages, component clicks, modal submissions, slash commands, profile changes, role changes, and channel permission changes. Assertions can inspect messages, embed content, components, profiles, channels, roles, and events.

Replay uses the current session's handlers and appends steps to the live timeline; it does not reset existing state.

## Visual Flows

Open the **Flows** tab to build a flow from nodes and save it to `scripts/flows/` as a `.flow.json` file. A flow needs exactly one trigger (`slash_command` or `button_interaction`). Actions are `send_message`, `reply`, `send_design`, `log`, and `check_condition`.

**Generate Python** produces standalone discord.py. **Insert into Code** puts that source in the editor, where Run uses the normal runtime. Generated rules:

- `send_design` requires a saved design name. Each distinct design gets its own `build_view_N()` function.
- `check_condition` compares the clicked `custom_id` and works only with a `button_interaction` trigger. A condition can have a true branch, a false branch, or both.
- The first message uses `interaction.response.send_message`; later messages in the same flow use `interaction.followup.send`.
- An edge branch value must be `true` or `false`.

Saved flows are listed from the server. Changing the flow or generating again clears the previous generated source.

## Script Library

The editor library loads Python files from `scripts/`:

| Script | Purpose |
|---|---|
| `demo` | Embeds, files, components, modals, slash commands, and handlers |
| `poll_bot` | Interactive `/poll` command |
| `ticket_panel` | Ticket channel buttons and lifecycle |

The **Blocks** editor generates starter discord.py code for text, embeds, and a button. **Save** and **Load** manage local Python scripts, designs, and scenarios through the server. The selected library script is remembered across reloads, so Save and Delete keep targeting that script.

## Optional Discord Sign-In

Offline simulation does not require Discord credentials. Optional OAuth can populate an identity display only:

```powershell
$env:DISCORD_CLIENT_ID="your-client-id"
$env:DISCORD_CLIENT_SECRET="your-client-secret"
$env:DISCORD_REDIRECT_URI="http://127.0.0.1:8741/auth/discord/callback"
python main.py
```

The `identify` flow is server-side, state is short-lived and single-use, and identity sessions are held only in server memory. OAuth configuration does not connect the simulator to Discord, request guilds, or send REST operations.

## Testing

Install development tools:

```powershell
python -m pip install -r requirements.txt
python -m pip install -r requirements-dev.txt
npm install
npx playwright install chromium
```

Run the focused suites:

```powershell
python -X utf8 -m tests.test_smoke
python -X utf8 -m tests.test_scenarios
python -X utf8 -m pytest tests/test_project_runtime.py -q
python -X utf8 -m pytest tests/test_acceptance.py -q
ruff check .
npm run test:browser
```

Walk the Electron desktop shell:

```powershell
npm run walk
```

CI runs Python suites on 3.11 and 3.12, Chromium browser tests, a Windows desktop walk, and a packaged Electron/PyInstaller release check.

## Architecture

```text
main.py
  aiohttp HTTP, sessions, OAuth, static files, workspaces, and APIs

playground.py
  mock Discord objects, permissions, script runtime, dispatch, and state

bot_worker.py / bot_runtime.py
  isolated real-discord.py bot workers and intercepted transport

bridge.py / project_state.py
  Components V2 design validation and discord.py source generation

static/index.html
  single-file browser interface

desktop/
  Electron shell

tests/
  runtime, acceptance, packaging, sandbox, scenario, and browser suites
```

Browser actions travel from the UI through the server, into the appropriate script or bot runtime, and back as serialized session state. Session state is stored in memory. Saved scripts, scenarios, designs, and workspaces are files.

Read [Architecture](docs/ARCHITECTURE.md) for runtime ownership and [Compatibility](docs/COMPATIBILITY.md) for the simulated API surface.

## Data and Persistence

In source mode, data is stored beside the checkout:

```text
scripts/       saved Python scripts
scripts/scenarios/  saved scenarios
scripts/designs/    saved Components V2 designs
scripts/flows/      saved visual flows
bots/          connected bot workspaces
```

Packaged builds keep user data in:

```text
%LOCALAPPDATA%\ScriptPlayground\
```

Override the location with `--data-dir PATH` or `SCRIPTPLAYGROUND_DATA_DIR`.

Runtime session state and OAuth identity state are in memory and are cleared when the server restarts.

## Known Limitations

- This is a simulator, not a Discord emulator
- No live gateway or REST transport
- No real voice audio or UDP voice protocol
- One fixture guild and a deliberately limited channel/member/role world
- Presence and several bulk Discord events are not implemented
- Session state is not persisted across server restarts
- macOS desktop packaging is not covered by the Windows-focused CI release job

The authoritative support matrix and known behavioral differences are maintained in [Discord compatibility](docs/COMPATIBILITY.md).

## Additional Documentation

- [Architecture](docs/ARCHITECTURE.md)
- [Desktop packaging](docs/DESKTOP_BUILD.md)
- [Discord compatibility](docs/COMPATIBILITY.md)
- [Release checklist](docs/RELEASE.md)
- [Project roadmap](docs/ROADMAP.md)
