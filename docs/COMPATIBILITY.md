# Discord compatibility notes

ScriptPlayground uses `discord.py` types where practical, but the transport is a local mock. This is a development aid, not a claim of complete Discord emulation.

## Execution modes

| Mode | What runs | How |
|---|---|---|
| **Discord Bot Mode** | Ordinary `discord.py` bots: `commands.Bot`, `discord.Client`, prefix commands, slash commands, cogs, Views, Modals, `bot.run("token")` | Each bot runs in an isolated **worker subprocess** (`bot_worker.py`) with its own sandbox cwd, `sys.path`, event loop, and Discord monkey patches. All REST/gateway traffic is intercepted in-process inside the worker; `bot.run()` and `login()` resolve against fake `/users/@me` and injected READY/GUILD_CREATE payloads. A network blockade converts any attempted aiohttp request into a recorded violation. The server kills (terminate → kill) workers that miss a boot or operation deadline. |
| **Script Mode** | The module-with-hooks style (`async def main()`, `send`, `on_click`, `on_submit`, `on_message`, `@app_commands.command`) | Runs on the per-session event-loop thread with the mock `Client` (see below). |

Source that constructs `commands.Bot` / `discord.Client` or calls `bot.run(...)`
is routed to Discord Bot Mode automatically — both in the editor and for a
workspace `bot.py`. `Run File` and live **Reload** refuse real-bot sources with a
409 telling you to press Run, so bot code is never executed on the mock
runtime.

## Simulated-event pipeline

Every UI action that represents a Discord user or system event follows one
path. The simulator never calls a bot callback directly:

```
UI action (browser)
  → server route
  → worker IPC (one round trip: mutate, then event)
  → fake gateway payload (built by ProjectTransport)
  → real discord.py ConnectionState.parse_*()
  → real bot event listener
  → fake REST for any reply
  → snapshot → browser
```

The `ConnectionState` parsers are the same entry points the real gateway shard
calls (`parse_message_reaction_add`, `parse_guild_member_add`,
`parse_voice_state_update`, ...), so discord.py builds the real objects and does
its own dispatch, caching and before/after diffing.

### Event matrix

A feature is **Supported** only when an end-to-end test in
`tests/test_acceptance.py` drives a real bot through a real worker. "Wired"
means the code path exists and is reachable from the UI/API but is not pinned
by its own test.

### Compatibility Surface v1

Compatibility Surface v1 is frozen as of October 4, 2026.

"Supported" means the behavior is demonstrated by the real-bot acceptance
suite through the worker/runtime path. A capability must not be promoted
without an acceptance/integration test proving it.

Rows marked Partial, Wired, Not implemented, or By design are deliberate
backlog/limitations, not an implicit commitment to emulate all of Discord.
Empty rows are not invitations to complete Discord.

