# myschoolapp-mcp

An MCP (Model Context Protocol) server for Blackbaud K-12 schools at
`*.myschoolapp.com`. It lets an AI assistant answer questions like "what's due
this week", "what do I need on the midterm for an A-", or "open the study guide
my teacher posted", using your own signed-in session and nothing your account
can't already see.

Works with [Hermes Agent](https://hermes-agent.nousresearch.com/docs/),
[Codex](https://github.com/openai/codex),
[OpenClaw](https://docs.openclaw.ai/),
[Claude Code](https://claude.com/claude-code), and any other MCP client that
supports stdio servers.

> **Unofficial.** Not affiliated with Blackbaud. Endpoints were
> reverse-engineered from network traffic on one school's deployment, as a
> student. Other schools may differ; if a tool doesn't fit yours, the
> `api_request` escape hatch reaches any endpoint.

## Tools

**Assignments**

| Tool | What it does |
|---|---|
| `assignments` | What's due, missing and recently due, grouped by date, with points and descriptions |
| `missing_assignments` | Everything flagged missing or overdue |
| `assignments_in_range` | Search by text, or list any date range |
| `assignment_detail` | One item in full: description, attachments, submission, score, comment, rubric |

**Grades**

| Tool | What it does |
|---|---|
| `gradebook` | Current grade in every class |
| `grade_breakdown` | What a grade is made of, checked against the posted one |
| `grade_projection` | "What do I need on the final?" and "what if I get an 85?" |
| `recent_grades` | Scores and teacher comments on graded work |
| `report_card` | List report cards, or save one as a PDF; the only source for past years |

**Classes and files**

| Tool | What it does |
|---|---|
| `classes` | Classes with teacher, email, room and section id |
| `class_page` | What a teacher posted: notes, syllabus, files, links, topics |
| `topic` | The contents of a topic (a unit's folder of material), searchable |
| `class_roster` | Teachers and classmates with email |
| `download_file` | Save an attachment, syllabus or handout to this computer |

**Schedule and school life**

| Tool | What it does |
|---|---|
| `schedule` | A day, or up to 31 days, with special-day notes and announcements |
| `attendance` | Totals per category, and each absence and tardy with its reason |
| `conduct` | Infractions and points |
| `group_membership` | Advisory, teams, dorm, activities, communities |
| `calendar_events` | School, group and athletic events, with game results |
| `calendar_list` | The calendars and ids `calendar_events` can filter by |
| `activity_feed` | News, new assignments and events, newest first |
| `official_notes` | Notes teachers and staff sent about you |
| `directory_search` | Find a teacher, staff member or student |
| `directory_list` | The directories your account can search |

**Account**

| Tool | What it does |
|---|---|
| `whoami` | Who the session belongs to, and whether it still works |
| `school_years` | Your school years, with grade level, advisor and dorm |
| `student_terms` | Terms and their ids, for looking at a term other than the current one |
| `config` | The resolved settings |
| `cookie_refresh` | Sign in again |
| `api_request` | Call any other endpoint on the school's site; read-only unless you allow writes |

## Install

Requires Python 3.10+ and an authenticated school account. The commands
below use a virtual environment on Linux/macOS; on Windows, activate
`.venv\Scripts\Activate.ps1` instead.

```bash
git clone https://github.com/6a6179/myschoolapp-mcp.git
cd myschoolapp-mcp
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

Only automatic cookie refresh needs a Playwright browser installation:

```bash
python -m playwright install chromium
```

If you import an existing browser cookie instead, skip that step. Browser
system dependencies may also be needed on minimal Linux installations.

## Configure

Copy the template and fill it in:

```bash
cp .env.example .env
chmod 600 .env  # Linux/macOS
```

Edit `.env` locally. Do not paste passwords or session cookies into chat or
commit them to Git. You need:

- `MSA_SUBDOMAIN`: the bit before `.myschoolapp.com`.
- `MSA_STUDENT_ID`: your numeric user id. Log in to the site and find it in
  DevTools > Network on any `/api/user/profiletabs?showuserid=<this-number>`
  request.
- A way to sign in; see below.

Optional:

- `MSA_TIMEZONE`: your **school's** IANA timezone, such as `America/New_York`.
  It decides what "today" is. Default `UTC`.
- `MSA_SCHOOL_YEAR`: such as `2026 - 2027`. Default: from today's date.
- `MSA_PERSONA_ID`: 2 = student (default), 3 = parent.
- `MSA_DOWNLOAD_DIR`: where files are saved. Default
  `~/.myschoolapp-mcp/downloads`.

### Signing in

**Reuse a signed-in browser (best: no stored password, 2FA works).** Set
`MSA_BROWSER` to a Chromium that you signed in to the school with: either its
user-data-dir (start it with `--remote-debugging-port=0`) or a CDP URL like
`http://127.0.0.1:9222`. A refresh opens a tab there, lets the identity provider
sign in silently, copies the school's cookies and closes the tab. Choose "Stay
signed in" when you sign in, or the next refresh after a browser restart will
need you again. Set `SCHOOL_EMAIL` too, for the page that asks for it.
`MSA_BROWSER_START` is an optional command that starts the browser when it is
not running. Anyone who can reach that debugging port controls the browser, so
keep it on loopback.

**Stored password.** Set `SCHOOL_EMAIL` and `SCHOOL_PASS`. Playwright then
signs in through Microsoft. This does not work with 2FA.

Either way, `myschoolapp-mcp-refresh` (or the `cookie_refresh` tool) writes
`~/.myschoolapp-mcp/cookie.txt`.

**Your own cookie.** Set `MSA_COOKIE` to a raw header string, or
`MSA_COOKIES_FILE` to a file (JSON, Netscape `cookies.txt` or raw header).
These win over `cookie.txt` when the server starts, so remove a stale one.

**Signing in again by itself.** Sessions can end within hours. With
`MSA_AUTO_REFRESH=true` and one of the first two methods, the server signs in
once when a request finds the session dead, then repeats the request. It is off
by default, because it means a tool call can start a login. It waits 60 s
between attempts.

`cookie.txt` is a full session credential, and `.env` may hold your password.
The refresh writes `cookie.txt` with `0600` permissions; keep both private.

## Register with an MCP client

Use absolute paths to the installed executable and `.env`. A desktop app
or gateway does not necessarily inherit your activated virtual environment
or start in the repository directory. Replace `/absolute/path/to` below
with your actual installation path.

### Hermes Agent

After configuring authentication:

```bash
hermes mcp add myschoolapp \
  --command /absolute/path/to/myschoolapp-mcp/.venv/bin/myschoolapp-mcp \
  --env MSA_ENV_FILE=/absolute/path/to/myschoolapp-mcp/.env
hermes mcp test myschoolapp
```

The add command prompts for which tools to enable. A successful test
confirms the connection and tool discovery; call `whoami` to check the
school session and `config` to check the resolved year/timezone.

For an already-running Hermes session, send `/reload-mcp` after adding
the server or updating its source/configuration. This reconnects MCP
servers without restarting the gateway. A separate CLI test does not
refresh the running chat's connection.

### Claude Code

Add to `~/.claude.json`:

```json
{
  "mcpServers": {
    "myschoolapp": {
      "command": "/absolute/path/to/myschoolapp-mcp/.venv/bin/myschoolapp-mcp",
      "env": {
        "MSA_ENV_FILE": "/absolute/path/to/myschoolapp-mcp/.env"
      }
    }
  }
}
```

### Codex

With [Codex CLI](https://github.com/openai/codex) installed and the school's
authentication configured in `.env`, register the stdio server:

```bash
codex mcp add myschoolapp \
  --env MSA_ENV_FILE=/absolute/path/to/myschoolapp-mcp/.env \
  -- /absolute/path/to/myschoolapp-mcp/.venv/bin/myschoolapp-mcp
codex mcp list
```

Alternatively, add the equivalent configuration to `~/.codex/config.toml`:

```toml
[mcp_servers.myschoolapp]
command = "/absolute/path/to/myschoolapp-mcp/.venv/bin/myschoolapp-mcp"

[mcp_servers.myschoolapp.env]
MSA_ENV_FILE = "/absolute/path/to/myschoolapp-mcp/.env"
```

Start a new Codex session and use `/mcp` to inspect the active connection,
then ask it to call `whoami` to verify school access. `codex mcp list`
shows saved configuration, not a successful school login. The Codex IDE
extension shares this configuration; restart the extension after editing
it. See the [Codex MCP documentation](https://developers.openai.com/codex/mcp/)
for more client options.

### OpenClaw

On an OpenClaw version with native MCP client support, register the server
after configuring the school's authentication in `.env`:

```bash
openclaw mcp add myschoolapp \
  --command /absolute/path/to/myschoolapp-mcp/.venv/bin/myschoolapp-mcp \
  --env MSA_ENV_FILE=/absolute/path/to/myschoolapp-mcp/.env
openclaw mcp doctor myschoolapp --probe
```

Alternatively, merge this into `~/.openclaw/openclaw.json`, preserving your
other settings and servers:

```json
{
  "mcp": {
    "servers": {
      "myschoolapp": {
        "command": "/absolute/path/to/myschoolapp-mcp/.venv/bin/myschoolapp-mcp",
        "env": {
          "MSA_ENV_FILE": "/absolute/path/to/myschoolapp-mcp/.env"
        }
      }
    }
  }
}
```

The probe checks server startup and MCP capabilities, not school login;
ask the agent to call `whoami` to verify authenticated access. Restart the
running OpenClaw gateway/agent after configuration changes as needed:
`openclaw mcp reload` only clears caches in its own CLI process, not another
running gateway. The `coding` and `messaging` tool profiles expose MCP
tools; `minimal` or an explicit `bundle-mcp` deny rule can hide them.

These instructions use OpenClaw's native `mcp.servers` registry, not
mcporter's separate configuration. They follow the
[official MCP documentation](https://docs.openclaw.ai/cli/mcp);
OpenClaw-specific end-to-end testing is not part of the verification
snapshot below.

### Environment-file lookup

The server looks for `.env` in this order: `$MSA_ENV_FILE`, current
working directory, `~/.myschoolapp-mcp/.env`, then walking up from the
installed package to the project root. If your client launches it from
an unrelated working directory, set `MSA_ENV_FILE` explicitly as above
or copy your `.env` to `~/.myschoolapp-mcp/.env`. On Windows, point the
client to `.venv/Scripts/myschoolapp-mcp.exe` and use your absolute paths.

## Good to know

- **Grades.** `grade_breakdown` rebuilds each grade from its parts (weighted
  categories or total points, per-item multipliers, dropped scores, extra
  credit) and says whether that matches the posted grade. `grade_projection`
  refuses to answer when it doesn't, rather than guess.
- **Past years.** Schools close the gradebook when a year ends, so past grades
  come from `report_card`. For lists, pass a `school_year` label from
  `school_years`, plus a `duration_id` from `student_terms`.
- **Unpublished scores.** The site's API can include scores and comments a
  teacher has not published. These tools leave them out.
- **Errors.** `auth_expired` means the session is dead: run `cookie_refresh`.
  `access_denied` means it is fine but the school doesn't allow this, so
  retrying won't help. When one part of an answer fails, the rest is still
  returned, with a `note`. A `status` of 207 or 502 marked
  `status_source: synthetic` sums up several requests.
- **Raw data.** The assignment, class, schedule, calendar and gradebook tools take
  `full=True` for the site's own response.
- **Security.** Requests, including every redirect, are pinned to your school's
  HTTPS host. Downloads may follow a redirect to a file host, without the
  cookie. `api_request` accepts only GET, HEAD and OPTIONS unless the server is
  started with `MSA_ALLOW_WRITES=true`. The other tools change nothing on the
  site; saving a report card asks it to render a PDF, as clicking it would.
- **School-specific ids.** `official_notes` uses category 22, which may differ
  at your school.
- **Login breaks.** The Microsoft sign-in page changes now and then. Set
  `HEADLESS=False` and watch what happens.

## Changes in 0.4

Fixed:

- `assignments` left out work that was assigned before its three-week window,
  so long-running projects and exams could be missing from "what's due".
- `grade_breakdown` was wrong for total-points classes and for assignments with
  a multiplier.
- A page the school doesn't let you see was reported as an expired session, and
  set off a login.
- `assignment_detail` never returned the score, and rubric results had no names.
- `activity_feed` returned its first page again instead of the next one.

Removed, and what to use instead:

| Removed | Use |
|---|---|
| `daily_announcement` | `schedule` |
| `report_card_templates`, `transcript_templates` | `report_card` |
| `grade_levels` | `school_years` |
| `assignment_status_labels` | `status` is now a word |
| `official_note_types`, `assignment_options`, `calendar_actions`, `directory_info`, `directory_facets` | `api_request` |

Results are smaller and dates now look like `Tue 2027-01-05 1:10 PM`. Fields
that are empty or false are left out. In `grade_breakdown`, `weight_raw` and
`weight_pct` became `weight` and `counts_now_pct`.

## Development

With the virtual environment activated:

```bash
python -m pip install -e '.[dev]'
python -m ruff check src tests scripts
python -m pytest -q
```

The tests use made-up data and never touch your session or settings.
`scripts/probe_api.py` opens a browser and writes every `/api/` request the site
makes to `scripts/capture.jsonl`, which is how these endpoints were found. That
file holds your personal data; it is ignored by Git.

## Credits

Cookie refresh approach adapted from
[6a6179/myschoolapp-shit](https://github.com/6a6179/myschoolapp-shit).

## License

MIT. See [LICENSE](LICENSE).
