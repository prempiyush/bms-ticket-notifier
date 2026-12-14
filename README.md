# BMS Ticket Notifier

Automatically monitors [BookMyShow](https://in.bookmyshow.com) for ticket availability and sends you an email alert when something changes.

Runs on a schedule via cron on your own machine (a GitHub Actions workflow is also included, but its schedule is not reliable).

## How It Works

1. Fetches showtimes from the BookMyShow API for a given movie URL
2. Compares results with the previous check (stored in `bms_state.json`)
3. Sends an HTML email via [Resend](https://resend.com) if anything changed (new shows, dates opening, availability updates)

## Setup (cron)

Requires Python 3.14+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone <this repo> && cd bms-ticket-notifier
uv sync --frozen
cp .env.example .env   # fill in the values below
.venv/bin/python main.py --dry-run   # sanity check: no email, no state saved
```

Then add a cron entry with `crontab -e`. This runs every 15 minutes from 6am to 11:45pm:

```cron
*/15 6-23 * * * cd /path/to/bms-ticket-notifier && .venv/bin/python main.py >> run.log 2>&1
```

Use the full path to the venv Python (cron has no shell aliases such as `uv`). The first run after any config change only records a baseline and sends no email. Check `run.log` if alerts don't arrive.

### Configuration (`.env`)

| Variable | Description | Example |
|----------|-------------|---------|
| `RESEND_API_KEY` | API key from [resend.com](https://resend.com) | |
| `RESEND_FROM_EMAIL` | Sender address (your own domain, or anything@resend.dev) | |
| `RESEND_TO_EMAIL` | Address that receives notifications | |
| `BMS_URL` | BookMyShow ticket page URL: a movie page or a cinema page | `https://in.bookmyshow.com/movies/chennai/.../ET00123456` or `https://in.bookmyshow.com/cinemas/hyderabad/allu-cinemas-kokapet/buytickets/ALUC/20261218` |
| `BMS_DATES` | Dates to monitor, comma-separated. Each entry is `YYYYMMDD` or `nextN` (today + the following N-1 days, IST, e.g. `next7`, `next10`). They can be mixed. Leave empty to auto-detect from URL. | `20260318,20260319` or `next7` |
| `BMS_THEATRE` | Filter by theatre name (substring match, comma-separated) | `PVR,IMAX` |
| `BMS_TIME` | Filter by time period (comma-separated) | `evening,night` |
| `BMS_FORMAT` | Filter by format (case-insensitive substring, comma-separated). Matches the format name (e.g. `DOLBY CINEMA 3D`, `MS INFVSN 2D`) and the screen attribute (e.g. `LASER 4K ATMOS`). | `3D,dolby` |
| `BMS_LANGUAGE` | Filter by language (case-insensitive substring, comma-separated) | `Telugu,English` |
| `BMS_MIN_PRICE` / `BMS_MAX_PRICE` | Only watch seat categories priced within this range (rupees, inclusive, either can be empty). Shows with no category in range are ignored. | `300` / `600` |
| `BMS_MOVIE` | Filter by movie name on cinema pages (case-insensitive substring, comma-separated) | `avengers` |

**Time periods:** `morning` (6–12), `afternoon` (12–16), `evening` (16–19), `night` (19–24)

## Manual runs

```bash
uv run main.py             # same as cron
uv run main.py --dry-run   # fetch and diff without sending email or saving state
```

Settings are read from `.env`. Variables already exported in your shell take precedence over `.env`.

### GitHub Actions (optional)

The workflow in `.github/workflows/bms-checker.yml` runs the same script every 30 minutes. Put the variables above under **Settings → Secrets and variables → Actions** (the three `RESEND_*` as secrets, the `BMS_*` as variables). Disable it in the Actions tab if you use cron, so you don't get duplicate alerts.

## Notifications

You'll receive an email when:
- A new showtime is added (new categories that are already sold out are not announced, but alert as BACK if they reopen)
- A date opens for booking
- Seat availability changes (e.g. sold out → available)

Emails show a summary of what changed and the current status of all monitored shows, grouped by theatre.

Each showtime in the email links to its BookMyShow seat layout.
