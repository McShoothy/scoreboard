# RobotUprising Tournament Scoreboard

A real-time tournament management system for competitive events. Supports multiple tournament formats, live TV displays, iPad score input, and team registration.

![Live TV scoreboard](docs/images/tv-scoreboard.png)

## Screenshots

| | |
|---|---|
| ![iPad controller](docs/images/ipad-controller.png) **iPad controller**: scores, 3-2-1 start, winner, TV control | ![Match winner on TV](docs/images/tv-match-winner.png) **Match winner** with the next match |
| ![Bracket on TV](docs/images/tv-bracket.png) **Bracket display**, updates live | ![Admin tournament view](docs/images/admin-tournament.png) **Admin**: bracket with per-match editing |
| ![Registration management](docs/images/admin-registrations.png) **Registration management** | ![Public registration](docs/images/registration.png) **Public team registration** by code / QR |

| ![Event health](docs/images/admin-health.png) **Event health**: TVs, controllers, clock and warnings per tournament, live | ![Audit log](docs/images/admin-audit.png) **Audit log**: who changed what, from where |

![Undo last result on the iPad](docs/images/ipad-undo.png)

![Landing page](docs/images/landing.png)

## Features

### Tournament Formats
- Single Elimination (byes go to the top seeds and are resolved automatically)
- Double Elimination (full losers bracket, grand final and bracket reset)
- Round Robin
- Round Robin with Playoffs (top 4 into semifinals; needs at least 4 teams)
- Swiss System (rounds are paired by record, avoiding rematches: **Next Swiss Round** in the admin view;
  Swiss has no fixed number of rounds, so end it with **Finish tournament** after the last one)

### Real-Time Display
- TV-optimized display modes (scoreboard, bracket, countdown)
- WebSocket-powered live updates: a score tap reaches the TVs in a few milliseconds
- Several tournaments can run side by side; each has its own display state, theme and TVs
- A TV that reloads (or a new TV) picks up the current match, score, mode and running clock
- Multiple theme options (dark, hacker, neon, princess)
- QR code pairing for controllers
- Spectators watch from **Display** (`/display/watch`); those pages are not counted as event TVs

### Score Input
- iPad-optimized touch interface
- One iPad drives every TV of its tournament (no TV needs to be paired for that)
- Each tap is sent as +1 / −1 and confirmed by the server: taps from two iPads add up, and a
  tap that was not saved (offline, logged out, match already finished) is shown as such
- Timer countdown with customizable duration, overtime (next point wins) when level at time-up
- **Undo last result**, team **Withdraw** (remaining matches forfeited) and team **Edit**
  (rename; TVs and iPads update) during the event

### Team Registration
- Public registration with tournament codes
- QR code scanning support
- Admin confirmation workflow
- Check-in tracking

---

## Quick Start

### Prerequisites
- Python 3.11 or newer (Heroku uses 3.11, see `.python-version`)
- pip

### Installation

```bash
# Clone repository
git clone https://github.com/McShoothy/scoreboard.git
cd scoreboard

# Create virtual environment
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt

# Choose the admin password, then run the development server
# (or put ADMIN_PASSWORD=... in a .env file, see .env.example)
ADMIN_PASSWORD='choose-a-password' flask --app run run --port 5001
```

Open `http://localhost:5001` and log in as `admin` with the password you chose.
(Port 5001 because macOS often uses 5000 for AirPlay Receiver.)

This is the development server, which only this computer can reach. It is fine for trying
things out. **Admin → Health** says "Running on the Flask development server". For the
event, use the commands below.

### Running from a laptop at the venue

TVs, iPads and the teams' phones have to reach the laptop over the network:

```bash
# Listen on every network interface (not only 127.0.0.1), with the event server
ADMIN_PASSWORD='choose-a-password' SECRET_KEY='a-long-random-string' \
  gunicorn -k geventwebsocket.gunicorn.workers.GeventWebSocketWorker -w 1 -b 0.0.0.0:5001 run:app

# The laptop's address on the Wi-Fi (macOS; on Linux: hostname -I)
ipconfig getifaddr en0          # e.g. 192.168.1.20
```

- Open the admin pages at `http://<that address>:5001` (e.g. `http://192.168.1.20:5001`),
  **not** `localhost`, nor the `http://0.0.0.0:5001` that gunicorn prints. The registration
  link, its QR code and the TV addresses the app shows are built from the address in your
  browser, so links made from `localhost` / `127.0.0.1` / `0.0.0.0` only work on the laptop
  itself. **Admin → Health** shows a blue note when you used one.
