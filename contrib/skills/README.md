# Contrib Skills

Optional skills that require external services or API keys. Not enabled by default.

## Installation

Two installation styles, depending on whether you want updates to flow with `git pull`.

### Option 1 — Reference (recommended)

Add the skill's directory to your agent's `extra_skill_paths` so the loader picks it up in place. `git pull` then keeps `SKILL.md` up to date automatically; downloaded binaries persist (they're already gitignored).

**Why `$VAR` over relative paths.** Relative entries in `extra_skill_paths` are anchored to `data/{agent_id}/`, not to the repo or the CWD. That only reaches the repo's `contrib/skills/` when `data_home` happens to live inside the repo (the default `./data` dev layout). Production deployments usually keep `data_home` somewhere stable like `~/.decafclaw/`, which is nowhere near the repo — relative paths will silently miss. A `$VAR` decouples the two.

In `data/{agent_id}/config.json`:

```json
{
  "extra_skill_paths": [
    "$DECAFCLAW_REPO/contrib/skills/linkding-ingest",
    "$DECAFCLAW_REPO/contrib/skills/mastodon-ingest"
  ]
}
```

`$DECAFCLAW_REPO` is auto-populated by the skill loader when running from a source checkout — it walks up from the installed package and uses the parent directory that contains both `contrib/` and `pyproject.toml`. No `.env` setting required for the common case.

For the very common pattern of pointing at a contrib skill, `$CONTRIB` is auto-populated as a shorthand for `$DECAFCLAW_REPO/contrib`, so you can write:

```json
{
  "extra_skill_paths": [
    "$CONTRIB/skills/linkding-ingest",
    "$CONTRIB/skills/mastodon-ingest"
  ]
}
```

If you need to override (point at a different checkout, run from a wheel-only install without `contrib/` adjacent, etc.), set either explicitly:

```bash
# .env
DECAFCLAW_REPO=/absolute/path/to/decafclaw-repo
# Or override CONTRIB directly if your contrib/ lives somewhere unusual:
# CONTRIB=/path/to/some/other/contrib
```

Explicit env values always win over auto-detection. `$CONTRIB` follows `$DECAFCLAW_REPO` unless you also set it explicitly.

Each entry points at a single skill directory (one with `SKILL.md` at its root). The loader runs `os.path.expandvars` + `~` expansion on every entry before scanning, so plain absolute paths and `~/...` also work. Use whichever fits your deployment.

(If `data_home` is the default `./data` location inside the repo, a relative `../../contrib/skills/<name>` will also work — but the `$VAR` form is portable across deployment layouts.)

Then download the required binaries (run from the repo root):

```bash
contrib/skills/linkding-ingest/download-binary.sh
```

And set the required environment variables (in `.env` or `config.json` `env` section).

### Option 2 — Copy (fork for customization)

If you want a fully detached copy you can edit per-deployment, copy the skill directory into your agent's admin-level skills folder:

```bash
cp -r contrib/skills/linkding-ingest data/{agent_id}/skills/
data/{agent_id}/skills/linkding-ingest/download-binary.sh
```

A skill at `data/{agent_id}/skills/<name>/` shadows any same-named entry in `extra_skill_paths`, so you can also start with Option 1 and switch to Option 2 later if you need to customize.

## Available Skills

### blog-ideas

A daily brainstorm pass: reviews the week-so-far across your ingested activity (`agent/pages/{bookmarks,mastodon,youtube,github,podcasts,music,kindle}`), your Obsidian daily journal (`journals/`), and your blog archive (`blog/drafts`, `blog/daily`, `blog/weeknotes`), then maintains a living tiered "blog ideas this week" page at `agent/pages/blog-ideas/{ISO-week}.md`. Exposes one tool, `blog_ideas_week`, that returns the deterministic ISO-week identity + page path so the agent never hand-computes weeks. Delivery rides the existing newsletter's scheduled-activity aggregation (no newsletter changes).

**Requires:** Nothing — but it's only useful if the vault already holds ingested activity (e.g. via `meta-ingest`) and a synced Obsidian vault with journal + blog folders.

**Schedule:** ships a `SCHEDULE.md` for a daily 06:00 UTC run, but as a contrib skill it's force-disabled — opt in by creating an overlay at `data/{agent_id}/schedules/blog-ideas.md` (copy the skill's `SCHEDULE.md` and set `enabled: true`). Also runs on demand via the `/blog-ideas` command.

### blog-develop

Develop any blog-post idea into a take-or-leave first draft via scout → interview → deep research → draft.

**Requires:** the `web_research` skill (web search + local-first page
reading) and a vault. No extra binaries; extraction needs no API key, and
web search works once any backend is configured (SearXNG, Brave, or Exa).