| Feature | Runtime path | Browser path | Bot callback tested | Status |
|---|---|---|---|---|
| `on_ready` | READY | yes | yes | Supported |
| `on_message`, prefix commands | MESSAGE_CREATE | yes | yes | Supported |
| Slash commands | interaction create | yes | yes | Supported |
| Cogs / `load_extension` | module import in worker | yes | yes | Supported |
| Cog listeners (`Cog.listener()`) | `add_cog` / `load_extension` -> `bot.extra_events` | yes | yes | Supported |
| `on_raw_reaction_add/remove` | MESSAGE_REACTION_ADD/REMOVE | yes | yes | Supported |
| `on_reaction_add/remove` | MESSAGE_REACTION_ADD/REMOVE | yes | yes | Supported (needs `message_content`) |
| `on_member_join` / `on_member_remove` | GUILD_MEMBER_ADD/REMOVE | yes | yes | Supported (needs `members`) |
| `on_member_update` | GUILD_MEMBER_UPDATE | yes | yes | Supported (needs `members`) |
| `on_voice_state_update` | VOICE_STATE_UPDATE | yes | yes | Supported (events only, needs `members`) |
| `on_message_edit` / `on_raw_message_edit` | MESSAGE_UPDATE | yes (bot edits) | yes | Supported |
| `on_raw_message_delete` / `on_message_delete` | MESSAGE_DELETE | yes (delete button) | yes | Supported (needs `message_content`) |
| `on_guild_channel_create/delete` | CHANNEL_CREATE/DELETE | yes | yes | Supported |
| `on_guild_role_create/delete` | GUILD_ROLE_CREATE/DELETE | yes | yes | Supported |
| Button callbacks | component interaction | yes | yes | Supported |
| Select menus | component interaction | yes | yes | Supported |
| Modals | `send_modal` → modal submit | yes | yes | Supported |
| Double interaction response | discord.py raises `InteractionResponded` | n/a | yes | Supported (real error surfaces) |
| Worker crash / CPU timeout / restart | terminate → kill | yes | n/a | Supported |
| Typing: inbound | TYPING_START -> `parse_typing_start` -> `on_typing` / `on_raw_typing` | yes | yes | Supported |
| Typing: outbound | `async with channel.typing()` -> `POST /channels/{id}/typing` | yes (composer indicator) | yes | Supported |
| Presence | — | — | — | Not implemented |
| Threads: `create_thread`, `fetch_channel`, `thread.send` | `POST /channels/{id}/threads`, `GET /channels/{id}`, `POST /channels/{id}/messages` | yes (create/archive/delete from the sidebar) | yes | Supported |
| Thread gateway events | THREAD_CREATE / THREAD_UPDATE / THREAD_DELETE / THREAD_MEMBERS_UPDATE -> `parse_thread_*` | yes | yes | Supported |
| Bulk message delete events | REST bulk delete mutates the world | no UI | no | Partially supported (world only, no event) |
| Real voice audio (UDP/voice protocol) | — | — | — | Not simulated by design |
| Real Discord gateway / REST | never contacted | — | — | Never contacted |

### Typing: what is and is not modelled

Both directions are proven by `tests/test_acceptance.py`, separately, because
they are different contracts: a bot *receiving* typing is a gateway event, a
bot *sending* typing is a REST call.

- **Inbound** feeds the same `TYPING_START` body a real gateway sends. Two
  details are load-bearing and both come from the installed library:
  `timestamp` is Unix seconds, because `RawTypingEvent` feeds it straight to
  `datetime.fromtimestamp()`; and `member` is included, because
  `bot.run(token)` leaves `_chunk_guilds` False, so a real bot without the
  members intent has an empty member cache. Real Discord sends the member for
  exactly that case and `parse_typing_start` falls back to it — without it only
  `on_raw_typing` fires and `on_typing` silently never does.
- **Outbound** answers the real `POST /channels/{id}/typing`. The old
  `trigger_typing` route was not a Discord route and was replaced rather than
  kept as a second path.
- Typing is **transient state, never a timeline entry**. The world keeps a
  10s deadline per (channel, user) and prunes on read, so an indicator
  disappears without a timer on either side. The composer indicator is
  rendered from that world state, not from a local countdown.
- **Not modelled**: typing rate limiting or the real 10s refresh cadence (a
  single `channel.typing()` block produces one event, not one per refresh);
  typing inside DMs, which has no DM model yet; and typing in voice channels,
  which are UI-only state with no channel object.

### Threads: what is and is not modelled

The threads above are proven by `tests/test_acceptance.py`. A few behaviours
are real discord.py semantics that the simulator mirrors instead of hiding,
and they are worth knowing before you rely on them:

* **A bot-created thread is not in `guild._threads`.** Discord does not echo
  `THREAD_CREATE` to the client that created the thread, and discord.py agrees:
  `TextChannel.create_thread` returns a `Thread` without calling
  `guild._add_thread`. So after `await channel.create_thread(...)`,
  `bot.get_channel(thread.id)` is `None`; use `bot.fetch_channel(thread.id)`
  or the returned object. This is the live library's behaviour.
* **Threads reach `guild._threads` through the gateway.** When a *simulated
  user* opens a thread from the browser, the resulting `THREAD_CREATE` is what
  populates the cache. That is the only path that makes `guild.get_thread()`
  work, and it is why the archive/delete lifecycle is driven from the UI.