- Every TV, iPad and phone must be on the same Wi-Fi as the laptop. Venue or guest Wi-Fi
  often blocks devices from reaching each other ("client isolation"). Test with a phone
  before the event, or bring your own router.
- No internet connection is needed: every page loads its scripts, styles and icons from
  the laptop (`app/static/vendor/`), so a router with no internet works.
- macOS asks once whether Python may accept incoming connections: allow it (or check
  System Settings → Network → Firewall).
- Set a fixed `SECRET_KEY`, or keep the `.secret_key` file next to `config.py`. Otherwise
  every restart logs out all admins and iPads.
- Quick test without gunicorn: `flask --app run run --host 0.0.0.0 --port 5001`.

### First login
- On the first start, if there is no admin yet, the user `admin` is created with the
  password from `ADMIN_PASSWORD`.
- Started without `ADMIN_PASSWORD` (or with one shorter than 8 characters, which is
  ignored)? Then `admin` gets a **random password**, printed **once** in the server log
  inside a WARNING box. Copy it from there.
- An older install whose `admin` still has the old built-in default password: set
  `ADMIN_PASSWORD` and restart; `admin` then gets that password (logged at startup).
- Locked out (password lost)? Set a new one from the command line. It works while the
  event server is stopped, and creates the user if it does not exist:

  ```bash
  flask --app run set-admin-password admin                  # asks for the password
  heroku run "flask --app run set-admin-password admin"     # the same on Heroku
  ```

  On Heroku, keep the quotes. Without them the Heroku CLI reads `--app run` as its own
  option ("the Heroku app named run") and the command fails. To name your Heroku app, put
  `-a your-app-name` before the quotes.
- `ADMIN_PASSWORD` never changes a password someone already chose. To change one, use
  your user menu (top right) → **Manage Users**, or `set-admin-password`.
  Restarting with the same `ADMIN_PASSWORD` as before is fine (no warning).
- `set-admin-password` prints which database it changed. Run on the laptop without
  `heroku run`, it changes the laptop's own database, not the one on Heroku.

Change passwords later in your user menu (top right) → **Manage Users**.

---

## Project Structure

```
scoreboard/
├── app/
│   ├── blueprints/       # Flask blueprints (modular routes)
│   │   ├── admin.py      # Admin panel routes
│   │   ├── api.py        # Internal REST API
│   │   ├── auth.py       # Authentication
│   │   ├── display.py    # TV display routes
│   │   ├── external_api.py  # External API (token auth)
│   │   ├── input.py      # iPad score input
│   │   └── register.py   # Public registration
│   ├── templates/        # Jinja2 templates
│   ├── static/           # CSS, JS, images
│   ├── brackets.py       # Bracket generation and progression (all formats)
│   ├── realtime.py       # Socket.IO broadcasts to displays and controllers
│   ├── health.py         # Admin → Health: what is connected, warnings
│   ├── presence.py       # Live socket connections (TVs, iPads, viewers)
│   ├── audit.py          # Admin → Audit log: who changed what
│   ├── registration.py   # Team validation and registration rules
│   ├── db_upgrade.py     # Runs the database migrations at startup
│   ├── models.py         # Database models
│   └── utils.py          # Helper functions
├── docs/
│   ├── API.md            # External API documentation
│   └── images/           # README screenshots
├── migrations/           # Alembic database migrations (Flask-Migrate)
├── tests/                # pytest test suite
├── config.py             # Configuration
├── requirements.txt      # Python dependencies
├── Procfile              # Heroku deployment (release phase upgrades the database)
└── run.py                # Application entry point
```

---

## Admin Panel

Access at `/admin` after logging in.

### Tournament Management
- Create tournaments with different formats
- Configure registration settings (codes, team limits)
- Start tournaments and generate brackets
- View live standings and match progress

### Team Management
- Confirm or reject registrations
- Check-in teams on event day
- Add teams manually

### User Management
- Create admin accounts
- Change passwords
- Manage API tokens

### Match Control
- Edit match scores and teams, complete a match with a chosen winner, make a match the live one
- Reset a match to 0–0 (a finished one is pulled back out of the bracket)
- Swap teams (iPad **Switch sides**)
- Withdraw a team (Registrations / **Teams & check-in** page): its remaining matches are
  forfeited to the opponent
