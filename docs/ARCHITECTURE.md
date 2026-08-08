# FightDeck Architecture

Event management system for robot combat events: league/event/team/robot registration,
matchmaking, live scoring and judging, public live results, an OBS-compatible broadcast
overlay, and camera-node footage capture for post-match review.

This document is the canonical architecture reference. Update it as decisions change.

## 1. Guiding principle

Combat robotics events are stressful to run. Where the system can either **hard-block** an
action or **warn prominently and let staff override**, default to the warning — help EOs,
referees, admins, and scrutineers, don't get in their way. (Established for robot-eligibility
checks - see §9; apply the same judgment elsewhere unless a specific case clearly needs a hard
stop.)

## 2. Technology stack

| Concern | Choice | Why |
|---|---|---|
| Backend | FastAPI (Python, async) | Fast local dev loop, native WebSocket support |
| Hosting | Railway / Fly.io / Render | Long-lived process — needed for WebSockets, background jobs. **Not Vercel** (serverless, no persistent connections) |
| Auth (humans) | Clerk | Organizations map to Leagues/Teams; hosted UI; webhooks sync to our DB |
| Auth (machines) | Long-lived device tokens | For OBS overlay browser sources and fixed/mounted camera nodes — no human present to log in |
| Database | PostgreSQL + SQLAlchemy (async) + Alembic | Relational domain, JSONB for evolving config (rulesets, inspection checklists) |
| Object storage | Cloudflare R2 (S3-compatible) | Zero egress fees — matters for public logo/photo traffic and match footage. Presigned PUT for all uploads; public CDN URLs for public assets (logos, robot photos); presigned GET only for private match footage |
| Real-time | WebSockets (FastAPI native) | Single event stream underlies match state, arena queues, overlay, camera triggers, audience views |
| Payments (future) | Stripe (not built yet) | Deferred, but data model designed so `Entry`/ticket/merch records can gain a nullable `Order`/`Payment` reference later without a rewrite |

## 3. Domain hierarchy

```mermaid
graph TD
    League --> Event
    League --> Team
    League -.owns.-> Ruleset[Ruleset library]
    League -.owns.-> Leaderboard[Leaderboard config]
    League -.owns.-> Arena
    League -.owns.-> WeightClassTemplate[WeightClass template library]
    Team --> Robot
    Event --> Session
    Event --> WeightClass
    WeightClassTemplate -.cloned into.-> WeightClass
    WeightClass --> Stage
    Stage -.source_stage.-> Stage
    Stage --> Match
    Match -.scheduled into.-> Session
    Match -.assigned to.-> Arena
    Robot -.Entry.-> Event
```

- **League** — persistent top-level entity (the actual Clerk Organization). Has multiple
  **EOs** as members. Any EO can create/schedule Events and Sessions within the league, and
  grant/revoke league-wide capabilities to others (see §4). Owns the reusable **Ruleset
  library**, the league's **Leaderboard** configuration, its **Arenas**, and its **WeightClass
  template library** (see §20 for the last two).
