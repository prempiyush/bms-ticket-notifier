# BMS Ticket Notifier

Automatically monitors [BookMyShow](https://in.bookmyshow.com) for ticket availability and sends you an email alert when something changes.

Runs every n minutes via GitHub Actions. (You can set it via cron jobs, tho GH Actions doesn't kick in accurately)

## How It Works

1. Fetches showtimes from the BookMyShow API for a given movie URL
2. Compares results with the previous check (stored in `bms_state.json`)
3. Sends an HTML email via [Resend](https://resend.com) if anything changed (new shows, dates opening, availability updates)

## Setup

### 1. Fork this repository

### 2. Set GitHub Secrets

Go to **Settings → Secrets and variables → Actions** and add:

| Secret | Description |
|--------|-------------|
| `RESEND_API_KEY` | API key from [resend.com](https://resend.com) |
| `RESEND_FROM_EMAIL` | Email address to send notifications (use your own domain email or anything@resend.dev) |
| `RESEND_TO_EMAIL` | Email address to receive notifications |

### 3. Set GitHub Variables

Go to **Settings → Secrets and variables → Actions → Variables** and add:

| Variable | Description | Example |
|----------|-------------|---------|
| `BMS_URL` | BookMyShow ticket page URL: a movie page or a cinema page | `https://in.bookmyshow.com/movies/chennai/.../ET00123456` or `https://in.bookmyshow.com/cinemas/hyderabad/allu-cinemas-kokapet/buytickets/ALUC/20261218` |
| `BMS_DATES` | Dates to monitor, comma-separated. Each entry is `YYYYMMDD` or `nextN` (today + the following N-1 days, IST, e.g. `next7`, `next10`). They can be mixed. Leave empty to auto-detect from URL. | `20260318,20260319` or `next7` |
| `BMS_THEATRE` | Filter by theatre name (substring match, comma-separated) | `PVR,IMAX` |
| `BMS_TIME` | Filter by time period (comma-separated) | `evening,night` |
| `BMS_FORMAT` | Filter by format (case-insensitive substring, comma-separated). Matches the format name (e.g. `DOLBY CINEMA 3D`, `MS INFVSN 2D`) and the screen attribute (e.g. `LASER 4K ATMOS`). | `3D,dolby` |
| `BMS_LANGUAGE` | Filter by language (case-insensitive substring, comma-separated) | `Telugu,English` |
| `BMS_MIN_PRICE` / `BMS_MAX_PRICE` | Only watch seat categories priced within this range (rupees, inclusive, either can be empty). Shows with no category in range are ignored. | `300` / `600` |
| `BMS_MOVIE` | Filter by movie name on cinema pages (case-insensitive substring, comma-separated) | `avengers` |

**Time periods:** `morning` (6–12), `afternoon` (12–16), `evening` (16–19), `night` (19–24)

### 4. Trigger the workflow

Go to **Actions → BMS Ticket Checker** and click **Run workflow**, or wait for it to run automatically every 30 minutes.

## Local Usage

Requires Python 3.14+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --frozen
cp .env.example .env   # then fill in your values
uv run main.py
```

Add `--dry-run` to fetch and diff without sending email or saving state: `uv run main.py --dry-run`.

Settings are read from `.env` if it exists. Variables already exported in your shell take precedence over `.env`.

## Notifications

You'll receive an email when:
- A new showtime is added
- A date opens for booking
- Seat availability changes (e.g. sold out → available)

Emails show a summary of what changed and the current status of all monitored shows, grouped by theatre.
