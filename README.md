# myschoolapp-mcp

Ask your AI assistant about school. This is an
[MCP server](https://modelcontextprotocol.io) that connects it to your school's
`myschoolapp.com` site (Blackbaud), signed in as you.

> **You:** What do I need on the bio midterm to finish with a 90?
>
> **Assistant:** A 92. You have an 89.5 now, and the midterm is worth 20%.

You can also ask things like:

- What's due this week? Am I missing anything?
- Why is my history grade an 84?
- Open the study guide my chem teacher posted and quiz me on it.
- What classes do I have tomorrow?
- How many times have I been late this semester?
- Get me last year's report card.

It works with Claude Code, Codex, Hermes Agent, OpenClaw and any other MCP
client that can run a local server.

This project is unofficial and has no connection to Blackbaud. It was built and
tested with a student account at one school that signs in through Microsoft.
Other schools may work differently, and parent accounts are untested.

## Setup

You need a `myschoolapp.com` account, Chrome, and
[uv](https://docs.astral.sh/uv/getting-started/installation/), which installs
the server and the right Python for it.

### 1. Install the server

```bash
uv tool install git+https://github.com/6a6179/myschoolapp-mcp
```

To update it later, run `uv tool upgrade myschoolapp-mcp`.

### 2. Add your settings

Create a file at `~/.myschoolapp-mcp/.env` with your own values:

```bash
MSA_SUBDOMAIN=yourschool
MSA_STUDENT_ID=1234567
MSA_TIMEZONE=America/New_York
SCHOOL_EMAIL=you@yourschool.org
MSA_BROWSER=~/.myschoolapp-mcp/browser
MSA_AUTO_REFRESH=true
```

- `MSA_SUBDOMAIN` is the first part of your school's address:
  `yourschool.myschoolapp.com`.
- `MSA_STUDENT_ID` is in the address bar when you open Profile from the account
  menu: `#profile/1234567/contactcard`.
- `MSA_TIMEZONE` is your school's
  [time zone name](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones).

### 3. Sign in

You sign in yourself, in a Chrome window that the server can copy the session
from. It never needs your password, and two-factor sign-in works. Chrome only
allows this in a separate profile, so open one:

```bash
# macOS
open -na "Google Chrome" --args --remote-debugging-port=0 \
  --user-data-dir="$HOME/.myschoolapp-mcp/browser"

# Linux
google-chrome --remote-debugging-port=0 \
  --user-data-dir="$HOME/.myschoolapp-mcp/browser"
```

```powershell
# Windows (PowerShell)
Start-Process chrome '--remote-debugging-port=0', "--user-data-dir=`"$HOME\.myschoolapp-mcp\browser`""
```

Sign in to your school's site in that window, and say yes if it offers to keep
you signed in. Then run this in another terminal:

```bash
myschoolapp-mcp-refresh
```

It prints `Saved ... cookies` when it worked. School sessions end within hours,
but the server repeats this step by itself as long as that window is open.

Can't do it this way? See [other ways to sign in](#other-ways-to-sign-in).

### 4. Connect your assistant

Run the command for the one you use. In PowerShell, put it all on one line
without the `\` characters, and use `$HOME\.local\bin\myschoolapp-mcp.exe` as the
server.

**Claude Code**

```bash
claude mcp add myschoolapp --scope user \
  -e MSA_ENV_FILE="$HOME/.myschoolapp-mcp/.env" \
  -- "$HOME/.local/bin/myschoolapp-mcp"
```

**Codex**

```bash
codex mcp add myschoolapp \
  --env MSA_ENV_FILE="$HOME/.myschoolapp-mcp/.env" \
  -- "$HOME/.local/bin/myschoolapp-mcp"
```

**Hermes Agent**

```bash
hermes mcp add myschoolapp \
  --env MSA_ENV_FILE="$HOME/.myschoolapp-mcp/.env" \
  -- "$HOME/.local/bin/myschoolapp-mcp"
```

**OpenClaw**

```bash
openclaw mcp add myschoolapp \
  --command "$HOME/.local/bin/myschoolapp-mcp" \
  --env MSA_ENV_FILE="$HOME/.myschoolapp-mcp/.env"
```

**Anything else** that takes a JSON config (use full paths, not `~`):

```json
{
  "mcpServers": {
    "myschoolapp": {
      "command": "/home/you/.local/bin/myschoolapp-mcp",
      "env": { "MSA_ENV_FILE": "/home/you/.myschoolapp-mcp/.env" }
    }
  }
}
```

Now start a new chat and ask "who am I on myschoolapp?" If it answers with your
name and school year, you're done.

## Privacy and safety

**Your assistant's provider sees what the tools return.** That includes your
grades, and other people's names and emails when you look up a class or a person.

**It can't change anything on the site** unless you let it. The tools only read.
`api_request` can reach any page on the site, but it can't submit anything
unless you set `MSA_ALLOW_WRITES=true`.

**Keep `~/.myschoolapp-mcp` private.** `cookie.txt` in there works like being
signed in as you, and it's only ever sent to your school's own site. The
`browser` folder holds your sign-in too. Other programs on your computer can
control that Chrome window while it's open, so use it only for school.

**You only see what you're meant to.** The site sometimes sends scores that a
teacher hasn't published yet. The tools leave those out.

## Tools

Your assistant picks these by itself, so this list is just to show what's there.
Tools that take a class accept part of its name, like "calc".

**Assignments**

| Tool | What it does |
|---|---|
| `assignments` | What's due, missing and recently due, with points and descriptions |
| `missing_assignments` | Everything marked missing or overdue |
| `assignments_in_range` | Search assignments, or list them between two dates |
| `assignment_detail` | One assignment in full, with attachments, score, comment and rubric |

**Grades**

| Tool | What it does |
|---|---|
| `gradebook` | Your current grade in every class |
| `grade_breakdown` | What a grade is made of: categories, weights, dropped scores |
| `grade_projection` | What you need to reach a grade, or what a score would do to it |
| `recent_grades` | Your latest scores, with teacher comments |
| `report_card` | Lists report cards and saves them as PDFs, including past years |

**Classes**

| Tool | What it does |
|---|---|
| `classes` | Your classes, with teacher, room and grade |
| `class_page` | What a teacher posted: notes, files, links and topics |
| `topic` | Everything inside one topic |
| `class_roster` | Who teaches and takes a class, with emails |
| `download_file` | Saves an attachment or handout to your computer |

**Schedule and school life**

| Tool | What it does |
|---|---|
| `schedule` | Your schedule for a day, or up to 31 days at once |
| `attendance` | Absences and tardies, as totals or one by one |
| `conduct` | Infractions and points |
| `group_membership` | Your advisory, teams, dorm, activities and communities |
| `calendar_events` | School events and games, with results |
| `calendar_list` | The calendars you can filter events by |
| `activity_feed` | News, new assignments and events, newest first |
| `official_notes` | Notes that teachers and staff sent about you |
| `directory_search` | Finds teachers, staff and students |
| `directory_list` | The directories you can search |

**Account**

| Tool | What it does |
|---|---|
| `whoami` | Who you're signed in as |
| `school_years` | Your past and current school years |
| `student_terms` | The terms in a school year |
| `config` | The settings in use |
| `cookie_refresh` | Signs in again |
| `api_request` | Reads anything on the site that the other tools don't cover |

### How grades are calculated

`grade_breakdown` rebuilds your grade from every score and compares it with the
one your school posted. `grade_projection` uses the same math. If the two grades
don't match, it tells you and won't make a projection.

## Settings

These go in `~/.myschoolapp-mcp/.env`. Only the first two are required.

| Setting | Default | What it does |
|---|---|---|
| `MSA_SUBDOMAIN` | | Your school's part of the address |
| `MSA_STUDENT_ID` | | Your user ID |
| `MSA_TIMEZONE` | `UTC` | Your school's time zone, which decides what "today" is |
| `MSA_SCHOOL_YEAR` | this year | For example `2026 - 2027`, with the spaces |
| `MSA_PERSONA_ID` | `2` | `2` for a student, `3` for a parent |
| `MSA_DOWNLOAD_DIR` | `~/.myschoolapp-mcp/downloads` | Where files are saved |
| `MSA_BROWSER` | | The Chrome profile to copy the session from, or its debugging address |
| `MSA_BROWSER_START` | | A command that opens that browser if it's closed. It has to return once the browser is ready |
| `MSA_AUTO_REFRESH` | `false` | Signs in again by itself when the session ends |
| `SCHOOL_EMAIL` | | Filled in on the sign-in page |
| `SCHOOL_PASS` | | Only for signing in with a password |
| `MSA_COOKIE` | | Only for using your own cookie |
| `MSA_COOKIES_FILE` | `~/.myschoolapp-mcp/cookie.txt` | Where the session is kept |
| `MSA_ALLOW_WRITES` | `false` | Lets `api_request` submit changes to the site |
| `HEADLESS` | `True` | Set to `False` to watch a password sign-in |
| `TIMEOUT` | `30000` | How long each password sign-in step can take, in milliseconds |

`MSA_ENV_FILE` tells the server where this file is, so it goes in your
assistant's config. Without it, the server would use a `.env` from the folder
you're working in, if there is one.

### Other ways to sign in

**With a password.** This doesn't work with two-factor sign-in, and it only
supports Microsoft accounts. Remove `MSA_BROWSER`, set `SCHOOL_EMAIL` and
`SCHOOL_PASS`, and install the browser it uses:

```bash
uv tool install --with-executables-from playwright git+https://github.com/6a6179/myschoolapp-mcp
playwright install chromium
```

Then run `myschoolapp-mcp-refresh`. Your password stays in `.env` as plain text,
so on macOS and Linux run `chmod 600 ~/.myschoolapp-mcp/.env`.

**With your own cookie.** Copy the `Cookie` header from any request to the
school's site in your browser's developer tools, and set it as `MSA_COOKIE`.
You'll have to replace it each time the session ends.

## Troubleshooting

| What you see | What to do |
|---|---|
| `auth_expired` | Your session ended. Run `myschoolapp-mcp-refresh`. |
| `The browser is signed out` | Sign in again in the Chrome window from step 3. |
| `The browser in MSA_BROWSER ... is not running` | Open it again with the command from step 3. |
| `access_denied` | The school doesn't show that page to your account. Signing in again won't help. |
| `Missing subdomain` | The server can't find your `.env`. Check the `MSA_ENV_FILE` path. |
| "Today" is off by a day | Set `MSA_TIMEZONE`. |
| No grades from past years | Schools close old gradebooks. Ask for the report card instead. |
| No official notes | Your school may use a different `category_id` than the default, 22. |
| New tools don't show up after an update | Restart your assistant. |

If something else breaks,
[open an issue](https://github.com/6a6179/myschoolapp-mcp/issues), but take out
your name, ID, grades and cookies first.

## Development

```bash
git clone https://github.com/6a6179/myschoolapp-mcp.git
cd myschoolapp-mcp
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
pytest -q
ruff check src tests scripts
```

The tests use made-up data and never touch your account.

`scripts/probe_api.py` opens a browser and records the requests the site makes
while you click around, which is how to find a new endpoint. It needs
`playwright install chromium`. The recording has your personal data in it, so
it's ignored by Git.

Changes between versions are in [CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE)
