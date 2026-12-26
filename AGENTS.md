# AGENTS.md

Personal-assistant Telegram bot (aiogram v3, async). Long-polling only; no inbound ports.

## Commands

- `uv sync` — install deps (managed by uv; **requires Python >=3.14**).
- `uv run nano-bot` — run the bot (equivalently `uv run python -m nano_bot`).
- `uvx ruff check .` / `uvx ruff format .` — lint/format. Ruff is the
  formatter/linter but is **not** a project dependency (so `uv run ruff` fails),
  **not** configured in `pyproject.toml` (its default rules apply, and they
  change between releases) and **not** enforced in CI; run it manually before
  committing.

There is **no test suite**. CI (`.github/workflows/ci.yml`) builds the Docker
image on PRs to `main` and imports `nano_bot.app` inside it as a smoke test; it
does not run lint, typecheck, or tests.

Once that build passes on a Dependabot PR, a second job approves and
squash-merges patch and minor updates (Dependabot groups the `uv` ones into one
PR), then dispatches `deploy.yml`. Merges made with `GITHUB_TOKEN` don't
trigger `push`, so that dispatch is the only thing deploying them; keep it.
Approving needs the repo setting "Allow GitHub Actions to create and approve
pull requests". Majors stay manual, and so in practice do GitHub Actions bumps:
actions are pinned to major tags, and `GITHUB_TOKEN` can't merge PRs that edit
workflows anyway.

## Layout

`src/nano_bot/` (package boundary set in `pyproject.toml` hatch wheel config):

- `app.py` — entry point; wires bot, dispatcher, scheduler. Registers Telegram
  slash-command menu in `BOT_COMMANDS` — keep it in sync with `handlers.py`.
  It is registered for the default, all-private-chats and all-group-chats
  scopes, which outrank a language-specific default list such as one set in
  @BotFather.
- `config.py` — frozen `Settings` dataclass + `load_settings()` (.env parser).
- `handlers.py` — aiogram router: `/start`, `/help`, `/weather [city]`,
  `/stock [TICKER ...]`, `/anime [week|season]`, `/douban [movies|books]`,
  `/cashback`, `/flight`, `/tennis`, `/event`.
- `reports.py` — composes the morning broadcast, the cashback report, the
  `/flight` report, the anime lists, the tennis registration messages, the
  `/event` report and the Beyond Wonderland and Coachella alerts from
  services.