- **Event** — belongs to a League. Multi-day. Has Sessions and its own WeightClass rows (each
  usually started from one of the league's templates - see §20); draws on the league's Arenas
  directly (no per-event copy).
- **Session** — a real, ticketed time-block (e.g. "Day 1 Morning"). What the public buys
  tickets for (ticketing itself is a future feature — see §9). Has an ordered running list of
  matches, interleaved across weight classes.
- **WeightClass** — e.g. Antweight, Beetleweight, Featherweight, Sportsman. Belongs to Event -
  the row Entries/Stages/results actually attach to, usually cloned from a league-level
  WeightClassTemplate at setup time (see §20).
- **Stage** — a competition phase for one weight class (e.g. "Antweight Round Robin",
  "Antweight Finals"). Carries a **Ruleset**. Not tied to one Session — "Round Robin" might
  span Sessions 1–3. Can **chain**: a Stage may draw its entrants from another Stage's output
  (`source_stage` + advancement cutoff, e.g. "top 16 advance") instead of the full roster.
- **Match** — belongs to a Stage (ruleset + tournament semantics). Separately scheduled into a
  **Session** (ticketing block) and an **Arena** (physical location + queue position) — these
  are orthogonal axes and change independently and live.
- **Arena** — a physical fighting space, belongs to a League (see §20) - the same arena is
  reused, unmodified, across every event that league runs, not redefined per event. Has its own
  live queue and match state machine, independent of other arenas (multiple arenas run
  concurrently). Dynamic: can be retired mid-event (e.g. damage) — status field, matches on a
  retired arena get manually reassigned by whoever holds `admin`.
- **Team** — League-level. Name + optional logo/photo. Has a roster of members.
- **Robot** — belongs to a Team. Name, weight class, `locomotion_type`
  (`wheeled`/`shuffler`/`walker`), optional photo, short description.
- **Entry** — a Team/Robot opting into a specific Event + WeightClass. See §9 for
  capacity/waitlist rules.

## 4. Permission model

**Capability-based, not a role hierarchy** — one person commonly holds several capabilities at
once (at most events, referees/admins/scrutineers are the same handful of people; at larger
events they can be dedicated staff). Capabilities are granted **league-wide**, not per-event,
since in practice the same pool of people fulfils these roles across all of a league's events:
`eo`, `referee`, `director`, `admin`, `scrutineer` — combinable, stored as
`league_staff (user_id, league_id, capabilities[])`. Clerk (once wired up) handles identity;
this table handles authorization, since a single Clerk org-role field doesn't cleanly represent
one person holding several combinable capabilities.

- **`eo`** — create/manage Events and Sessions within the league; grant/revoke capabilities
  (including `eo`) for others via the league's Roles page. Four special rules, since `eo` is
  powerful enough to need its own governance:
  - Granting `eo` is only an **offer** until the recipient explicitly **accepts** it (they see
    an Accept/Decline prompt on the league page) — it doesn't take effect, and doesn't count as
    them holding the role, until then.
  - An EO **cannot revoke another EO's `eo` once it's been accepted** (no power struggles/
    lockouts) — they can only **resign their own** accepted role, and only once at least one
    *other accepted* EO exists in the league (so a league can't be orphaned with zero active
    EOs). An unaccepted offer has none of this protection - any current EO can rescind it,
    theirs or someone else's, since it's just an offer.
  - A person can hold `eo` (offered or accepted) in **at most one league at a time,
    system-wide** — this is what gates both granting `eo` to someone and creating a new league
    at all: anyone can create a league (no special permission needed, and it's auto-accepted
    since they chose it themselves), but only while they aren't already EO elsewhere.
- **`admin`** — reorder running order, bump matches between sessions/arenas, manage
  registration/entry confirmation. Shares the event hub's **EO tab** with `eo` itself.
- **`referee`** — match control: start timer, pause, countdowns, declare result. Any referee on
  duty can control any currently-live match (multiple arenas can be live concurrently).
- **`director`** — assign streams to arenas, cut broadcast feeds, control overlay content mode.
- **`scrutineer`** — perform weigh-in and safety inspection, reset inspection items to force
  re-check.

Each Event has a unique, publicly-viewable URL. Which additional tabs a visitor sees there
(EO, Direct, Scrutineering, Referee, Compete) depends on their league capabilities plus, for
Compete, whether any of their teams has a robot entered at that event — see §14.

## 5. Ruleset system

A **Ruleset** is a reusable, named entity (League-level library, e.g. "Standard Round Robin",
"Finals — No Time Limit"), managed from the league page's own **Rulesets** tab
(`/league/{id}/rulesets` - list + create/edit, no delete: `Stage.ruleset_id` isn't nullable, so
removing one already in use would either violate that constraint or silently orphan stages).
Assigned at the **Stage** level; Event/WeightClass can set a default that new Stages inherit,
overridable per Stage. When a **Match** is created it **snapshots** the active ruleset config —
later edits to the Ruleset template never retroactively change a match that already happened, and
a referee can further override that snapshot for one match/arena at a time from the console
itself (the "Match Rules" button - same `partials/ruleset_config_form.html` editor the league
page's own Rulesets form uses, see `app.routers.events.build_ruleset_config_from_form`) without
touching the shared Ruleset row.

**End conditions** (each individually toggleable): `knockout`, `double_knockout` (scored as a
tie), `forfeit`, `tap_out`, `referees_decision`.

**Referees' decision** — v1 ships **informal mode only** (single referee, or referees confer and one
enters the result). **Panel mode** (N judges, each independently scoring per-criteria —
damage/aggression/control, BattleBots-style — aggregated to a result) is designed for but
deferred.

**Crowd vote** (see §12) can optionally feed the referees' decision — configurable per
event/ruleset as `crowd_vote_authoritative`: true feeds/decides the result, false is a
display-only engagement stat.

**Timers**, all referee-triggered from a mobile browser UI:
- **Match clock** — main fight duration, default 3:00, configurable.
- **Pause** — a single generic pause (covers unstick, safety inspection, or anything else -
  there's no value in the UI distinguishing reasons a referee might stop the clock) — **always**
  stops the main clock (not a per-ruleset flag). Since the KO countdown and release timers are
  driven off the match clock's own elapsed time (not wall-clock, see below), pausing freezes
  them in place automatically, and resuming continues them from exactly where they were - a
  referee can also start or toggle either one while paused.
- **KO / double-KO countdown** — 10s default, configurable. Measured against match-elapsed-time
  rather than a wall-clock timestamp, so it rides along with the main clock's pause state for
  free (see `app/services/match_state.py`). Every start/toggle/cancel is logged as a
  `MatchEvent` carrying the match-elapsed-second it happened at, so the whole call can be
  replayed after the match.
- **Release/separation timer** — 10s default, configurable, per-robot. Same match-elapsed-time
  approach as the KO countdown, tracked independently per `MatchParticipant`.

## 6. Match state machine

```
scheduled → loading → [countdown] → active ⇄ paused → awaiting_decision → complete
```

The critical design point: **the physical fight ending and the result being finalized are
separate states.** A referees' decision can be delayed while referees review damage/footage,
potentially across one or two subsequent matches. The **arena is freed to load the next match
as soon as `awaiting_decision` is reached** — regardless of whether the decision has resolved.
An admin can be loading Arena A's next match while the previous match's referees are still
conferring.

**Bracket dependency** falls out of how elimination formats already work: a next-round match
already references its feeder matches, so it simply stays unschedulable until those resolve to
`complete`. **Round robin has no such dependency** — a pending decision only delays when its
points post to the standings table; nothing else waits on it.

## 7. Matchmaking & simulation engine

Pluggable **Stage formats**: `round_robin`, `grouped_round_robin`, `single_elimination`,
`double_elimination`, `swiss`.

- **Round robin** carries a scoring method: `trueskill` | `elo` | `bradley_terry` |
  `simple_points` — the same pluggable-strategy concept reused at League level for
  cross-event leaderboards (§8).
- **Grouped round robin** — FIFA-World-Cup-style group stage. `format_config.matches_per_entrant`
  sets each group's size (`matches_per_entrant + 1`, since every entrant plays everyone else in
  their own group once); the next stage's own `advancement_count` is split as evenly as possible
  across however many groups that implies (typically 1 or 2 per group). Ranking is only ever
  meaningful *within* a group, never combined into one flat table across the whole stage.
  Groups are assigned by `matchmaking.assign_groups`, which keeps same-team entrants apart
  whenever any arrangement allows it (only violated if a team has more entrants than there are
  groups — mathematically unavoidable) and *discourages* (a low-weight soft preference, not a
  rule) same-city entrants sharing a group, so local derbies in the group stage are less likely
  but not impossible.
- **Swiss** — a fixed number of rounds (`format_config.rounds`), each pairing entrants of similar
  running score rather than a full round robin's every-pair schedule (`matchmaking.
  generate_next_swiss_round`) — standard for large fields where a full round robin would need too
  many matches. Pairing is deterministic (rank by points, tie-break by entrant id, never random)
  so replaying the same results always reconstructs the same pairing. Each entrant's opponent is
  chosen by a `(rematch, same_team, same_city)` cost tuple, scanning outward from the nearest
  rank: rematches and same-team pairings (`team_of`) are both avoided whenever any alternative
  exists, only accepted if truly forced; same-city (`city_of`) is a soft tie-breaker between
  otherwise-equal candidates, not a reason to skip the nearer-ranked opponent on its own. An odd
  field's bye rotates to whoever hasn't had one yet and scores as a win.
- **Single/double elimination** — standard bracket seeding, feeder-match dependencies as above.

**Engine is a pure, stateless function**:
`(format, config, entrants, results_so_far) → (next_matches, standings, advancement)`
(`app.services.stage_progression.compute_stage_progress`, backed by the pairing generators in
`app.services.matchmaking` and the ranking logic in `app.services.standings`). This is reused
identically for:
- **Live operation** — output persists as real `Match` rows (not built yet — stage design/
  simulation below don't touch real Entry/Robot/Team data or create real matches).
- **Simulation** — output renders to a scratch/preview view, nothing persisted. Supports both
  **auto-play** (random fast-forward through an entire stage) and **manual step-through** (EO
  picks each winner to explore a specific path — "what if X beats Y").

Building both modes on one engine avoids maintaining two divergent implementations of each
bracket algorithm.

**Stage design + simulation UI** (`/events/{id}/eo/weight-class/{id}/design` and `/simulate`,
`app.routers.stage_design`): an EO defines an ordered sequence of Stages for one WeightClass
(chained via `Stage.source_stage_id`/`advancement_count` — no separate order column, the sequence
is always derived by walking the chain), then dry-runs it with 20 synthetic placeholder entrants
(`app.services.simulation`) before any real entries exist. Simulation state never touches the
DB — the whole fact list (entrants, results so far, tie-break choices) round-trips as one hidden
JSON form field per request, and standings/next-matches are always recomputed from that raw list
from scratch. `grouped_round_robin`'s team/city avoidance is exercised in simulation against a
fixed synthetic team/city map (`simulation.SYNTHETIC_TEAM_OF`/`SYNTHETIC_CITY_OF`) — real
team/city sourcing (from actual `Entry`/`Robot`/`Team` rows) is a live-stage-advancement concern,
not built yet.

## 8. Leaderboard system

Configurable **per League**:
- `none` — publish individual event results only, no cross-event aggregate.
- `points` — placement-based (needs Stage placement resolution), summed across events.
- `elo` / `trueskill` / `bradley_terry` — rating systems keyed off the raw match-result stream
  (winner/loser/tie), updated match-by-match, independent of event/bracket structure.

Every completed Match always produces a canonical result record (winner/loser/tie + weight
class + timestamp) regardless of which strategy a league uses — keeps the leaderboard layer
swappable and rating-engine-agnostic, and requires League-level persistent Team/Robot identity
(§3) since points need something stable to accumulate against across events.

## 9. Registration & compliance

**Registration flow**: Team/Robot register once at the League level, then create an **Entry**
opting into a specific Event + WeightClass.

- Each Event has an EO-configurable **max entrants**.
- Admission mode, **configurable per weight class per event**: auto-confirm first N (rest →
  waitlist) vs. waitlist-all with manual EO confirmation.
- **Waitlist auto-promotion is also configurable per weight class per event** — either the next
  waitlisted entry auto-promotes when a confirmed entry withdraws, or an EO must do it manually.

**Payments/ticketing/merch** — out of scope for v1, but designed for: `Entry` and future
ticket/merch models should carry a nullable future `Order`/`Payment` reference rather than
assuming registration is free. Stripe is the likely eventual processor (webhook-driven sync,
consistent with the Clerk integration pattern).

**Weigh-in**:
- `WeightClass.base_max_weight_g` — canonical grams internally; the class SETUP form (see §20)
  lets an EO type the limit in whichever unit is convenient (g/kg/lb, defaulting to the league's
  own `weight_display_unit`), converting to grams on save.
- Locomotion bonus subclasses — an arbitrary, EO-named list (`WeightClassSubclass`/
  `WeightClassTemplateSubclass`, see §20), not a fixed pair of multiplier fields. The 3 built-in
  defaults (Wheeled 0%, Shuffler +50%, Walker +100%) are a starting point, freely renamed/
  removed/added to per class.
- `Robot.locomotion_type` (still a fixed `wheeled`/`shuffler`/`walker` string - registration
  itself isn't generalized yet, only class setup is) is matched by name, case-insensitively,
  against the entrant's own weight class's subclasses to find the applicable bonus; no match
  (an EO-defined subclass with a different name, or a class with none at all) falls back to the
  base weight, no bonus.
- Compliance auto-computed from a scrutineer-entered `measured_weight`, with manual override
  available for disputed measurements.

**Safety inspection** — configurable checklist per weight class: an EO sets it up once on the
class's own league-level template (`WeightClassTemplateInspectionItem`, see §20), e.g.
`weapon_locks`, `battery_safety`, `rc_failsafe`, `power_light`, `no_wedges` (class-specific),
`max_weapon_rpm` (class-specific, a measured-value check like weigh-in, not a pass/fail) - cloned
into `InspectionItemDefinition` rows on the event's own WeightClass when that class is started
there. `RobotEventInspectionStatus` tracks each item independently per robot per event. A
**scrutineer** can reset any single item back to "not checked" at any time (e.g. after spotting a
repair) — this immediately drops the robot's overall eligibility.

**Eligibility** = weigh-in compliant AND all applicable safety items passed. Live-computed,
surfaced as a **prominent warning** (not a hard block — see §1) on the Scrutineering table and
on the referee console's queue view, where an ineligible robot's name is shown in red wherever it
appears (Load In tile, Up Next list) - a referee can still choose to Start the fight anyway, it's
an override, not a dead end.

**Match readiness** (`MatchParticipant.readiness`) is per-*match*, not per-robot-per-event - it
resets to `unknown` after each of a robot's fights (or before its first), since being ready for
one match says nothing about the next. Six states: `dns`, `unknown`, `ready_to_load`,
`loading_in`, `loaded_in`, `ready_to_fight`.

- The **team captain**, on their own Compete tab, can only toggle `unknown` ⇄ `ready_to_load`
  for their robot's next scheduled match - "repaired, in working order, safe to load in
  whenever called." That's the whole of their control; once a referee advances it further they
  can't toggle it back.
- A **referee**, on the Load In tile, can do that same toggle, or cycle a robot forward through
  the full progression (`unknown → ready_to_load → loading_in → loaded_in → ready_to_fight`,
  wrapping back to `unknown`), or mark/unmark `dns` independently - `dns` is an exception, not
  a step in the cycle.
- **Start Match Timer** only appears once every participant is `ready_to_fight`.
- **Forfeit** appears once all participants, or all but one, are `dns` - declares the non-`dns`
  robot(s) the winner, or a tie if literally everyone is `dns` (see `declare_end_condition` in
  §6 - the same "everyone loses = tie" rule a full-house knockout already used).
- Robots in `unknown` state are shown in yellow on the referee queue view (on top of the existing
  red for ineligible - see above; ineligible takes priority if both apply).

## 10. Real-time architecture

A single WebSocket-driven event stream underlies match state, arena running-order queues,
camera-node recording triggers, overlay content, and audience/public views. Each UI surface
subscribes to whichever slice it needs and, where permitted, writes back through the same
channel.

**Running order** is a live, reorderable queue **per Arena** (not per Session) — matches from
multiple weight classes interleaved, editable in real time (drag to reorder, bump to later in
the arena's queue, or move to a different arena/session entirely). The matchmaking engine
auto-suggests an initial order; any `admin` can modify it before or during a session. The referee
console's own queue view has its own lightweight version of this scoped to what a referee needs
mid-event: click any match in Up Next to load it straight in (promotes it to the front of the
arena's queue), drag to reorder the rest, or - the other direction - Delay the current Load In
match to send it to the back of the queue and promote whichever was next instead, for a team
that isn't ready yet without holding up the arena. Delay only shows when there's another match
queued to promote in its place.

**Client-side clock sync** — the match/queue clocks (`#clock`, `#queue-clock`) are rendered
server-side with an absolute reference point, not just a "seconds remaining" snapshot: each page
load/DOM patch carries `clock_started_at_ms` (epoch ms of `Match.clock_started_at`, from which the
full match duration is reconstructed — see `makeRemainingClock`'s comment for why the raw
"remaining" value can't be used as that duration directly) and `server_now_ms` (epoch ms of the
server's clock at render time). The client recomputes `remaining = duration - (Date.now() + offset
- clock_started_at_ms) / 1000` fresh on every tick, instead of decrementing a counter. Two devices
watching the same match no longer drift apart from their own tick-phase timing — both derive the
same value from the same server-anchored instant regardless of when their own callbacks fire.

`offset` (this device's clock skew from the server) isn't just captured once at page load: it's
kept in a shared `_serverClockOffsetMs`, re-seeded by every DOM patch's own `server_now_ms` and
independently refreshed every 10s via `GET /api/server-time` (`resyncServerClockOffset`) — a
one-time correction only accounts for skew *at that instant*, and a device's system clock can
drift away from the server's at its own rate afterward (negligible within one 3-minute match, but
real for a match paused/idle longer, or a live view left open across several fights with no patch
to re-seed it).

Ticks themselves are scheduled with `scheduleSecondTicks`, not a fixed-interval `setInterval`: each
firing computes exactly how many ms remain until the *next* whole-second boundary (from the
fractional part of the freshly computed `remaining`) and schedules one `setTimeout` for precisely
that gap, then repeats. Sampling on a fixed interval (e.g. every 250ms) only notices a
whole-second crossing up to that interval's length late, so the displayed number would sit on
screen anywhere from ~750ms to ~1250ms instead of an even, consistent 1000ms.

## 11. Broadcast & overlay

- **Stream** — an OBS browser-source instance, decoupled from Arena. A **director** can rebind
  any stream to any arena live, or cut one stream between multiple arenas as needed. Multiple
  simultaneous streams are supported (one per physical OBS screen).
- **Live mode** — driven by the bound arena's active match state (competitors, timer, score,
  ruleset-specific state like paused, tap-out declared).
- **Idle/"between fights" mode** — when the bound arena has no active match: rotates through
  standings/leaderboard, upcoming fights queue, robot intro cards. Auto-cycles, with manual
  override by the director.
- **QR code + short URL** to the mobile-friendly public results site, shown persistently or
  during idle mode.
- **Director Console** — UI surface for stream↔arena bindings and overlay content-mode control.

## 12. Camera nodes & footage

Browser-based capture clients (`getUserMedia`/`MediaRecorder`), **one-to-one** camera-to-client
mapping — works for a phone/tablet's onboard camera or a GoPro/webcam plugged into a laptop (a
station with 3 GoPros runs 3 separate browser clients).

- **`CameraNode.target`** — a specific `arena_id`, or `ambient` (crowd/referees/pits, for
  between-match filler content).
- **Auth, dual-mode**:
  - **Operator-driven** — Clerk session + `camera_operator` capability, for a cameraman
    actively repointing/reassigning the camera.
  - **Fixed/unattended** — long-lived device token (same pattern as the overlay's auth),
    generated once via a setup URL opened on the device before the event, so a camera bolted to
    an arena keeps working through reloads/network drops without anyone re-authenticating
    mid-event.
- **Recording granularity**:
  - **Arena-targeted cameras** — discrete recordings, auto-segmented off match-state events: a
    **match recording** starts at match-start and stops at match-end, then a **B-roll
    recording** covers the gap until the next match starts.
  - **Ambient cameras** — one continuous recording for the entire event, no segmentation.
- **Footage** entity — references the CameraNode, start/end timestamps, R2 storage path, linked
  Match(es). Since the match event log already timestamps every milestone (start, pause,
  tap-out, decision, etc.), review can jump straight to a moment within the recording once its
  start time is known.
- **YouTube auto-upload** — deferred; the Footage/R2 model already carries everything a later
  upload pipeline would need (file, match/event association, timestamps), so deferring it
  doesn't block anything designed here.

## 13. Audience engagement

Two distinct voting mechanics, both **configurable per event/weight class**:

- **Per-match crowd vote** ("who won this fight") — `crowd_vote_authoritative` toggle: feeds/
  decides the informal referees' decision when true, or is purely a displayed engagement stat
  when false.
- **Crowd Favorite** — a popularity vote for a favorite robot **within a weight class**,
  aggregated across the whole event (not tied to any single match), resulting in an award. One
  upsertable vote per voter per weight class — changeable as many times as they like — until a
  `admin` locks voting (`crowd_favorite_locked_at`), after which the tally is final and
  the award is computed. In-venue-only vs. open-to-remote-viewers is configurable per weight
  class/event.

**In-venue vs. remote** is enforced only by **controlled link/QR distribution** — in-venue
screens/overlay show a voting-enabled URL, the stream shown to remote viewers shows a view-only
URL — not by geofencing or identity verification (impractical to do reliably). Lightweight
per-device vote throttling (one vote per browser session/local-storage token) prevents casual
spamming; a remote viewer who obtains the in-venue link regardless is an accepted limitation.

## 14. UI surfaces

Four surfaces, sharing the real-time infrastructure but differing in realtime/non-realtime mix
and write permissions:

1. **Referee** — mobile, heavily realtime: live match control.
2. **Event Admin / Director** — realtime for anything live-operational (running-order queue,
   arena status, stream↔arena bindings — Director Console lives here), non-realtime for
   registration approval, ruleset/stage configuration, staff capability grants.
3. **Competitor** — mostly read-only (own match schedule, upcoming opponent, live queue
   position), with write access limited to robot-readiness confirmation and own team/robot
   registration management.
4. **Audience** (in-venue or remote, no auth) — realtime current-match/queue state per arena,
   non-realtime standings/history, plus the voting features in §13.

## 15. MVP scope & phasing

- **v1 — core event ops**: League/Team/Robot registration & Entry, weigh-in/safety compliance,
  matchmaking (round robin, single elimination, double elimination) with simulation, live
  scoring/judging (informal decision mode), capability-based permissions, running-order
  scheduling.
- **v2**: public live results site, leaderboards.
- **v3**: OBS overlay, broadcast/Director Console, audience voting.
- **v4**: camera nodes, footage review.
- **Deferred / designed-for-but-not-built**: panel judging (multi-judge per-criteria scoring),
  Swiss format, YouTube auto-upload, payments/ticketing/merch, geofencing or stronger
  anti-spoofing for voting.

## 16. Demo / try-it-out sandboxes

`/demo/referee` lets anyone try the referee console without an account. Rather than a parallel mock
UI, a demo session is a real League/Team/Robot/Event/Arena/Match tree (tagged
`League.demo_session_id`) that the visitor is auto-logged into with `LeagueStaff(capabilities=
["referee", "scrutineer", "eo"])` scoped to just that one league - every existing referee/
scrutineer/EO route/template/permission check then runs completely unmodified. One session grants
all three capabilities together rather than splitting into separate per-role demo kinds - a visitor
can freely click between the Referee, Scrutineering, and EO tabs on the same sandbox event.

- **Identity**: a logged-in visitor acts as themselves (`DemoSession.owner_user_id`) - no cookie
  change, so leaving the demo doesn't strand them logged in as someone else, and returning to
  `/demo/referee` resumes the same sandbox by `owner_user_id`. An anonymous visitor has no real
  account to grant capability to, so a throwaway `User` is auto-created (`demo_user_id`) and
  `fd_dev_session` is set to it directly; since there's no login to key off of on their next
  visit, the browser stores the session's own id in `localStorage` and round-trips it back as a
  token (`/demo/referee/enter?token=...`).
- **Reset**: wipes the session's existing league tree (explicit ordered delete, not DB cascade -
  real leagues never want an accidental cascading delete) and reseeds a fresh copy of the same
  fixture, minting a new League/Event/Arena each time (so the URL changes on reset).
- **Expiry**: Postgres has no Redis-style per-row TTL. `DemoSession.expires_at` is just a column,
  checked at lookup time (`get_or_create_referee_session` treats an expired session as if it
  doesn't exist and creates a fresh one) - a background `asyncio` loop in `app.main`'s lifespan
  actually deletes expired sessions (+ their league tree + throwaway user) every 15 minutes, so
  they don't just accumulate. TTL is 2 hours from creation, refreshed on Reset.
- Demo leagues/events are excluded from public listings (`Event` query joins `League` and
  filters `demo_session_id IS NULL`).
- **Robot roster**: `app.services.demo.DEMO_ROBOTS` is a fixed pool of 20 AI-generated robots/
  team logos (art in `app/static/demo_assets/{robots,logos}/`, generated via `tools/
  generate_roster_robots.py` / `generate_logos.py` against `tools/robot_roster.json`), shared
  across every capability the session grants. All 20 are seeded as full Team/Robot/Entry/WeighIn/
  InspectionStatus rows every session, giving the scrutineering and EO tabs a realistic roster to
  work through too, not just the referee console. Weigh-in status is computed with the exact same
  formula as a real scrutineer's (`events.py`'s `_weight_threshold_g`: `base_max_weight_g × {wheeled:
  1, shuffler: 1.5, walker: 2}`), so the demo's compliant/overweight split is exactly what the
  ruleset says it should be. The EO tab's weight-class competition design/simulation page (§7) works
  on this same demo weight class - the simulation itself always uses its own 20 synthetic
  placeholder entrants though, never this DEMO_ROBOTS roster, since it's a dry-run tool meant to work
  before real entries exist.
- **Scheduling**: real events never run a robot twice within a few fights of its last one - it
  needs real repair time. So each session shuffles all 20 and pairs them up consecutively
  (10 matches, nobody repeats) rather than round-robining a small subset - the shuffle is
  reseeded every Reset, so which robots face which changes each time.

## 17. Match phases & arena obstacles

Some weight classes run their match in named phases that drive physical arena obstacles - e.g.
"screws enabled, pit closed" for 2 minutes, then "screws enabled, pit open" for 2 minutes. In a
`manual`-mode arena, a referee flips the obstacle by hand when they see the phase change coming; in
an `automatic`-mode arena, it's driven by hardware (USB RC servo controllers over WebUSB/
WebSerial) reacting to the phase boundary itself. Only the `manual`/`automatic` distinction
(`Arena.obstacle_control_mode`) is modeled today - the actual WebUSB/WebSerial control is
deferred until there's real hardware to build against.

- **Data model**: phases are just another key in a `Ruleset.config` blob (`"phases": [{"name":
  str, "duration_seconds": int, "obstacles": {key: bool}}, ...]`), snapshotted onto each `Match`
  at creation time exactly like every other ruleset field - no new columns on `Match` itself.
  Optional: most rulesets have none, in which case a match is just one undivided block for its
  `match_duration_seconds`, exactly as before this existed. When phases *are* present, they
  become the sole source of truth for the match's total duration (`match_state.
  get_match_duration_seconds` sums them) - a ruleset can't have its phases and its overall length
  silently disagree.
- **Current phase is computed, not stored**: `match_state.get_phase_progress` derives which
  phase a match is in, and how far into it, purely from `match_elapsed_seconds` - the same
  pause-aware elapsed-time value the KO/release timers already use. No mutable per-match phase
  state to keep in sync.
- **UI**: the referee live view's phase bar (`referee_live.html`/`#phase-bar`) is a segmented
  progress bar - one colored block per phase, sized proportionally to its share of the match,
  with a dark fill overlay showing overall elapsed progress. It ticks off the exact same
  server-synced `remaining` value `live.js`'s main clock already computes each tick (phase
  position is just `duration - remaining`), so there's no separate clock/offset for it. A
  countdown badge overlays the bar for the last `PHASE_COUNTDOWN_THRESHOLD_S` (10) seconds before
  a phase boundary - right-aligned against the boundary line itself, spanning from the bar's
  start to the current phase's end - the referee's cue to flip the obstacle by hand in a `manual`
  arena - and stays hidden the rest of the time, including through the match's final phase
  (there's no "next phase" to count down to there; the main clock already covers "time left in
  the match").

## 18. Arena partitions & the shared match clock

Some arenas are physically split into multiple pens (partitions) that fight simultaneously but
share one match clock - the same audible buzzer/timer and the same phase-driven obstacle
schedule governs every partition's bout at once, even though each partition holds its own
independent fight (different robots, independent KO/release timers, independent end conditions).
Most arenas have zero partitions and behave exactly as before this existed.

- **Data model**: `ArenaPartition` (`arena_id`, `name`, `position`) - a thin row per pen, ordered
  for the tab bar. `Match.partition_id` (nullable FK) records which partition a match is loaded
  into; `None` means either an unpartitioned arena, or a match still sitting in the shared
  "unassigned" queue waiting to be loaded into a specific partition. No new clock-state columns -
  each match keeps its own `clock_started_at`/`clock_seconds_remaining`/`state` exactly as
  before; the shared clock is an invariant the *action routes* maintain (see below), not a
  separate piece of state to keep in sync.
- **Queue model**: matches aren't auto-promoted into a partition the way an unpartitioned arena's
  queue front auto-becomes the Load In tile. A referee explicitly loads a match from the shared
  "Up Next" pool (`partition_id IS NULL`) into a specific partition; whatever was loaded there
  before is released back into the pool. Cancelling a match also releases its partition slot back
  to the pool (`match_state.cancel_match` resets `partition_id`).
- **Shared clock via group actions, not shared state**: `app.routers.events` distinguishes
  fight-specific actions (readiness, KO, release, tap-out, forfeit, referee's decision - resolved
  per-partition via `_live_match_for_slot`/`_currently_live_match_for_slot`) from clock-governing
  actions (start, the pre-match countdown's confirm, pause, resume, time-expire - resolved
  arena-wide via `_matches_in_states_for_arena`, applied to every partition's relevant match at
  once with one shared timestamp so their clocks stay in lockstep - see `match_state.
  begin_pre_match_countdown`/`start_timer`/`resume_timer`'s `now` parameter). Cancelling during
  the shared pre-match countdown aborts the whole synchronized start; cancelling an already-active
  or paused fight only aborts that one partition's bout, leaving the shared clock (and any other
  partition's fight) running.
- **UI**: `referee_queue.html` and `referee_live.html` both show a row of partition-switch buttons
  inside the Load In/On now/Live panel, but only once an arena has more than one
  (`partitions|length > 1`). The Load In pane is entirely scoped to whichever partition is
  selected (its own queue slot, its own readiness grid). The live view reads two matches:
  `arena_match` (whichever match is live *anywhere* in the arena - the shared clock/phase-bar/
  pause-resume's representative, since every live match across partitions is kept in lockstep) and
  `match` (this partition's own live match specifically, or `None` if nothing's loaded here right
  now - drives the KO/release/tap-out controls and shows an empty state, or the decided-match
  panel, instead of robot columns).
- **Switching partitions never touches the shared clock's own DOM/JS**: the live view splits its
  match-card markup into two pieces - everything clock-related (badge, pre-match beat, `#clock`,
  pause/resume, `#phase-bar`) stays directly in `referee_live.html`, while the partition-specific
  piece (KO/release controls, robot columns, the decided-match panel) lives in its own partial,
  `partials/referee_live_partition_panel.html`, rendered inside `#partition-panel` and also
  reachable standalone via `GET .../live-panel` (see `_partition_panel_context`, shared by both
  routes so they can never drift out of sync). Clicking a partition tab
  (`live.js`'s `refreshLivePartitionPanel`) fetches only that fragment and swaps
  `#partition-panel.innerHTML`, restarting just `tickCountdown`/`tickReleaseTimers` (tracked in
  their own `_panelTickIntervals`, separate from the clock's `_tickIntervals`/`_tickTimers`) -
  `tickClock`'s `scheduleSecondTicks` loop, and the phase bar it drives, are never stopped or
  re-read, so the one shared timer can't glitch just because the viewed partition changed.

## 19. Rumble matches

`Match.match_type` (`standard`|`rumble`) marks an open-call match rather than a scheduled
roster: a rumble has **no `MatchParticipant` rows at all**. Whichever robots are still working
just get brought up and loaded in ad-hoc by their captains as the rumble forms - which specific
robots those are isn't something this app tracks, so there's nothing to attach a per-robot
readiness, KO/release countdown, tap-out, or referees'-decision winner to. Since there's no
per-robot state to hold the Load In cohort's progress, `Match.rumble_readiness` (same four
values as participant readiness, minus dns/unknown) holds it at the match level instead - one
shared state for however many robots are physically in the pen. Time behavior itself isn't
rumble-specific - `match_state.time_expire` runs exactly the same for both match types, landing
in `awaiting_decision` either way (see #6) - a rumble just has no winner for that step to
resolve between, so `match_state.complete_rumble` (a single "Mark Complete" action, no
`winner_robot_id`) is how it actually leaves that state instead of `submit_informal_decision`.

- **Load In**: no robot grid at all (there's no roster to show) - just an "open call" note and
  four blanket buttons (Ready to Load/Loading In/Loaded In/Ready to Fight) that set
  `match.rumble_readiness` directly via `match_state.set_all_readiness`. Start Match becomes
  available once `rumble_readiness == "ready_to_fight"` - the standard match's equivalent
  per-participant check (and `_partition_readiness`'s shared-clock gate, see #18) both
  special-case `match_type == "rumble"` to read this field instead of iterating
  `match.participants`, since `all(...)` over an empty participant list is vacuously true and
  would otherwise let an unready rumble start immediately.
- **Live view**: once running, a rumble's partition-panel fragment renders nothing at all - the
  shared clock, pause/resume, cancel, and phase bar (all outside the panel, see #18) are the
  whole UI. `Referee's Decision` is hidden while paused (nothing to decide early); Cancel Match
  still works, and additionally resets `rumble_readiness` back to `ready_to_load`.
- **Up Next / Recent Matches**: `matchup_row` (`referee_queue.html`) shows a plain "Rumble" label
  instead of a matchup line whenever `match_type == "rumble"`, in every context - there's never a
  real roster to display, before or after the fact.
- **Demo**: the referee demo seeds one empty rumble at the very end of the queue (see
  `app.services.demo`), landing in the shared Up Next pool like any other unassigned match.

## 20. Arena/WeightClass league-level setup

Arena and WeightClass were originally both Event-scoped - real use made that the wrong default:
the same physical arena and the same "Antweight" definition get reused event after event by a
recurring league, not redefined from scratch each time. Two different fixes, because they have
different needs:

- **Arena has no per-event state of its own** (`Match.arena_id` points straight at it) - moved to
  belong directly to a **League** (`Arena.league_id`), full stop, no per-event copy. Every event
  a league runs can use any of its arenas; `referee_arena_picker`/`eo_dashboard`/`public_view`/
  `direct_console` all query `Arena.league_id == event.league_id` rather than a per-event FK.
  Managed from the league page's own **Arenas** tab (`/league/{id}/arenas`) - name + partition
  count (creates `ArenaPartition` rows, see §18) is genuinely all there is to it.
- **WeightClass has real per-event state** (Entries, Stages, Matches, results all key off it, and
  `Entry`'s own uniqueness is `(robot_id, weight_class_id)` - two different events both running
  "Antweight" can't share one row without a robot being blocked from entering it twice). Split in
  two instead, the same "league owns the definition, Stage/Event references or clones it" shape
  `Ruleset` already established (see §5):
  - **`WeightClassTemplate`** (league-level) - name, `base_max_weight_g`, `rules_bullets` (short
    bullet points shown between matches on the in-venue display and OBS overlay - see §11),
    `WeightClassTemplateSubclass` rows (locomotion bonus subclasses - see §9's Weigh-in), and
    `WeightClassTemplateInspectionItem` rows (the safety checklist - see §9's Safety inspection).
    Also carries a `compatible_arenas` many-to-many to the league's own Arenas - informational for
    now, nothing yet enforces it when assigning a match to an arena. Managed from the league
    page's own **Classes** tab (`/league/{id}/classes`); creating one has a shortcut back to
    Arenas (`+ New arena`, opens in a new tab from the New-class form to avoid losing in-progress
    typing, or redirects straight back from the Edit form, which already has somewhere durable to
    return to).
  - **`WeightClass`** (unchanged table, still Event-scoped) - starting an event's actual
    competition for a class ("Add a weight class" on the event's own EO dashboard) clones a
    template's `base_max_weight_g`/`rules_bullets`/subclasses/checklist into a fresh WeightClass +
    `WeightClassSubclass` + `InspectionItemDefinition` rows, recording `template_id` for
    provenance only - nothing reads it live, and editing the template afterward never
    retroactively changes an event already running a class cloned from it.

`League.weight_display_unit` (g/kg/lb) stays the one persisted unit setting (§9) - a
WeightClassTemplate's own create/edit form lets an EO type the weight limit in whichever unit is
momentarily convenient, converting to grams on save, but doesn't persist which unit that was;
re-editing later always shows the value converted into the league's own configured unit.