### kindle

Syncs highlights and notes from your Kindle library (`read.amazon.com/notebook`) into per-book vault pages under `agent/pages/kindle/`. Each book gets one page with frontmatter tracking the ASIN, title, author, and highlight count. Deleted highlights are moved to an `## Archived` section with a date stamp.

**Requires:** A Netscape-format `cookies.txt` file exported from a logged-in Amazon session. Place at `data/{agent_id}/secrets/kindle.cookies.txt` (or configure `skills.kindle.cookies_path`). No binary downloads needed.

**Smoke test:** `uv run python contrib/skills/kindle/smoke.py`

**Tests:** `make test-contrib` (or `uv run pytest contrib/skills/kindle/ -v`)

**Schedule:** Daily at 5am UTC (`0 5 * * *`). Gated by `skills.kindle.enabled` (default `false`); on-demand via `/kindle-sync` always works.

See [docs/skills/kindle.md](../../docs/skills/kindle.md) for full setup and configuration details.

### linkding-ingest

Fetches bookmarks from a [Linkding](https://github.com/sissbruecker/linkding) instance, reads the bookmarked content via Tabstack, and records insights to the wiki knowledge base. Delegates each bookmark to a child agent for parallel processing.

**Requires:** `LINKDING_URL`, `LINKDING_TOKEN` env vars, `linkding-to-markdown` binary

**Schedule:** Every 4 hours (`:45`)

### mastodon-ingest

Fetches recent posts from a Mastodon account and records interesting content to the wiki knowledge base.

**Requires:** `MASTODON_SERVER`, `MASTODON_ACCESS_TOKEN` env vars, `mastodon-to-markdown` binary

**Schedule:** Every 4 hours (`:30`)

### pelorus

Drive a shared Linux desktop (`linuxserver/webtop` on mandelbrot3) through Pelorus, the agentic interface built into Selkies: read a window's controls as text, click by reference, type, press keys, launch apps, screenshot. Acting tools annotate their target on a click-through status overlay so a person watching the desktop sees what the agent is about to do.

**Requires:** A Selkies desktop reachable over the LAN with `PELORUS=true` (`PELORUS_URL`, default `https://mandelbrot3:13083`). For the overlay, run `overlay.py` inside the container (`PELORUS_OVERLAY_URL`, default `http://mandelbrot3:13084`); it needs `python-xlib` (optionally `Pillow`) and degrades to log-only mode without them.

**Tests:** `uv run pytest contrib/skills/pelorus/ -v`

### rss-ingest

Fetches new items from subscribed RSS/Atom feeds (blogs, YouTube channels, podcast shownotes, newsletters) and records interesting content to the vault under `agent/pages/rss/`. Emits only items newer than the last run (per-feed incremental state, deduped by entry id; first sight of a feed defaults to the last 24h). The agent does all vault integration; the fetch script only produces markdown.

**Requires:** `uv` on `$PATH`. No API keys and no bundled binary — the fetch script declares `feedparser` via PEP 723 inline metadata, which `uv run` resolves into an isolated, cached environment on first run.

**Feeds:** managed via the fetch script (no direct file editing): `contrib/skills/rss-ingest/fetch.sh add <url> [name]` / `list` / `remove <url>`. Subscriptions live at `workspace/skill-state/rss-ingest/feeds.txt`.

**Tests:** pure logic runs in `make test`; the feedparser adapter is exercised via `uv run --with feedparser python -m pytest contrib/skills/rss-ingest/`.

**Schedule:** Every 4 hours (`0 */4 * * *`), **disabled by default** (contrib SCHEDULE.md is forced `enabled: false` — opt in via an overlay at `data/{agent_id}/schedules/rss-ingest.md`). Also runs on demand via `/rss-ingest`.

### meta-ingest

Unified successor to `linkding-ingest` + `mastodon-ingest`. Uses the [`me-to-markdown`](https://github.com/lmorchard/me-to-markdown) orchestrator to fetch **all** registered sources (Mastodon, Linkding, GitHub, Spotify, YouTube, Pocket Casts) over one shared time window, then fans out one child agent per source to analyze it and record insights to the vault (heavy content like article text stays in the children, never the parent).

**Requires:** `me-to-markdown` on `$PATH` (run `me-to-markdown install` + `me-to-markdown auth`). Per-source credentials live in `me-to-markdown`'s own config/env — this skill doesn't read them. No bundled binary / `download-binary.sh`.

**Schedule:** Every 12 hours (`:15`), **disabled by default** (contrib SCHEDULE.md is forced `enabled: false`). Coexists with `linkding-ingest` / `mastodon-ingest`; retire those schedules and enable this one once validated — see the skill's SCHEDULE.md.

### youtube-ingest

Syncs watched YouTube videos into per-video vault pages under `agent/pages/youtube/`. Reads watch history from a persistent Chrome/Chromium debug endpoint (CDP), keeps videos watched past a threshold, fetches transcripts with `youtube-transcript-api`, and writes one page per video with timestamped transcript lines. Also ingests a single URL or video ID on demand via `/youtube-ingest <url-or-id>`.

**Requires:** the `youtube-transcript-api` Python package (a project dependency) and a logged-in Chrome/Chromium debug endpoint. Configure it with `skills.youtube-ingest.cdp_url` (default `http://myriad-docker:9222`). The scheduled sync is gated by `skills.youtube-ingest.enabled` (default `false`); on-demand runs always work. Optional settings: `min_watch_percent`, `max_videos_per_sync`, `default_languages`, `vault_subfolder`.

**Tests:** `uv run pytest contrib/skills/youtube-ingest/`

**Schedule:** Daily at 5am UTC (`0 5 * * *`), **disabled by default** (contrib SCHEDULE.md is forced `enabled: false` — opt in via an overlay at `data/{agent_id}/schedules/youtube-ingest.md`).

### email-ingest

Fetches and ingests emails and newsletters from Fastmail (or standard IMAP) into markdown pages under `agent/pages/newsletters/` in your Obsidian vault. Converts HTML/plain-text multipart bodies into clean Markdown (stripping tracking pixels and scripts), extracts summaries, writes structured frontmatter, and marks processed messages as `\Seen` on IMAP while tracking folder `UIDVALIDITY` and high-water mark UIDs in `skill-state/email-ingest/state.json`.

**Requires:** Standard IMAP server with SSL support. Configure via environment variables (`IMAP_HOST`, `IMAP_PORT`, `IMAP_USERNAME`, `IMAP_PASSWORD`, `IMAP_FOLDER`, `EMAIL_OUTPUT_FOLDER`) or `config.json` (`skills.email-ingest.*`).

**Tests:** `uv run pytest contrib/skills/email-ingest/test_email_ingest.py`

**Schedule:** Every 2 hours (`0 */2 * * *`), **disabled by default** (contrib SCHEDULE.md is forced `enabled: false` — opt in via an overlay at `data/{agent_id}/schedules/email-ingest.md`). Also runs on demand via `/email-ingest`.

### writing-clearly

Edits prose drafts (docs, commit messages, replies, blog posts) using William Strunk Jr.'s *The Elements of Style* (1918). Exposes one tool, `edit_with_strunk(draft, focus="")`, which inlines the rulebook into a `delegate_task` child agent — the corpus (~12k tokens) never enters the parent conversation.

**Requires:** Nothing — public-domain corpus is bundled.

**Optional config:** `WRITING_CLEARLY_MODEL` env var to pin the child to a specific model; otherwise inherits the parent's active model.

Adapted from [obra/the-elements-of-style](https://github.com/obra/the-elements-of-style).

### git-essentials

Structured read-only Git probes for a workspace checkout: `git_status(path)` returns branch, ahead/behind, and staged/unstaged/untracked file lists as JSON; `git_diff(path, staged, file)` returns a unified diff with `--no-textconv --no-ext-diff` hardening; `git_log(path, limit)` returns recent commits as `{hash, subject, author, date}` records. Removes the confirmation friction and terminal-output parsing of shell `git status`/`git diff`/`git log` for read-only situational awareness. Mutations stay in the shell.

**Requires:** Nothing beyond a Git checkout at the workspace path. Read-only: no commit, checkout, rebase, or config writes.

**Tests:** `uv run pytest contrib/skills/git-essentials/test_git_essentials.py`

### computer-use

Collaborative control of a shared `linuxserver/webtop` desktop: `computer_use_open_desktop` opens the live Selkies desktop in a Canvas `web_frame` tab so the user watches alongside the chat and can take over with real mouse and keyboard, while the agent drives the desktop through whatever control surface the conversation has (the pelorus skill's tools, or a Computer-Use MCP server). The skill carries an observe-act-verify loop and a handoff protocol: pause before credentials, 2FA, captchas, and destructive steps; yield when a human is steering; resume from a fresh screenshot.

**Requires:** A running webtop desktop (default `https://mandelbrot3:13083`, override with `COMPUTER_USE_WEBTOP_URL` or `skills.computer-use.webtop_url`) plus a control surface (pelorus tools or a Computer-Use MCP server). The desktop's origin must be in `widgets.web_frame.allowed_origins` when accessed by Tailscale MagicDNS hostname — see [Computer Use docs](../../docs/skills/computer-use.md).

**Tests:** `uv run pytest contrib/skills/computer-use/test_computer_use.py`