- `scheduler.py` — APScheduler cron for the daily broadcast, the quarterly
  cashback heads-up (15th of Mar/Jun/Sep/Dec), Alaska promotion checks
  (every 2 hours, 07:00–21:00; alert state is in memory only), the anime
  season notification (21st of Jan/Apr/Jul/Oct) and tennis registration: a
  heads-up at `NOTIFY_TIME` the day before (which also warns once per center
  when its page can't be read) and an alert at each opening time. Alerts are
  one-off jobs held in memory, so they are scheduled at heads-up time and
  re-planned at 00:05 Pacific and on startup. Beyond Wonderland at The Gorge
  and Coachella passes are checked together every 15 minutes from :01 Pacific
  and on startup, with state in memory only: the first check after startup is
  the baseline, and an unreadable page warns once until it reads again. Beyond
  Wonderland alerts on passes or on-sale times not seen since startup;
  Coachella alerts whenever a festival pass gains a Register, Purchase or Buy
  button it lacked at the previous check, so a sold-out pass that reopens
  alerts again.
- `services/weather.py` (Open-Meteo), `services/stock.py` (yfinance),
  `services/bangumi.py` (Bangumi calendar + seasons, Chinese names; Japanese
  anime only via the `日本` meta tag, which calendar shows need a per-show
  lookup for, cached in memory; lists keep shows scoring 6.5+ with at least
  50 votes; a season is every Japanese TV/web show that started from 3 months
  before it through its end, counting in-season premieres directly and older
  shows only if an episode airs after the season's first two weeks; the
  season list is cached for the day),
  `services/douban.py` (Douban mobile API, list endpoints only since per-film
  lookups are rate-limited per IP after ~20 requests; movies that opened in
  Chinese cinemas in the last 2 months scoring 6.5+, the top 5 upcoming by
  想看, and monthly hot books; re-releases are dropped by the production year
  that starts each card subtitle),
  `services/cashback.py` (Chase Freedom Flex page + Discover calendar JSON;
  both undocumented, parsed best-effort; Chase serves its page per request as
  either the older `.cmp-calendar-wrapper` layout or a redesign marked with
  `data-slot="freedom-flex-calendar-…"` attributes, and both are read),
  `services/alaska.py` (Alaska fare sale + Global Getaways pages, Next.js apps
  read from their `__NEXT_DATA__` JSON as well as the visible HTML, whose
  fallback idle message can show while a promotion is live; parsed
  best-effort, and deal wording it can't parse or an unknown layout raises
  `UnrecognizedPageError` instead of reading as idle),
  `services/tennis.py` (adult tennis registration: Amy Yee Tennis Center's
  dates from the Seattle Parks tennis page, opening at noon Pacific as
  ActiveNet has shown; Tennis Center Sand Point's session table on its Adults
  page, read from the site's WordPress REST API
  (`/wp-json/wp/v2/pages?slug=adults`), `Standard Annual` row and both adult
  columns, dates without a year placed in the year nearest today; Robinswood
  Tennis Center's Adult Tennis sessions from Bellevue's CivicRec catalog, whose
  JSON endpoints need the checkout key embedded in the catalog page under the
  same session cookie, read from each session's resident registration line
  (`Opens on Feb 22 - 12:00 PM`, or the start of a `Dec 7 Noon-…` window) and
  grouped by opening time under their season names; each center supplies an
  async `read` returning `(term, opens_at)` pairs; unknown layouts raise
  `UnrecognizedPageError`),
  `services/wonderland.py` (Beyond Wonderland at The Gorge passes on the Front
  Gate storefront: each listing's name and link plus its on-sale date and time,
  which are Pacific data attributes; the "no items on sale" notice means
  nothing is listed; unknown layouts raise `UnrecognizedPageError`; a pass's
  lowest price is the smallest `data-price`, fees included, on its own page),
  `services/coachella.py` (Coachella's hand-edited passes page, read by
  shape: every button between the `Festival Passes` h2 and the next h2, each
  under the latest h3/h4 pass name, skipping blank and one-letter links;
  Register, Purchase and Buy count as open, and lines with a Pacific time are
  kept as sale notes; a page without the section raises
  `UnrecognizedPageError`),
  `services/_retry.py` (shared sync/async exponential-backoff retry helpers —
  reuse these for new external calls rather than rolling your own).

## Gotchas

- `.env` is gitignored; `.env.example` is tracked. **Never put real values in
  `.env.example`.** Only `BOT_TOKEN` and `CHAT_IDS` are true secrets.
- `load_settings()` raises on missing `BOT_TOKEN`/`CHAT_IDS`; other vars have
  defaults (see `config.py`).
- Deploy is automatic on push to `main` (`.github/workflows/deploy.yml`):
  builds + pushes to GHCR, then SSHes to an Azure VM and restarts the container.
  The job fails, printing the container's last log lines, if it isn't running
  without restarts 20 s later.
  Prod `.env` lives in the `ENV_FILE` GitHub environment secret, not the repo.
- The image installs exactly what `uv.lock` pins, and its `uv sync --locked`
  fails the build (and so CI) if the lock is out of date with
  `pyproject.toml`: run `uv lock` after editing dependencies. Dependabot uses
  the `uv` ecosystem so its PRs update both files.
- The Dockerfile's builder (`ghcr.io/astral-sh/uv:python3.X-bookworm-slim`) and
  runtime (`python:3.X-slim-bookworm`) must use the same Python version: the
  virtualenv is built in one and copied into the other. Dependabot ignores
  Python minor/major bumps for that reason, so upgrade both stages together and
  check every dependency supports the new version.