* **Archiving evicts the thread from the cache.** `parse_thread_update` calls
  `guild._remove_thread(thread)` once `archived` is true, so a later delete of
  that same thread reaches only `raw_thread_delete`, not `thread_delete`.
  `on_thread_delete` therefore fires for a thread that is still live.
* **`thread.message_count` only advances on `THREAD_UPDATE`.** Sending a
  message into a thread does not change the cached count, exactly as on live
  Discord.
* **`THREAD_MEMBER_UPDATE` (join/leave yourself) is Wired, not Supported.**
  `parse_thread_member_update` sets `thread.me` and dispatches no event, so
  there is nothing for a bot callback to observe. `THREAD_MEMBERS_UPDATE` -
  another member joining - does dispatch `thread_member_join`, and that is
  Supported.

Deliberately not implemented: forum channels and tags, thread starter messages,
thread list sync and the active/archived thread listing endpoints, auto-archive
timers, and any thread behaviour outside the five operations above. Empty rows
remain backlog, not invitations.

### Worker termination taxonomy

`status().termination` is always one of these values, and `status()` also carries
`termination_reason`, `exit_code`, `signal` (POSIX only), and `traceback` when the
worker reported one, so the UI never has to guess why a bot stopped.

| Value | Meaning |
|---|---|
| `stopped` | stopped on request (a restart, or a run replacing the worker) |
| `boot_failed` | the bot's own code raised while booting |
| `boot_timeout` | the worker never answered the boot request and was killed |
| `timeout` | an operation missed its deadline and the worker was killed |
| `bot_exception` | bot code raised outside a handled callback; the worker reported it before dying |
| `crashed` | exited with no report: an unhandled hard crash or an external kill |

An external kill and an unhandled hard crash are the same observation on Windows
(no signal number is reported for a terminated process), so `crashed` says
"without reporting a fatal error" rather than guessing. A `bot_exception` always
keeps the worker's traceback.

### Sandboxes and cleanup

Each bot runs in its own sandbox under `%TEMP%/scriptplayground-sandbox` (override
with `SCRIPTPLAYGROUND_SANDBOX`), tagged with the worker's PID and the owning
server instance. The startup sweep is deterministic and idempotent and
distinguishes three states:

| State | Policy |
|---|---|
| worker PID alive (possibly under another running server instance) | preserved |
| metadata present, worker PID demonstrably dead | removed |
| no readable metadata (older builds, or a folder copied in by hand) | preserved forever |

Legacy metadata-less directories are **never** deleted by age: with no ownership
proof there is no safe deletion rule, so the policy is to preserve them and report
them under `unknown` on every sweep, leaving the decision to the user. A worker
that dies unexpectedly (crash or external kill) also removes its own sandbox
instead of leaving it for the next sweep.

### Faithful-to-discord.py requirements (not simulator bugs)

* `on_reaction_add/remove` and `on_message_delete` need discord.py's **message
  cache**, so the bot must enable the `message_content` intent. Without it the
  raw events still fire and the constructed ones do not — exactly like the
  real library.
* `on_member_update`, `on_member_remove` and `on_voice_state_update` need the
  **member cache**, so the bot must enable the privileged `members` intent.
  Without it discord.py drops the payload, again exactly like the real library.
* Bots do **not** receive `on_message` for their own messages. Outgoing
  messages are still cached (so reactions and deletes resolve them), but they
  are not echoed back as events.

### Known limits

* Message delete is available from the browser (message **More** → *Delete
  message*) and from `POST /api/session/{sid}/messages/delete`; both remove the
  message from the simulated channel and emit a real `MESSAGE_DELETE`.
* Voice is **event semantics only**. No audio, no UDP, no real voice protocol;
  `on_voice_state_update` fires from a simulated `VOICE_STATE_UPDATE`.
* Only `main.py`/`bot.py` entry files are discovered, and only with the fixture
  world the fake gateway injects (one guild, one text channel, seeded members).
  This is a deliberate scope limit, not a roadmap item.
* Bulk message delete mutates the simulated world but emits no `MESSAGE_DELETE_BULK`.
* A modal opened by a **command** (`ctx.send(view=MyModal())`) is rendered as a
  component, not opened as a form; open it through
  `interaction.response.send_modal(...)` (button or slash command) for the full flow.