- Delete a tournament: a running one asks you to type its name; its open TVs show "This
  tournament was deleted" and go back to the pairing screen, its iPads say so too

---

## for admins:

### Team Registration Workflow

1. **Create Tournament**
   - Go to **Admin → Tournaments**
   - Enter a name, select the format (e.g. Single Elimination, Round Robin) and the match time
   - Set limits: Max Teams, Min Teams
   - (Optional) Require admin confirmation for each team, or an email address
   - Every new tournament starts with registration open: teams sign up themselves with
     its code, and you can add teams by hand too

2. **Registrations page**
   - After creating, you land on the tournament's Registrations page (later: the
     **Registrations** button in the tournament list)
   - It shows "Registration Open"; **Close Registration** / **Open Registration** toggles it

3. **Share Registration Info**
   - **QR Code**: Click the QR icon to show a large code on screen for teams to scan
   - **Code**: Share the 6-character code (e.g., `ABC123`) for teams to enter manually
   - **URL**: Copy the direct link for sharing via chat/email

4. **Manage Incoming Teams**
   - As teams register, they appear in the list
   - **Confirm**: If confirmation is required, click the checkmark ✅ to approve
   - **Check-in**: On event day, toggle the person icon 👤 to mark teams as physically present
   - **Manual Add**: Use the form on the left to add teams who cannot self-register

5. **Start Tournament**
   - When ready (and min teams reached), click "Start Tournament"
   - This will lock registrations and generate the bracket automatically

---

## Display Modes

TVs show a tournament's live page, `/display/live/<tournament id>` (see
[Running the event](#running-the-event)). What all of its TVs show is chosen on the iPad:

| Mode | How it appears |
|------|----------------|
| Scoreboard | **Scoreboard** button on the iPad: live match score, team names and clock |
| Waiting | **Waiting** button: the next match, between matches |
| Bracket | **Bracket** button: the tournament bracket, updates live |
| Message | **Message** button: your text (or a quick message such as "Break") |
| Countdown | **Start Match (3-2-1)**: the 3-2-1, then the scoreboard with the clock running |
| Match winner | Shown automatically when a match is decided, then the next match |
| Champion | Shown automatically when the tournament is decided (the final, the last round-robin match, or **Finish tournament** for Swiss), with the final standings for group formats. When the tournament is complete the iPad shows "Tournament complete – Champion: …" and a **Champion** button to show it again |

Spectators: send them to **Display** in the menu (`/display/watch`): it lists the tournaments
and opens their live page in watch-only mode (`/display/live/<id>?view=1`). The read-only
bracket page `/display/bracket/<tournament id>` works too. Neither counts as a TV on the
Health page or shows up in the iPad's TV list.

Every TV following a tournament shows that tournament's display state (mode, message,
winner, theme, match clock). There is no per-TV display state: changing the mode from the
iPad, the remote page or the external API (`/ext/v1/display/mode`) changes all of that
tournament's TVs at once. The internal display endpoints (`/api/display/mode`,
`/api/display/state`, `/api/display/theme`) always need a `tournament_id`.

A TV is just a device with a 6-character code. Pairing (entering the code on the iPad, the
QR code, or **Discover**) only assigns the TV to a tournament and sends it to
`/display/live/<tournament id>`; `POST /api/tv/<code>/control` accepts
`{"tournament_id": N, "redirect_to_live": true}` and nothing else. A TV that already shows
another tournament is only moved after you confirm it. Scanning a TV's QR code with a
logged-in phone or iPad opens **Input** with that TV at the top: pick the tournament it should
show (or keep its tournament and open its iPad controls).

TV screens don't need to log in. They can only report that their 3-2-1 countdown finished
and that the match clock ran out (which asks the iPad to confirm the winner); every other
display change needs an admin login or an API token.

### Running the event

