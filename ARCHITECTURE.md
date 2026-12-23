# Architecture

Why the system is shaped the way it is. The code itself is the spec for *what* runs; this doc captures the *why* behind the non-obvious choices.

## Plaud ingest: pull from cloud, not device

The Plaud Note device auto-deletes recordings once its companion app uploads them. Pulling via USB only ever catches unsynced files. The cloud has everything (audio + transcripts + summaries).

We use Plaud's official developer API — the one its own CLI and MCP server use (`mcp.plaud.ai`, read operations at `POST /api/v2/read/<operation>`). `sync/plaud_api.py` is our small client for it. Its shapes were taken from Plaud's published CLI source (`@plaud-ai/cli`); there's no reference documentation for them.

Rejected, and retired: scraping the web app. Before the official API existed (it went public 2026-05-12), sync copied the web session token out of a Chrome profile and called the web app's private endpoints. In July 2026 Plaud replaced web sessions with 24-hour tokens and started rejecting the old one — answering HTTP 200 with `{"status": -3900}`, which our client read as an empty list, so sync "succeeded" with nothing for months. Copying a token from a running Chrome also fought Chrome's file locks, with the app itself open in that Chrome.

## Plaud auth: OAuth on Plaud's own sign-in page

The user's Plaud account signs in with Apple (and is linked to Google); Plaud offers no way to add a password. The official API signs in with OAuth 2.1 + PKCE in the browser, on Plaud's own page, so whichever way the account signs in works unchanged.

- **Our own client.** Each install registers itself with Plaud (dynamic client registration, `POST /register`, cached in `.plaud-client.json`) as "Grandpa Memoirs". Plaud's CLI also carries a hardcoded client id for its older flow; borrowing that would mean posing as Plaud's own tool.
- **Sign-in from the app.** The Check screen's **Sign in to Plaud** sends the tab to Plaud's authorize page; Plaud sends it back to `http://127.0.0.1:8000/api/plaud/callback`, where the server exchanges the code and saves the tokens (`.plaud-tokens.json`), then returns the tab to the Check screen.
- **Renewal.** Access tokens are short-lived and renewed from the refresh token ~60s before expiry, or once when the API rejects one early. Plaud may rotate refresh tokens and end the whole sign-in if a used one is presented again, so renewal runs under a cross-process file lock and re-reads the tokens after taking it — the server (Check screen, auto-sync) and a sync subprocess can both need one at once.
- **Signed out vs unreachable.** `PlaudSignedOut` (no tokens, or a renewal refused: 400 `invalid_grant`, 401, 403) means only a fresh sign-in helps, and the UI offers the button. A network failure says nothing about the sign-in and never discards tokens.

How long a refresh token survives disuse isn't published (scheduled sync keeps it in use — see Sync below). The Check screen shows when the sign-in was last renewed, so the real lifetime can be learned.

## Claude Code invocation: per-request subprocess

Each user message → one `claude -p` subprocess, the prompt on stdin (it routinely passes 30KB; Windows caps a command line at ~32KB). Conversation history is managed by us and replayed in the prompt every turn. Simpler than maintaining a persistent process, easier to debug, more reliable across long sessions.

The chat endpoint uses `--output-format stream-json --include-partial-messages` so the backend can forward `text_delta` events to the browser as Server-Sent Events for live streaming. Without this, `claude -p` buffers stdout until completion when stdout is a pipe.

`--permission-mode acceptEdits` is set so the model can write memoir files into the stories dir without blocking on a permission prompt that nobody can answer in non-interactive mode.

Failures need care: `claude -p` reports nearly all of them (not signed in, usage limit, network, unknown model) as its final `result` event with `is_error`, on stdout, exiting 1 with an empty stderr. `web/claude_cli.py` reads them from there and pairs claude's raw message with a plain-language instruction for the user; the chat shows both, and the Ideas generator uses the same runner. `login-claude.bat` signs Claude in or switches its account.

## Prompt composition

Human-written instructions live in `prompts/` (system + task) and `skills/` (playbooks). Per-machine context (`bio.md`, `recording-summaries.md`) lives in the user's `stories_root`. The backend's `web/prompts.py` reads all of these on every turn and inlines them into the prompt — no caching, no symlinks. The subprocess CWD is the stories dir so Claude can `Read` the actual recordings and `Write` memoirs there.

Prompt templates are markdown files, not Claude Code slash commands. Easier to maintain, easier to test, decoupled from Claude Code internals.

## Archival data shape: opt-out, not opt-in

Each recording is stored as `recordings/YYYY-MM-DD_HH-MM-SS/{audio.<ext>, data.json}`, the folder named by recording start time. `sync/archive.py` owns this format: sync writes through it, and the server, the summary index and Claude's prompt read through it.

`data.json` is Plaud's responses verbatim — `listing` (the recording's row from `list_recordings`), `recording` (`get_recording`) and `contents` (every text content object, as the raw pages `read_content` returned) — minus only the download links, which expire within a day.

We deliberately *don't* decompose into `transcript.txt`, `summary.md`, `metadata.json` separate files at ingest time. Future analyses might want fields we didn't think were important now; an opt-out approach (save everything that survives URL expiry) preserves optionality. Derived views (plain-text transcripts, speaker-formatted output) are computed at read time. The same choice makes a wrong guess about a field name cheap: only the reader changes, nothing is re-downloaded.

