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
- Swiss System (rounds are paired by record, avoiding rematches: **Next Swiss Round** in the admin view)

### Real-Time Display
- TV-optimized display modes (scoreboard, bracket, countdown)
- WebSocket-powered live updates: a score tap reaches the TVs in a few milliseconds
- Several tournaments can run side by side; each has its own display state, theme and TVs
- A TV that reloads (or a new TV) picks up the current match, score, mode and running clock
- Multiple theme options (dark, hacker, neon, princess)
- QR code pairing for controllers

### Score Input
- iPad-optimized touch interface
- One iPad drives every TV of its tournament (no TV needs to be paired for that)
- Timer countdown with customizable duration

### Team Registration
- Public registration with tournament codes
- QR code scanning support
- Admin confirmation workflow
- Check-in tracking

---

## Quick Start

### Prerequisites
- Python 3.10+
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

# Run development server
flask run
```

Open `http://localhost:5000` in your browser.

### Default Login
On first start, if no admin exists, an `admin` user is created.
Set `ADMIN_PASSWORD` (environment or `.env`) **before the first start** to choose its password;
otherwise a built-in default is used and a warning is logged. Change it right away under Admin → Users.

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
│   ├── registration.py   # Team validation and registration rules
│   ├── schema.py         # Adds new columns to existing databases on startup
│   ├── models.py         # Database models
│   └── utils.py          # Helper functions
├── docs/
│   ├── API.md            # External API documentation
│   └── images/           # README screenshots
├── tests/                # pytest test suite
├── config.py             # Configuration
├── requirements.txt      # Python dependencies
├── Procfile              # Heroku deployment
└── run.py                # Application entry point
```

---

## Admin Panel

Access at `/admin` after logging in.

### Tournament Management
- Create tournaments with different formats
- Configure registration settings (codes, deadlines, team limits)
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
- Edit match scores
- Force complete matches
- Reset match state
- Swap teams

---

## for admins:

### Team Registration Workflow

1. **Create Tournament**
   - Go to `Manage Tournaments`
   - Select format (e.g., Single Elimination, Round Robin)
   - Enable `Open Registration` mode (default)
   - Set limits: Max Teams, Min Teams
   - (Optional) Require admin confirmation for new teams

2. **Open Registration**
   - Once created, click the green `Registrations` button
   - Ensure the status shows "Registration Open"
   - If not, click "Open Registration"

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

Access at `/display` on TV screens.

| Mode | Description |
|------|-------------|
| Scoreboard | Live match scores with team names |
| Bracket | Tournament bracket visualization |
| Countdown | Match timer with visual countdown |
| Waiting | Idle screen between matches |
| Winner | Match winner announcement |

Every TV following a tournament shows that tournament's display state (mode, message,
winner, theme, match clock). There is no per-TV display state: changing the mode from the
iPad, the remote page or the external API (`/ext/v1/display/mode`) changes all of that
tournament's TVs at once. The internal display endpoints (`/api/display/mode`,
`/api/display/state`, `/api/display/theme`) always need a `tournament_id`.

A TV is just a device with a 6-character code. Pairing (entering the code on the iPad, the
QR code, or **Discover**) only assigns the TV to a tournament and sends it to
`/display/live/<tournament id>`; `POST /api/tv/<code>/control` accepts
`{"tournament_id": N, "redirect_to_live": true}` and nothing else.

TV screens don't need to log in. They can only report that their 3-2-1 countdown finished
and that the match clock ran out (which asks the iPad to confirm the winner); every other
display change needs an admin login or an API token.

### Running the event

1. Open `/display/live/<tournament id>` on each TV (full screen).
2. Open `/input/tournament/<tournament id>/ipad` on the iPad (logged in).
3. **Start Match (3-2-1)** starts the countdown and clock on every TV for that tournament.
4. Tap **+ / −** for points; the TVs update instantly.
5. When the clock runs out the iPad asks you to confirm the winner (tied: overtime).
   **Team X Wins** ends the match at any time. The bracket advances and the TVs show
   the winner, then the next match.
6. A wrong result: press **Undo last result** on the iPad. The match reopens with its
   scores so you can pick the right winner. It's refused, with the reason, once the
   bracket has moved on (the next match started, the next Swiss round or the playoffs
   were already built). Admins can also reset any match from the admin view.
7. Keep **Admin → Health** open on a laptop: it shows per tournament which TVs and
   iPads are connected, the current match, the clock and warnings (e.g. a running
   tournament with no TV). **Admin → Audit log** shows every change and who made it.

---

## External API

Full documentation: [docs/API.md](docs/API.md)

### Authentication
Generate tokens in Admin Panel under API Tokens.

```bash
curl -X GET http://localhost:5000/ext/v1/tournament/1/current \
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

Responses worth handling:
- `403`: the token lacks the permission, or is scoped to a different tournament.
- `409`: the match was already completed (e.g. two devices pressed "winner" at once).
- `400`: invalid input, e.g. a score that isn't a whole number from 0 to 9999.

### Permission Scopes
- `tournament:read` - Read tournament info
- `match:read` / `match:write` - Match operations
- `score:read` / `score:write` - Score operations
- `display:write` - Control displays
- `timer:write` - Timer control

---

## Deployment

### Heroku

```bash
# Login to Heroku
heroku login

# Create app
heroku create your-app-name

# Set environment variables
heroku config:set SECRET_KEY=$(python -c "import secrets; print(secrets.token_hex(32))")

# Deploy
git push heroku main
```

### Environment Variables

| Variable | Description | Required |
|----------|-------------|----------|
| `SECRET_KEY` | Flask secret key. Without it, a key file on disk is used, which Heroku wipes on restart (everyone is logged out) | Yes |
| `DATABASE_URL` | Database connection string (`postgres://` is accepted). Defaults to SQLite, which Heroku also wipes on restart | Yes on Heroku |
| `ADMIN_PASSWORD` | Password for the `admin` account created on first start | Recommended |
| `SOCKETIO_ASYNC_MODE` | Force `gevent` / `eventlet` / `threading`; detected automatically | No |
| `FLASK_DEBUG` | Enable debug mode | No |

Run with one gunicorn worker (as in the `Procfile`): live updates are broadcast from memory.
New database columns are added automatically on startup, so an existing database keeps working after an update.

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
