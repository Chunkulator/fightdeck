# FightDeck

Event management system for robot combat events. See `docs/ARCHITECTURE.md` for the full
design.

## Status

First working slice of the "core event ops" MVP (see architecture doc §15): League/Event/
Team/Robot data model, round-robin/single/double-elimination matchmaking engine, the match
state machine (timers, pauses, KO/tap-out/forfeit/informal-decision), a live WebSocket layer,
and four role-based views (Judge, Admin/Director, Competitor, Audience).

**Auth is a placeholder.** There's no Clerk integration yet — `/login` lets you pick any
seeded person and "act as" them, so every view can be exercised locally. Swap this out for
real Clerk auth later; the capability model (`EventStaff.capabilities`) it will hang off of
is already in place.

Not yet built: OBS overlay, camera nodes, audience voting, leaderboards, payments/ticketing,
Swiss format, panel judging.

## Running it locally

Requires a local Postgres (this was built against Postgres 15 via Homebrew).

```bash
cd backend
python3.12 -m venv venv        # or any Python 3.10+
source venv/bin/activate
pip install -r requirements.txt

createdb fightdeck_dev         # first time only

python seed.py                 # wipes & re-seeds sample league/event data
uvicorn app.main:app --reload --port 8000
```

Then open http://localhost:8000/login and pick a persona:

- **Alice Chen** — League EO
- **Bob Nguyen** — Schedule Admin + Judge (Arena A)
- **Carla Ruiz** — Judge (Arena B)
- **Dev Patel** — Director
- **Sam Osei** — Scrutineer
- **Jess Adams** — Captain, Team Widowmaker
- **Tom Baker** — Captain, Team ScrapHeap

Or visit http://localhost:8000/audience directly — no login needed, matches the public view.

## Layout

```
backend/
  app/
    core/       config, DB session, placeholder auth, Jinja2 setup
    models/     SQLAlchemy models (see docs/ARCHITECTURE.md §3 for the domain hierarchy)
    services/   matchmaking engine, match state machine, WebSocket hub
    routers/    auth, admin, judge, competitor, audience, websocket
    templates/  Jinja2 + vanilla JS (server-rendered for speed; revisit if a richer
                client-side UI is needed later)
    static/     CSS + live.js (WebSocket reconnect + client-side clock tick)
  seed.py
docs/
  ARCHITECTURE.md
```