* Sandboxes are removed on graceful shutdown and by the startup orphan sweep
  (PID-verified). A sandbox from a build that predates sandbox metadata is left
  alone rather than guessed at.

## Supported surface

| Area | Current behavior |
|---|---|
| Messages | Capture content, embeds, files, classic components, Components V2, edits, deletes, replies, and log basic reaction/pin actions. |
| Components | Buttons, string selects, user/role/channel/mentionable selects, and Components V2 trees (`ui.LayoutView` with text/section/gallery/thumbnail/file/separator nodes). Hosted bots' REST payloads with the Components V2 flag or layout types are converted from the wire shape into the timeline's v2 tree, so a `LayoutView` response is not stored blank. Subclassed components (e.g. `class OpenButton(ui.Button)`) serialize like their base kind; clicks run a subclass's own callback first — the inherited `Item.callback` no-op falls through to the `on_click` handler. Each message keeps its live view so edits re-serialize the current tree and clicks resolve the current items. |
| Modals | Open and submit text inputs through the browser. A `ui.Modal` subclass's own `on_submit` runs with values written onto its `TextInput` children (like real discord.py); the inherited default no-op falls back to the `on_submit(interaction, values, modal_id)` handler. |
| Commands | Discover `app_commands.command`, render argument forms, coerce common types and choices. |
| Users | Fixed You/Alice/Bob/Carol fixtures; session-selected active user. |
| Guild permissions | Role-derived permissions with owner/admin handling. |
| Channel permissions | `@everyone`, combined role, then member overwrite precedence. |
| Interaction permissions | `permissions` for the active user and `app_permissions` for the mock bot. |
| Permission failures | `discord.Forbidden` for denied sends, channel deletes, message deletes, interaction responses, and follow-ups; runtime events include the deciding resolution step. |
| Components V2 bridge | Validated designs generate runnable `discord.py` source; bridge fixtures cover nested accessories, galleries, separators, spoiler containers, and nested controls. |
| Embeder provenance | `GET /api/embeder/info` reports the committed marker for the vendored local build; it does not contact DiscordEmbeder at runtime. |
| Runtime inspection | The browser State, Events, and Actions tabs read the current session state; State also shows active-user and bot permission results with resolver reasons, event/action rows can be expanded to inspect JSON-safe details, including failed attempts, and no new runtime state owner is added. Events link to their related actions and Actions link back to the triggering event and current State; message context tools link to related inspector entries where retained. The chat timeline updates keyed message rows, shows an informational member rail, groups nearby same-author messages only in Cozy mode, and honors reduced motion. |
| Scenarios | Version-1 local JSON scenarios save/replay message, component-click, modal-submit, and slash-command dispatches in one session; assertions cover messages/content/embed fields/components/channels/events. Replay stops on the first failed step and returns a bounded runtime snapshot. This is a local test utility, not a gateway/event bus or isolated runtime. |
| Script errors | Startup and dispatched callback exceptions expose type, message, and the innermost `<playground>` source line when available. Callback tracebacks remain available for inspection; editor navigation applies to the current single-file source. |
| Multi-file workspaces | A `bot.py` workspace runs through the playground runtime: the entry executes with real `__file__`/`__name__`, workspace-relative plain and `from .x import` imports resolve via a workspace-scoped finder, an entry `setup(bot)` coroutine is awaited, and cog commands/listeners register through `bot.add_cog` after `add_cog` re-binds. `workspace.json` may restrict imports to a `files` allowlist; absolute paths, `..`, outside symlinks, and non-allowlisted files are rejected. Workspace modules are unloaded between runs so re-runs re-import fresh. |
| Gateway events | `dispatch_event` delivers `on_member_join`, `on_member_remove` (stale member object, like real leave payloads), `on_member_update` (before/after, roles + nickname only), `on_guild_channel_create/delete`, `on_guild_role_create/delete`, `on_raw_reaction_add/remove`, and `on_reaction_add/remove` to module handlers and cog listeners. `RawReactionActionEvent` is a real discord.py object (`message_id`/`user_id`/`channel_id`/`guild_id`/`emoji`/`event_type`); `.member` is always None, matching real guild payloads — resolve the actor via `guild.get_member(payload.user_id)`. Reaction toggles fire raw first, then the constructed event: `on_reaction_add/remove` receive a genuine `discord.Reaction` (`emoji`, `count`, `me`, `message` with `content`/`author`/`reference`) plus the reacting `Member`. UI: member context menu (add/remove role, leave), channel right-click delete, message reaction picker. Editing a nickname on a profile card (or PUT `members/{id}/profile` with a changed `display_name`) fires `on_member_update` with the before/after snapshots; unchanged display names do not fire. |
| Reactions | Both raw and constructed reaction events are supported. Per-message reaction state (emoji → user list) is stored on the simulator message, rendered as pills, included in REST message payloads (`reactions` with `count`/`me`/`emoji`), and used to build the real `discord.Reaction` passed to `on_reaction_add/remove`. The final removal still fires `on_reaction_remove` with `count` 0 (the simulator does not keep an empty pill, like real clients). `payload.member` on raw events is never populated (same as real guild payloads). |
| Cog commands | Cogs added via `bot.add_cog` contribute `app_commands.Command` attributes to slash discovery; entry-`setup` and cog-`cog_load` coroutines are awaited once. Cog listeners are registered by `add_cog`/`load_extension` into `bot.extra_events` and dispatched by `Bot.dispatch`, so they observe the same gateway events as module-level listeners; an extension-loaded cog's `on_ready` fires from the injected READY payload. |
| Optional Discord identity | Server-side OAuth2 authorization-code flow with `identify` only, state validation, memory-scoped identity session, logout, generic provider errors, and callback-query access-log redaction on the production `web.run_app()` entry point; callers embedding `build_app()` must configure the same logger explicitly, and the flow does not import guilds or alter the simulator. |
| Channels | In-memory text channels with normalized names and duplicate suffixes. |
| Files | Small image files become inline data URIs; other files remain metadata chips. |