Recordings archived from the retired web API are re-fetched through the official one on the first sync that sees them, matched by Plaud file id, else by start time (folder name) — some recordings start a second apart, so a start time rounded differently could otherwise land in a neighbour's folder. Their old record stays beside the new as `data-v1.json`. The reader still understands that old shape (`{detail, fetched_content}`, transcript at `source_transaction:...`, summary at `auto_sum:...`), so a recording Plaud can no longer serve keeps working. If Plaud's recordings matched none of the existing folders either way, sync refuses to run rather than file every recording again under new names.

## Web app launcher: on-demand, not auto-start

A single shortcut runs `launch.py`, which:

1. Runs `git pull --ff-only`, so every fix pushed to GitHub reaches the laptop on its next launch; if that brought new code, shuts down the running backend so step 3 starts the new one. Each attempt's outcome goes to `launcher.log`.
2. Checks if the backend is already listening on port 8000 — if so, skips startup, just opens the browser. Idempotent: double-tap doesn't crash.
3. Otherwise starts the FastAPI backend as a detached subprocess in a new console.
4. Waits up to 10 seconds for `/api/health` to respond.
5. Opens the default browser to `http://127.0.0.1:8000/`.

FastAPI cold-start is ~1–2s, negligible. The backend stays running until reboot (we have no idle-timeout shutdown — simpler).

Rejected: Windows service (overkill, debug-hostile), startup-folder auto-start (always-on overhead, more state to manage), uvicorn `--reload` (flaky on Windows; orphaned multiprocessing workers held the port and served stale code across taskkill attempts during development). The server is restarted via `POST /api/shutdown` (graceful, sets `uvicorn.Server.should_exit = True`) instead of `taskkill /F`.

## Voice input: Web Speech API in-browser

Voice is the headline accessibility feature (shaky-hand users want to minimize keyboard). We use the browser's built-in Web Speech API rather than a local Whisper install — zero setup, instant feature, decent quality. Permissions persist across sessions because we serve from `http://127.0.0.1:8000` rather than `file://` (and always that host: `localhost` would be a different origin with its own permission).

Falls back to text input if the browser doesn't support it (mic button is hidden by feature-detection). Chrome and Edge both support it on Windows.

## Sync: what gets fetched, and when

Each listing row is expected to carry a version stamp that changes whenever Plaud updates the recording — a transcript finishing, a summary regenerated (`version_ms`, per Plaud's CLI; `archive.listing_version` tries the likely names). Sync compares it with the stamp stored in that recording's `data.json` and fetches only on a change or missing audio; everything else costs no request. If no stamp turns up, a recording keeps being fetched until its transcript and every content object have arrived. The archive is its own record of what's been fetched, so there's no separate manifest to drift from it.

Plaud's rate limit is undocumented (its CLI implies a per-minute window). On HTTP 429 the client waits `Retry-After` (or 60s) and carries on, and the sync status says it's waiting.

Sync runs at server start and every four hours while the server is up, besides the Sync button: it keeps recordings current without anyone remembering, and keeps the Plaud refresh token in use.

Only one sync runs at a time: the server checks its job status (and whether that job's process is alive) before starting one. `sync.lock` adds the same guard for `sync.py` run by hand; the server clears a lock its dead job left, and a hand run treats one older than 30 minutes as stale.

If Plaud lists no recordings while some are archived — most likely someone signed in with a different Plaud account — sync fails with that explanation rather than finishing "successfully" with nothing new.

## Diagnosing from a distance

The developer isn't on site, and the user can't read a traceback. So every failure surfaces twice: a plain-language line saying what to do, and the raw detail beside it for the developer.

- **Background jobs** (sync, ideas — `web/jobs.py`) each own a status file the UI polls. The server writes "running" before spawning the job, so the UI never shows the previous result while Python starts; the job writes its pid with every update, so the server can tell a dead job from a running one and report it rather than showing "syncing…" forever.
- **The Check screen** (`web/check.py`, opened by tapping the sync status) tests each dependency — internet, Claude's sign-in and a real test message, the Plaud sign-in against the live API (with the newest recording Plaud has and how many aren't downloaded yet), the last sync and ideas runs, the code version — and shows the ends of the logs. It's built to be photographed and texted.
- **Logs**: `server.log`, `sync.log` and `ideas.log` in the stories root; `launcher.log` beside the launcher (it must work even if `config.json` is broken). The launcher logs every auto-update attempt: a laptop that has silently stopped pulling never receives a fix, so that failure has to be visible.

## Risks we know about

- **Plaud API drift.** The official API is young and its response shapes are undocumented. Mitigation: raw archival (a reader fix, not a re-download) and a small, contained client.
- **Sign-in lapsing.** A refresh token can be revoked or expire from disuse. Sync then reports it and the Check screen offers Sign in to Plaud — which needs someone who knows the Apple/Google login, on the laptop.
- **Web Speech API outages.** Sends audio to Google's servers; could fail. Text fallback always visible.
- **Backend crash mid-session.** Frontend shows a clear "offline" indicator; user re-taps the desktop shortcut to relaunch.
- **Disk fill.** Every MP3 is ~4MB per 15min recording. Not addressed in v1 — noted for the user to monitor.

## Conventions

Tabs for indentation. Braces on the same line. Minimize comments — explain *why* not *what*. All paths flow from `config.json`, never hardcoded. The Plaud client, its sign-in and the archive format are each isolated in one file, so a change on Plaud's side means patching one place.
