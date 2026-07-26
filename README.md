# FightDeck

Event management system for robot combat events. See `docs/ARCHITECTURE.md` for the full
design.

## Status

First working slice of the "core event ops" MVP (see architecture doc §15): League/Event/
Team/Robot data model, round-robin/single/double-elimination matchmaking engine, the match
state machine (timers, pauses, KO/tap-out/forfeit/informal-decision), a live WebSocket layer,
league-wide role management, and a role-gated event hub (EO/Direct/Scrutineering/Judge/
Compete/View tabs).

**Auth is a placeholder.** There's no Clerk integration yet — `/login` lets you pick any
seeded person and "act as" them, so every view can be exercised locally. Swap this out for
real Clerk auth later; the capability model (`LeagueStaff.capabilities`) it will hang off of
is already in place.

Not yet built: OBS overlay/camera hardware integration (the Direct tab is a placeholder),
audience voting, leaderboards, payments/ticketing, Swiss format, panel judging.

## Navigation model

Three top-level areas, per the nav hierarchy:

- **Events** (`/events`) — discovery across all leagues ("find events near me" is a simple
  location-text filter, not real geocoding yet). Each event has a unique URL
  (`/events/{id}`) and is publicly viewable; which tabs you additionally see (EO, Direct,
  Scrutineering, Judge, Compete) depends on your league-wide capabilities and whether your
  team has a robot entered there.
- **League** (`/league`) — leagues you hold a role in. Each league has a unique URL
  (`/league/{id}`). EOs additionally get **Roles** (grant/revoke `eo`/`judge`/`director`/
  `admin`/`scrutineer` — an EO can't revoke another EO, only resign their own once another
  logged-in EO exists) and **Events** (this league's event list).
- **Team** (`/team`) — teams you're a member of. Each team has a unique URL (`/team/{id}`)
  for managing robots and entering events.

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
- **Priya Singh** — League EO, co-founder who hasn't logged in yet (demonstrates the
  resignation rule: Alice can't resign as EO until Priya logs in at least once)
- **Bob Nguyen** — Admin + Judge
- **Carla Ruiz** — Judge
- **Dev Patel** — Director
- **Sam Osei** — Scrutineer
- **Jess Adams** — Captain, Team Widowmaker
- **Tom Baker** — Captain, Team ScrapHeap

Or visit an event's `/events/{id}/view` directly — no login needed, matches the public view.

## Layout

```
backend/
  app/
    core/       config, DB session, placeholder auth, Jinja2 setup
    models/     SQLAlchemy models (see docs/ARCHITECTURE.md §3 for the domain hierarchy)
    services/   matchmaking engine, match state machine, WebSocket hub
    routers/    auth, events (hub + all role-gated tabs), league, team, websocket
    templates/  Jinja2 + vanilla JS (server-rendered for speed; revisit if a richer
                client-side UI is needed later)
    static/     CSS + live.js (WebSocket reconnect + client-side clock tick)
  seed.py
docs/
  ARCHITECTURE.md
```