## Permission contract

The current default fixture intentionally allows ordinary users to send messages and keeps the bot operational. Tests may assign role permissions, channel overwrites, or a temporary member permission override to exercise failure paths.

Resolution order:

1. Guild-level permissions from `@everyone` and assigned roles.
2. Administrator bypass.
3. `@everyone` channel overwrite.
4. Combined role overwrites.
5. Member-specific overwrite.
6. The resolved permission result is checked by the operation; denial diagnostics identify the applicable overwrite/final-resolution step.

This covers the operations already represented in the playground. It does not claim to reproduce every Discord permission bit or every API-side validation rule.

## Known gaps

- No real gateway events or simulator REST requests. OAuth's identity request is the deliberate exception: it calls Discord only during an explicitly configured sign-in callback, never from simulator operations.
- Both `commands.command` prefix commands and slash commands are dispatched, and cog listeners (`@commands.Cog.listener()`) reach every event that goes through `bot.dispatch()` — pinned by acceptance tests for a raw gateway event, a constructed event, and an extension-loaded lifecycle listener.
- Workspace runs boot the saved `bot.py` (Run ignores the editor buffer while a bot.py workspace is connected); Run File executes the unsaved editor buffer through the same import machinery, and the mtime watcher live-reloads the armed file with workspace imports resolving. Hosted project boot (`bot_runtime.run_project`) remains the path for `main.py`-entry workspaces.
- No permission-management UI.
- No multi-guild state.
- No voice or stage model.
- No DMs, webhooks, forums, scheduled events, rate limits, or intent simulation.
- OAuth sessions are memory-only, do not survive restart, and do not provide guild discovery, account settings, real Discord data access, or real Discord actions. Callback-query redaction is guaranteed by the production `web.run_app()` wiring, not by arbitrary embedding callers that choose aiohttp's default access logger.
- Some mock methods are intentionally shallow and may accept arguments that real Discord would reject.

When adding a new compatibility feature, define the behavior first with a small test that follows the real user/runtime path. Avoid expanding the mock surface just to make an API listing look complete.