Open the tournament in **Admin → Tournaments**. Its page has the two buttons you need
(the tournament id is the number at the end of that page's address, `/admin/tournaments/<id>`):

1. **TV Display** opens the TV page, `/display/live/<tournament id>`. Open that address on
   each TV and make it full screen (F11). Or open `/display` on the TV: it shows a
   6-character code; type it on the iPad (**Add**) and the TV switches to this tournament.
2. **iPad Input** opens the iPad controller, `/input/tournament/<tournament id>/ipad`.
   Log in on the iPad first. (Also reachable from **Input → iPad Control**.)
3. **Start Match (3-2-1)** starts the countdown and clock on every TV for that tournament.
   If the server refuses (no match selected, logged out) the iPad says why and the TVs
   are not changed.
4. Tap **+ / −** for points; the TVs update instantly. A dimmed ("sending…") score is
   still being saved. If the Wi-Fi drops, the iPad sends those taps again once it
   reconnects, and the server never counts the same tap twice, so don't tap again. A red
   message means the tap was NOT saved. A point always goes to the team you tapped, even
   if another iPad pressed **Switch sides** at the same moment.
5. When the clock runs out the iPad asks you to confirm the winner. With level scores the
   TVs show OVERTIME and the iPad says "Scores are level – overtime: next point wins, or
   pick the winner"; after the golden point it asks you to confirm that team. An iPad
   that was reloaded while asking gets the question again.
   **Team X Wins** ends the match at any time. The bracket advances and the TVs show
   the winner, then the next match; after the last match, the champion.
6. A wrong result: press **Undo last result** on the iPad. The match reopens with its
   scores so you can pick the right winner, and the iPad confirms which match is live
   again. If the next match is already being played (clock running or points scored), the
   iPad asks first: confirming sends that match back to waiting. Undo is refused, with
   the reason, once the next Swiss round or the playoffs were built. It does not take
   back a withdrawal's forfeits (see step 9). Admins can also correct or reset any match
   from the admin view. A correction updates the bracket and standings on the TVs
   without a new winner announcement.
7. Swiss: when every match of a round is done, press **Next Swiss Round** on the
   tournament page, or **Finish tournament** after the last round (Swiss never ends by
   itself): the TVs then show the champion and the final standings, the iPads say the
   tournament is complete. (**Next Swiss Round** afterwards reopens it.) Round Robin +
   Playoffs: when the group stage is done, press **Advance Top 4 to Playoffs**. Health
   shows these breaks as "Next round?" and "Seed playoffs". Round robin and the
   elimination formats finish by themselves with their last match.
   A tie for first in round robin or Swiss: the TVs show "Tied for 1st" with every tied
   team, and **Finish tournament** says so. Either finish with a shared title, or cancel
   and play a decider. The confirm tells you how if the format has no place for one.
8. Keep **Admin → Health** open on a laptop: it shows per tournament which TVs and
   iPads are connected, the current match, what the screens show (e.g. "Champion" when
   it is over), the clock and warnings (e.g. a running tournament with no TV). An iPad
   whose login ended (logged out, password changed, user deleted) no longer counts as
   connected. A finished tournament stays listed there (grey) for 12 hours after its
   last result. **Admin → Audit log** shows every change and who made it
   (score taps are hidden there unless you tick "Show score taps").
9. A team name is wrong: **Edit** on the tournament's Registrations / Teams & check-in page
   (also after the start); TVs and iPads show the new name at once. A team must leave:
   **Withdraw** on the same page. Withdrawn by mistake: **Reinstate** on the same page.
   Matches already forfeited stay decided; reset them in the match editor if they should
   still be played.

### If something goes wrong

| Problem | What to do |
|---------|------------|
| A TV is stuck on "3 / Get Ready" or shows the wrong screen | Press **Scoreboard** (or the mode you want) on the iPad. Every TV of the tournament follows. **Refresh TV** only reloads the TV page; it does not change what the TVs show. Health warns "TVs are stuck on the 3-2-1 countdown" when this happens (e.g. no TV was on to finish the 3-2-1). |
| A TV says "This tournament was deleted" | It goes back to its pairing code by itself; type that code on the right tournament's iPad page (**Add**). |
| A TV is blank, frozen or shows "Waiting for controller" (for example after a deploy) | Press **Refresh TV** on the iPad, or reload the TV's browser. It keeps its code. If it shows the pairing code again, type that code on the iPad and press **Add**. |
| Phones, iPads or TVs can't open the app, or the registration QR code / TV address shows `localhost` or `127.0.0.1` | The server must listen on the network, and you must use the laptop's network address: see [Running from a laptop at the venue](#running-from-a-laptop-at-the-venue). |
| Health says "Running on the Flask development server" or "Real-time is running in fallback (threading) mode" | Restart the server with the gunicorn command from [Running from a laptop at the venue](#running-from-a-laptop-at-the-venue) (on Heroku the `Procfile` already does this). |
| A TV shows another tournament | On the right tournament's iPad page type the TV's code, press **Add** and confirm the move. |
| The server restarted, or the Wi-Fi dropped | TVs and the iPad reconnect by themselves within a few seconds. Then check the score and clock on **Admin → Health**; fix a score with **+ / −**. |
| The iPad says it is logged out | Log in again, then check the score: taps made while logged out were **not** saved. This also happens when its user was logged out in another tab, its password was changed or the user was deleted. |
| A wrong result was entered | **Undo last result** on the iPad (see step 6). |
| Health lists a TV "(phone, not a TV?)" | Someone opened the TV page on a phone. It does not count as a TV; ignore it. Send spectators to **Display** (watch-only pages) instead of the TV address. |
| A Swiss tournament stays amber on Health after its last round | Press **Finish tournament** on its admin page. |
| Health shows the database as TEMPORARY | The app runs on SQLite on the Heroku dyno and loses everything at the next restart. Add Heroku Postgres right away (see [Deployment](#deployment)). |
| Health shows Database **FAILED**, or TVs and iPads say "The server can't reach its database" | Wait: the iPads keep their taps and send them again, and TVs and iPads come back by themselves. Check `heroku pg:info` and [status.heroku.com](https://status.heroku.com) (on a laptop: is the database running?). Do **not** restore a backup. When it is back, check the scores on **Admin → Health**. While the server waits for the database every screen pauses with it, but only briefly: a slow query is cancelled after 10 seconds, a wait for a lock after 3. |
| Nobody can log in | `flask --app run set-admin-password admin` (on Heroku, with the quotes: `heroku run "flask --app run set-admin-password admin"`), see [First login](#first-login). |
| "Too many failed logins. Wait …" | Logins are locked for a minute (longer if it goes on) after 5 wrong passwords from one network address. At the venue every device usually shares one address, so wait, then type the password carefully. Devices already logged in keep working. |

What the Health colours mean: **red** means something is broken for the audience (a
running tournament with no TV connected, the database is failing or temporary, real-time
in fallback mode); **amber** means check it (no iPad connected, no current match, a TV
dropped off, a Swiss round or group stage waiting for the next step, the development
server); **green** is fine; **grey** is finished or not started yet. A **blue** note
(e.g. the page was opened at `localhost`) does not change the status.

---

## External API

Full documentation: [docs/API.md](docs/API.md)

### Authentication
Generate tokens in Admin Panel under API Tokens.

```bash
curl -X GET http://localhost:5001/ext/v1/tournament/1/current \
  -H "Authorization: Bearer YOUR_TOKEN"
```

### Key Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/ext/v1/tournament/{id}` | GET | Tournament details |
| `/ext/v1/tournament/{id}/current` | GET | Current match |
| `/ext/v1/match/{id}/add-point` | POST | Increment score |
| `/ext/v1/match/{id}/set-winner` | POST | Complete match |
| `/ext/v1/display/mode` | POST | Change TV display |
| `/ext/v1/countdown/start` | POST | Start timer |

Scores (`add-point`, `score`) are only accepted for the tournament's current, unfinished
match, and `add-point` is atomic (points from the robot and an iPad at the same moment all count).

Responses worth handling:
- `403`: the token lacks the permission, or is scoped to a different tournament.
- `409`: the match was already completed (e.g. two devices pressed "winner" at once), or a
  score was sent for a match that is not the current one (`"code": "not_current"`).
- `400`: invalid input, e.g. a score that isn't a whole number from 0 to 9999, or a score
  for a finished match.

### Permission Scopes
- `tournament:read` - Read tournament info
- `match:read` / `match:write` - Match operations
- `score:read` / `score:write` - Score operations
- `display:write` - Control displays
- `timer:write` - Timer control

---

## Deployment

### Heroku

Without Heroku Postgres the app would keep its data in a SQLite file on the dyno's disk,
which Heroku wipes at every restart (at least daily) and every deploy. So on Heroku the
release step and the web process **refuse to start** when `DATABASE_URL` is missing or
SQLite ("No DATABASE_URL: on Heroku the app would use SQLite on the dyno disk and lose all
data at every restart..."). `ALLOW_EPHEMERAL_SQLITE=1` overrides that, for a throwaway demo
only; Admin → Health then shows the database in red as TEMPORARY.

**Deploy checklist** (an existing app; run the steps in this order, outside live play):

```bash
heroku login

# 1. A real database. DATABASE_URL must print a postgres:// URL.
heroku pg:info
heroku config:get DATABASE_URL
#    No database yet? Add one (this sets DATABASE_URL). If the old version was
#    running on SQLite, write down or export anything you need first: the new
#    database starts empty. Adding it also restarts the OLD version, which can't
#    use Postgres: the site is DOWN from here until step 4 is live. So do steps
#    1 to 5 in one go, outside live play.
heroku addons:create heroku-postgresql:essential-0

# 2. Secrets, before the new version first starts
heroku config:set SECRET_KEY=$(openssl rand -hex 32) \
                  ADMIN_PASSWORD='choose-a-strong-password'
heroku config:get SECRET_KEY               # must print 64 characters, never an empty line
#    ADMIN_PASSWORD is only used for a new database (it creates "admin") or for an
#    admin still on the old built-in default password. An admin who already has a
#    password keeps it, and the old password still works. To change it, use
#    your user menu (top right) -> Manage Users, or:
#    heroku run "flask --app run set-admin-password admin"

# 3. Back up the database (only possible once step 1 has a database)
heroku pg:backups:capture

# 4. Deploy the code you tested. Heroku runs whatever ends up on its "main":
git push heroku main                       # if the release is merged into main
git push heroku my-release-branch:main     # or push a branch directly

# 5. Check the release
heroku releases:output                     # the release step ran "db upgrade"
heroku run "flask --app run db current"    # shows the latest revision with "(head)"
heroku logs --tail                         # no errors; the admin password note, if any
```

Keep the quotes in `heroku run "..."`. Without them the Heroku CLI takes `--app run` as its
own option (a Heroku app named "run") and the command fails. To name your app, add
`-a your-app-name` before the quotes.

6. Log in and open **Admin → Health**: "Database" must read `OK (postgresql, ...)`, with no
   red warning about the database or `SECRET_KEY`.
7. Reload every TV, iPad and admin page that was open before the deploy, or open them
   only after it. Pages left open still run the old code: a TV can go blank, or keep an
   old score under LIVE. From this release on, TVs and iPads reload by themselves when
   they reconnect to a newer version. An iPad that is in the middle of something asks
   you to reload instead.
8. Before the event: `heroku ps:restart`, then check your tournaments and teams are still
   there. This proves the data is not on the dyno's disk.

If step 4 is rejected as "non-fast-forward": the Heroku app was deployed from a different
git history than this repository's `main` (the first deploy was made from a separate
initial commit). Check that `git log heroku/main` is the old version you expect, then push
once with `git push --force heroku main` (or `my-release-branch:main`). Never force-push
code you haven't merged and tested: it replaces what is running.

A brand-new app: `heroku create your-app-name`, then steps 1 to 8 (step 1 adds the
database; step 3 can be skipped as there is nothing to back up yet).

The `release:` line in the `Procfile` runs `flask --app run db upgrade` before the new
version starts; if it fails, Heroku keeps the old version running and the database is
unchanged (the whole upgrade is one transaction), so a failed release can simply be
retried (`heroku releases:retry`). The app also upgrades the database at startup (a no-op
once the release phase has run), and refuses to start if the upgrade fails. **The first
deploy with migrations upgrades the existing production database automatically** - no
manual step: older databases have no migration history, so they all go through
`0001_baseline`, which checks the live schema and only adds what is missing (it never drops
data; it also turns text that old versions stored HTML-escaped, like `R&amp;D`, back into
`R&D`).

Before that first deploy:

- Check where the real data is (checklist step 1). The old version had no PostgreSQL
  driver, so if it was really running on a SQLite file on the dyno (wiped on every
  restart), export that data first: the new version won't see it.
- Take the backup (`heroku pg:backups:capture`), and deploy outside live play. If an
  upgrade step has to wait more than 15 seconds for a table lock (a long query, an open
  `heroku pg:psql` transaction), it gives up and the release fails; retry when it's quiet.
- Downgrades are not supported. The upgrade removes the old per-TV display columns, so the
  previous version's TV pages no longer work against the upgraded database: rolling the
  code back (`heroku releases:rollback`) also needs the database restored first
  (`heroku pg:backups:restore`), which loses everything entered since the backup.
- Very old databases (from before admin passwords were hashed) have an admin row without a
  password: set `ADMIN_PASSWORD`, and that admin gets it at startup.

### Environment Variables

| Variable | Description | Required |
|----------|-------------|----------|
| `SECRET_KEY` | Flask secret key. Without it, a key file on disk is used, which Heroku wipes on restart (everyone is logged out); a warning is logged, and on Heroku Health shows it | Yes |
| `DATABASE_URL` | Database connection string (`postgres://` is accepted). Defaults to SQLite locally; on Heroku the app refuses to start without it | Yes on Heroku |
| `ADMIN_PASSWORD` | Password for the `admin` account created on first start (without it a random password is printed once in the log), and for an `admin` still on the old built-in default password. At least 8 characters (a shorter one is ignored). It never changes a password someone chose: use your user menu (top right) → Manage Users, or `set-admin-password`, for that | Yes (first start) |
| `ALLOW_EPHEMERAL_SQLITE` | `1` lets the app start on Heroku without Postgres. All data is lost at every restart: demos only | No |
| `SOCKETIO_ASYNC_MODE` | Force `gevent` / `eventlet` / `threading`; detected automatically | No |
| `FLASK_DEBUG` | Enable debug mode | No |

Run with one gunicorn worker (as in the `Procfile`): live updates are broadcast from memory.
The `Procfile`'s `--graceful-timeout 5` makes a restart or deploy close the old process's
connections within 5 seconds, so every TV and iPad reconnects to the new one at once.
On PostgreSQL the app limits every database wait (connect 5 s, query 10 s, lock wait 3 s;
see `config.py`): with one worker every screen waits while a query waits, so without
these limits one stuck query would freeze them all until gunicorn restarts the worker.
On your own machine use the same command, see
[Running from a laptop at the venue](#running-from-a-laptop-at-the-venue).

### Database Schema Changes (migrations)

The schema is managed by Alembic through Flask-Migrate (`migrations/`). To change it:

```bash
# 1. bring your database up to date, edit app/models.py, generate a migration
flask --app run db upgrade
flask --app run db migrate -m "add team.country"
# 2. review migrations/versions/<new file>: autogenerate misses renames and
#    data changes, and on SQLite it uses batch mode (copy table, swap)
# 3. try it on a copy of a real database
DATABASE_URL=sqlite:////tmp/copy.db flask --app run db upgrade
# 4. commit the migration with the model change
```

`flask db ...` commands skip the app's own startup work (upgrade, default admin), so they
work even while the models are ahead of the database. Constraint names differ between
databases (PostgreSQL generates names like `team_name_key`; SQLite's are unnamed or set by
batch mode), so write any step that drops or changes a constraint by hand, looking the
name up with the inspector, like `0002_tv_session_device.py` does.

Deploying runs the upgrade (release phase, and again at startup) in one transaction, under a
PostgreSQL advisory lock so concurrent starts can't run it twice. `flask --app run db current`
shows the database's revision. Downgrades are not supported: restore a backup instead.

---

## Development

### Running Tests

```bash
# Activate virtual environment
source .venv/bin/activate

# Run all tests
pytest

# Run with coverage
pytest --cov=app
```

The suite plays every format to completion for 2–33 teams, checks the real-time events,
permissions, input limits and concurrent completion, and syntax-checks the JavaScript on
every page (that one needs Node.js and is skipped without it).

Tests build their databases with `create_all()` for speed (`AUTO_MIGRATE = False`);
`tests/test_migrations.py` runs the real migrations on a fresh database and on legacy
databases from every older schema (`tests/fixtures/legacy_*.sql`), on SQLite and, with a
PostgreSQL server, on PostgreSQL too:

```bash
docker run -d --rm --name sb-pg -e POSTGRES_PASSWORD=pw -p 55432:5432 postgres:16
TEST_POSTGRES_URL=postgresql://postgres:pw@localhost:55432/postgres pytest tests/test_migrations.py
docker stop sb-pg
```

### Code Structure

The application uses Flask Blueprints for modularity:

- **auth** - Login, logout, decorators
- **admin** - Tournament and user management
- **api** - Internal API for frontend
- **external_api** - Token-authenticated external API
- **display** - TV display rendering
- **input** - iPad score input
- **register** - Public team registration

---

## Security

- Password hashing with scrypt
- CSRF protection on all forms
- Session-based authentication for admin (`SameSite=Lax`, `HttpOnly` cookies)
- Token-based authentication for API; tokens can be limited to one tournament
- User text is stored as typed and escaped on output

---

## License

MIT License. See [LICENSE](LICENSE) for details.
