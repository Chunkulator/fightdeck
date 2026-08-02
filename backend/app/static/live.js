// "Cancel Fight" is a two-step confirm, entirely client-side - the button itself never submits
// anything. First click reveals the real "Confirm" submit button; clicking "Cancel Fight" again
// (instead of Confirm) just hides it again - "cancels the cancellation".
function toggleCancelConfirm() {
  const btn = document.getElementById("cancel-confirm-btn");
  if (!btn) return;
  btn.style.display = btn.style.display === "none" ? "inline-block" : "none";
}

// Recent Matches panel's pencil control - purely client-side swap of each participant's normal
// result badge for a "Winner?" reassignment button in the exact same slot (see result_badge in
// referee_queue.html), so an in-edit row looks exactly like a still-pending awaiting_decision one.
// Nothing is submitted (and no match state changes) until a referee actually picks a winner, so
// the "X" undoing back to the pencil is just hiding those buttons again, no server round-trip
// needed to "undo" an edit that was never sent.
function toggleResultEdit(btn) {
  const row = btn.closest(".recent-match-row");
  if (!row) return;
  const opening = btn.getAttribute("aria-label") !== "Cancel edit";
  row.querySelectorAll(".result-badge-slot").forEach((el) => { el.style.display = opening ? "none" : ""; });
  row.querySelectorAll(".result-edit-slot").forEach((el) => { el.style.display = opening ? "flex" : "none"; });
  const caption = row.nextElementSibling;
  if (caption && caption.classList.contains("result-edit-caption")) caption.style.display = opening ? "block" : "none";
  btn.innerHTML = opening ? "&#10005;" : "&#9998;";
  btn.setAttribute("aria-label", opening ? "Cancel edit" : "Edit result");
}

// Pages with a #ajax-zone element (referee console, scrutineering) patch just that zone in
// place instead of a full page reload/navigation on every form submit - avoids the visible
// reflow/glitch/scroll-jump a real navigation causes. Every other page (event hub tabs, etc.)
// still just does a full reload on a live update - they don't have this zone, so
// applyFreshHtml's fallback covers them.
let _tickIntervals = [];
// Self-correcting schedulers (see scheduleSecondTicks) - a plain setInterval id isn't enough to
// cancel these, since each one reschedules itself via a fresh setTimeout every tick.
let _tickTimers = [];

// The KO countdown and release timers are the only ones scoped to one partition's own fight
// (everything else - the main clock, the phase bar, the pre-match beat - belongs to the arena's
// one shared match clock, see docs/ARCHITECTURE.md #18) - tracked in their own arrays so
// refreshLivePartitionPanel can restart just these two on a tab switch, via stopPanelTickers(),
// without touching (or so much as re-reading) anything clock-related.
let _panelTickIntervals = [];

// Any form submit - whether a native navigation (queue view) or AJAX-intercepted (live view,
// see below) - already means we're about to have fresh state one way or another (a real
// navigation, or our own fetch's response). Suppress the WS ping's own reload/refresh for a
// few seconds after any submit so it can't race a native form's in-flight redirect: e.g.
// clicking "Start Match Timer" POSTs and the browser is mid-navigation to the live view when
// the resulting broadcast arrives on this (about to be replaced) page's WebSocket - without
// this guard, that ping's location.reload() could win the race and strand the referee back on
// the queue view instead of following the server's redirect to the live view.
let _suppressLiveUpdatesUntil = 0;
document.addEventListener("submit", () => {
  _suppressLiveUpdatesUntil = Date.now() + 3000;
});

function stopPanelTickers() {
  _panelTickIntervals.forEach((id) => clearInterval(id));
  _panelTickIntervals = [];
}

function stopTickers() {
  _tickIntervals.forEach((id) => clearInterval(id));
  _tickIntervals = [];
  _tickTimers.forEach((t) => {
    t.cancelled = true;
    clearTimeout(t.timeoutId);
  });
  _tickTimers = [];
  stopPanelTickers();
}

function initTickers() {
  stopTickers();
  tickClock();
  tickQueueClock();
  tickCountdown();
  tickReleaseTimers();
  tickPrematch();
  initUpNextInteractions();
}

function applyFreshHtml(html) {
  const zone = document.getElementById("ajax-zone");
  if (!zone) {
    location.reload();
    return;
  }
  const fresh = new DOMParser().parseFromString(html, "text/html").getElementById("ajax-zone");
  if (!fresh) {
    location.reload();
    return;
  }
  zone.innerHTML = fresh.innerHTML;
  initTickers();
}

// Both the queue view and the live view have a #ajax-zone zone, but they're
// different pages - an action can move you from one to the other (Start: queue -> live;
// Cancel/resolve/time-expire: live -> queue). If the fetch's final URL (after following any
// redirect) lands on a different path than the one we're currently on, that's a genuine mode
// change - do a real navigation instead of patching the current page's zone with the other
// page's content, which would produce a broken hybrid (e.g. live-view timer controls stuffed
// inside the queue view's shell).
function applyFetchResult(resp, html) {
  const finalPath = new URL(resp.url, location.href).pathname;
  if (finalPath !== location.pathname) {
    location.href = resp.url;
    return;
  }
  applyFreshHtml(html);
}

async function refreshDynamicZone() {
  try {
    const resp = await fetch(location.href, { credentials: "same-origin", cache: "no-store" });
    applyFetchResult(resp, await resp.text());
  } catch {
    location.reload();
  }
}

// Delegated so it keeps working after applyFreshHtml swaps in new form elements - only takes
// over forms inside the patchable zone; forms elsewhere (other pages) submit/navigate normally.
document.addEventListener("submit", async (e) => {
  const zone = document.getElementById("ajax-zone");
  if (!zone || !zone.contains(e.target)) return;
  e.preventDefault();
  const form = e.target;
  try {
    const resp = await fetch(form.getAttribute("action"), {
      method: (form.getAttribute("method") || "POST").toUpperCase(),
      body: new FormData(form),
      credentials: "same-origin",
    });
    applyFetchResult(resp, await resp.text());
  } catch {
    location.reload();
  }
});

// Live view only: re-fetches just the #partition-panel fragment (this partition's own robot
// columns/KO/release controls) and swaps it in, restarting only tickCountdown/tickReleaseTimers -
// the shared match clock's own DOM (#clock, #phase-bar) and ticking (tickClock/scheduleSecondTicks)
// are never touched, so switching tabs can't glitch it (see docs/ARCHITECTURE.md #18). Returns
// false (having done nothing) when there's no #partition-panel on this page at all - the caller
// falls back to the old full-zone refresh, which is what the queue view still needs (switching
// tabs there can change which whole card is showing, not just one fragment inside it).
async function refreshLivePartitionPanel(partitionId) {
  const panel = document.getElementById("partition-panel");
  if (!panel) return false;
  try {
    const resp = await fetch(`${panel.dataset.panelUrl}?partition=${encodeURIComponent(partitionId)}`, {
      credentials: "same-origin",
      cache: "no-store",
    });
    panel.innerHTML = await resp.text();
  } catch {
    location.reload();
    return true;
  }
  stopPanelTickers();
  tickCountdown();
  tickReleaseTimers();
  return true;
}

function highlightPartitionTab(partitionId) {
  document.querySelectorAll("a.partition-tab").forEach((el) => {
    el.classList.toggle("btn-outline", el.dataset.partitionId !== partitionId);
  });
}

// Partition-switch tabs (referee_queue.html / referee_live.html) are plain links (?partition=...) so
// they still work with JS disabled, but intercepted here to avoid a full navigation.
// history.pushState (rather than location.href) updates the URL bar/back-button without
// triggering that reload itself.
document.addEventListener("click", async (e) => {
  const link = e.target.closest("a.partition-tab");
  if (!link) return;
  const zone = document.getElementById("ajax-zone");
  if (!zone || !zone.contains(link)) return;
  e.preventDefault();
  const partitionId = link.dataset.partitionId;
  history.pushState({}, "", new URL(link.getAttribute("href"), location.href));
  highlightPartitionTab(partitionId);
  if (!(await refreshLivePartitionPanel(partitionId))) await refreshDynamicZone();
});

// Switching partitions via the back/forward buttons after the pushState above needs the same
// re-fetch - the browser only restores the URL, not the page's contents.
window.addEventListener("popstate", async () => {
  if (!document.getElementById("ajax-zone")) return;
  const partitionId = new URLSearchParams(location.search).get("partition");
  if (partitionId) {
    highlightPartitionTab(partitionId);
    if (!(await refreshLivePartitionPanel(partitionId))) await refreshDynamicZone();
  } else {
    await refreshDynamicZone();
  }
});

function connectLive(channel) {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws/${channel}`);
  ws.onmessage = () => {
    if (Date.now() < _suppressLiveUpdatesUntil) return;
    if (document.getElementById("ajax-zone")) {
      refreshDynamicZone();
    } else {
      location.reload();
    }
  };
  ws.onclose = () => {
    setTimeout(() => connectLive(channel), 2000);
  };
}

// This device's best current estimate of (server clock) - (its own Date.now()). A page
// load/DOM patch's own server_now_ms seeds it immediately (see makeRemainingClock below), and
// resyncServerClockOffset refreshes it every SERVER_TIME_RESYNC_MS after that - a one-time
// correction only accounts for this device's clock skew *at that instant*; system clocks drift
// at their own rate afterward (cheap oscillators run a few to a few dozen ppm fast/slow), which
// is unnoticeable within one 3-minute match but real for a match paused/idle for longer, or a
// live view left open across several fights with no DOM patch to re-seed it in the meantime.
let _serverClockOffsetMs = 0;

function updateServerClockOffset(serverNowMs) {
  _serverClockOffsetMs = serverNowMs - Date.now();
}

const SERVER_TIME_RESYNC_MS = 10000;

async function resyncServerClockOffset() {
  const t0 = Date.now();
  try {
    const resp = await fetch("/api/server-time", { cache: "no-store", credentials: "same-origin" });
    const data = await resp.json();
    const roundTripMs = Date.now() - t0;
    // The server stamped now_ms partway through this request/response round trip, not at the
    // instant we're about to treat it as "now" - uncorrected, however long the round trip took
    // shows up directly as error in the offset. Assuming symmetric latency (the standard
    // NTP-style approximation), the server's clock was at roughly now_ms + half the round trip
    // by the time the response actually arrived. Request latency varies tick to tick (a few ms
    // one time, a couple hundred the next on a flaky connection), and this offset feeds a clock
    // that's already ticking on-screen - an uncompensated jump big enough can visibly skip (or,
    // the other direction, rewind) a displayed second. See also the monotonic clamp in
    // tickClock/tickQueueClock, which catches whatever jitter this doesn't.
    updateServerClockOffset(data.now_ms + roundTripMs / 2);
  } catch {
    // transient fetch failure - leave the existing offset in place rather than disrupt the clock
  }
}
setInterval(resyncServerClockOffset, SERVER_TIME_RESYNC_MS);

// Builds a function that computes "remaining seconds" fresh from an absolute reference point
// on every call, instead of decrementing a counter once per tick. Two devices ticking their own
// setInterval independently drift apart by however far their tick phases happen to land within
// each second (up to ~2s observed) - anchoring every computation to the *server's* clock_started_at
// timestamp (adjusted by this device's own clock offset from the server, kept fresh by the
// periodic resync above) means both devices compute the same value at the same real-world
// instant, regardless of when their own interval callbacks fire.
//
// remainingAtStart is already net of elapsed-since-match-start (that's what
// current_clock_seconds computes server-side), while elapsed-since-match-start is exactly what
// gets measured again below against clock_started_at - subtracting it a second time overstates
// how much time has passed by however long the match had already been running at render time,
// so every DOM patch well into a match (KO count, release timer, pause/resume...) made the clock
// visibly skip ahead. Reconstructing the full match duration up front avoids counting that same
// stretch of elapsed time twice.
function makeRemainingClock(el, remainingAtStart) {
  const startedAtMs = parseInt(el.dataset.startedAtMs, 10);
  const serverNowMs = parseInt(el.dataset.serverNowMs, 10);
  const hasSync = Number.isFinite(startedAtMs) && Number.isFinite(serverNowMs);
  const durationS = hasSync ? remainingAtStart + (serverNowMs - startedAtMs) / 1000 : null;
  if (hasSync) updateServerClockOffset(serverNowMs);
  const pageLoadMs = Date.now();

  return () => {
    if (hasSync) {
      const elapsedS = (Date.now() + _serverClockOffsetMs - startedAtMs) / 1000;
      return Math.max(0, durationS - elapsedS);
    }
    const elapsedS = (Date.now() - pageLoadMs) / 1000;
    return Math.max(0, remainingAtStart - elapsedS);
  };
}

// Wraps a raw "remaining seconds" reading so the *displayed* whole-second value can never jump
// by more than one between consecutive renders, in either direction. A mid-match server-time
// resync (see resyncServerClockOffset) nudges the shared clock offset by however much request
// latency varied between resyncs - a tick that lands right after one can see `remaining` jump by
// more than a second, which otherwise either skips a digit the referee should have seen, or (worse)
// briefly ticks the clock backward. getRemaining() is still computed fresh from absolute time on
// every call, so clamping the *display* here never accumulates drift - it just holds the shown
// value back (or steady) for at most a tick or two while the next natural tick catches up.
function makeMonotonicFloor() {
  let last = null;
  return (remaining) => {
    let floored = Math.floor(remaining);
    if (last !== null) {
      if (floored > last) floored = last;
      else if (floored < last - 1) floored = last - 1;
    }
    last = floored;
    return floored;
  };
}

// Schedules `onTick` to fire exactly once per real second, landing right on the instant the
// displayed value should change - rather than sampling on a fixed interval (e.g. every 250ms),
// which only notices a whole-second crossing up to that interval's length late, so the visible
// number sits on screen anywhere from ~750ms to ~1250ms instead of a clean, even 1000ms. Each
// firing recomputes the delay to the *next* crossing from onTick's own fresh reading (rather
// than just waiting a flat 1000ms again), so approximation error can't accumulate into drift
// over a long-running clock. onTick must return the current "remaining" float; its fractional
// part is exactly how far off the next whole-second boundary is.
function scheduleSecondTicks(onTick) {
  const canceler = { cancelled: false };
  const loop = () => {
    if (canceler.cancelled) return;
    const remaining = onTick();
    const fractionalMs = (remaining - Math.floor(remaining)) * 1000;
    // guard against a near-zero delay (e.g. remaining lands almost exactly on a whole second)
    // re-firing immediately and busy-looping
    const delay = fractionalMs > 5 ? fractionalMs : 1000;
    canceler.timeoutId = setTimeout(loop, delay);
  };
  loop();
  return canceler;
}

// Drives the phase bar (see referee_live.html / match_state.get_phase_progress) off the exact
// same synced `remaining` value tickClock already computed each tick - phase position is just
// "match duration minus remaining", so there's no need for a second independent clock/offset
// here, just a fresh read of whatever tickClock already worked out this tick.
const PHASE_COUNTDOWN_THRESHOLD_S = 10;

function updatePhaseBar(remaining) {
  const bar = document.getElementById("phase-bar");
  if (!bar) return;
  const total = parseFloat(bar.dataset.totalSeconds);
  if (!total) return;
  if (!bar._phases) bar._phases = JSON.parse(bar.dataset.phases);
  const phases = bar._phases;

  const elapsed = Math.max(0, Math.min(total, total - remaining));
  const fill = document.getElementById("phase-bar-fill");
  if (fill) fill.style.width = `${(elapsed / total) * 100}%`;

  const current = phases.find((p) => elapsed >= p.start_seconds && elapsed < p.end_seconds) || phases[phases.length - 1];
  const label = document.getElementById("phase-bar-label");
  if (label) label.textContent = current.name;

  const countdownEl = document.getElementById("phase-bar-countdown");
  if (!countdownEl) return;
  const isLastPhase = current === phases[phases.length - 1];
  const secondsToNext = current.end_seconds - elapsed;
  if (!isLastPhase && secondsToNext > 0 && secondsToNext <= PHASE_COUNTDOWN_THRESHOLD_S) {
    countdownEl.style.display = "flex";
    countdownEl.style.width = `${(current.end_seconds / total) * 100}%`;
    countdownEl.textContent = Math.ceil(secondsToNext);
  } else {
    countdownEl.style.display = "none";
  }
}

// Main match clock. Auto-advances to the referees' decision when it hits zero, unless a KO
// countdown was blocking at page-load time - if one resolves while this page is open, the
// resulting DOM patch (see applyFreshHtml) re-renders this element fresh with an up-to-date
// "blocking" flag, so a static read here is enough.
function tickClock() {
  const el = document.getElementById("clock");
  if (!el) return;
  const running = el.dataset.running === "1";
  if (!running) return;

  const remainingAtStart = parseInt(el.dataset.remaining, 10);
  const getRemaining = makeRemainingClock(el, remainingAtStart);
  const monotonicFloor = makeMonotonicFloor();
  const blocking = el.dataset.blocking === "1";
  const timeExpireForm = document.getElementById("time-expire-form");
  let submitted = false;

  const render = () => {
    const remaining = getRemaining();
    const flooredRemaining = monotonicFloor(remaining);
    const m = Math.floor(flooredRemaining / 60).toString().padStart(2, "0");
    const s = (flooredRemaining % 60).toString().padStart(2, "0");
    el.textContent = `${m}:${s}`;
    updatePhaseBar(flooredRemaining);

    if (flooredRemaining <= 0 && !blocking && !submitted && timeExpireForm) {
      submitted = true;
      timeExpireForm.requestSubmit ? timeExpireForm.requestSubmit() : timeExpireForm.submit();
    }
    return remaining;
  };
  _tickTimers.push(scheduleSecondTicks(render));
}

// The queue view's "On now" tile shows the match clock too, in smaller print - just a
// read-only preview (no time-expire auto-submit like tickClock's - that's the live view's
// job), so it doesn't look frozen while a referee is sitting on the queue view.
function tickQueueClock() {
  const el = document.getElementById("queue-clock");
  if (!el) return;
  const remainingAtStart = parseInt(el.dataset.remaining, 10);
  if (Number.isNaN(remainingAtStart)) return;
  if (el.dataset.running !== "1") return;

  const getRemaining = makeRemainingClock(el, remainingAtStart);
  const monotonicFloor = makeMonotonicFloor();
  const render = () => {
    const remaining = getRemaining();
    const floored = monotonicFloor(remaining);
    const m = Math.floor(floored / 60).toString().padStart(2, "0");
    const s = (floored % 60).toString().padStart(2, "0");
    el.textContent = `${m}:${s}`;
    return remaining;
  };
  _tickTimers.push(scheduleSecondTicks(render));
}

// KO countdown - one shared match-level clock, driven off match-elapsed-time server-side (see
// match_state.py). It only ticks client-side while the match is actually running; if the match
// is paused, the server-computed remaining value is already frozen, so there's nothing to tick -
// any pause/resume patches this page (see applyFreshHtml), which re-renders a fresh value.
// Every "Counting" button shows the same value, so all .countdown-suffix elements just get
// updated together each tick, and it auto-resolves (submits the hidden form) at zero.
function tickCountdown() {
  const el = document.getElementById("countdown-clock");
  if (!el) return;
  let remaining = parseInt(el.dataset.remaining, 10);
  if (Number.isNaN(remaining)) return; // no countdown active right now
  if (el.dataset.running !== "1") return; // match is paused - stay frozen until the next patch

  const resolveForm = document.getElementById("countdown-resolve-form");
  const suffixEls = document.querySelectorAll(".countdown-suffix");
  let submitted = false;

  const interval = setInterval(() => {
    if (remaining > 0) remaining -= 1;
    suffixEls.forEach((s) => { s.textContent = remaining; });

    if (remaining <= 0 && !submitted && resolveForm) {
      submitted = true;
      clearInterval(interval);
      resolveForm.requestSubmit ? resolveForm.requestSubmit() : resolveForm.submit();
    }
  }, 1000);
  _panelTickIntervals.push(interval);
}

// Release timers run independently per robot (each .release-suffix carries its own starting
// value), also driven off match-elapsed-time server-side. They count down and hold at 0 - no
// resolve step, no disappearing, just sits at zero until the referee clicks the button again to
// reset it. Reuses the main clock's "running" flag: same reasoning as tickCountdown above -
// while paused the server-rendered value is already frozen, and any pause/resume patches the
// page fresh anyway.
function tickReleaseTimers() {
  const els = document.querySelectorAll(".release-suffix");
  if (!els.length) return;
  const clockEl = document.getElementById("clock");
  if (clockEl && clockEl.dataset.running !== "1") return;
  const interval = setInterval(() => {
    els.forEach((el) => {
      let remaining = parseInt(el.dataset.remaining, 10);
      if (remaining > 0) remaining -= 1;
      el.dataset.remaining = remaining;
      el.textContent = remaining;
    });
  }, 1000);
  _panelTickIntervals.push(interval);
}

// Pre-match "3, 2, 1, fight" beat. Counts down the seconds, shows "FIGHT!" for one more beat,
// then auto-submits to actually start the match clock.
function tickPrematch() {
  const el = document.getElementById("prematch-countdown");
  if (!el) return;
  let remaining = parseInt(el.dataset.remaining, 10);
  const form = document.getElementById("prematch-confirm-form");
  let submitted = false;

  const interval = setInterval(() => {
    remaining -= 1;
    if (remaining > 0) {
      el.textContent = remaining;
    } else if (remaining === 0) {
      el.textContent = "FIGHT!";
    } else if (!submitted && form) {
      submitted = true;
      clearInterval(interval);
      form.requestSubmit ? form.requestSubmit() : form.submit();
    }
  }, 1000);
  _tickIntervals.push(interval);
}

// The queue view's "Up next" list: click any match to load it in next (promotes it to the
// Load In tile), or drag to reorder the rest of the queue. Re-run on every DOM patch (see
// initTickers) since applyFreshHtml replaces these elements wholesale, dropping any listeners
// attached to the old ones.
function initUpNextInteractions() {
  const container = document.getElementById("up-next-list");
  if (!container) return;

  container.addEventListener("click", async (e) => {
    if (e.target.closest(".drag-handle")) return; // handle is for dragging, not loading in
    const item = e.target.closest(".up-next-item");
    const url = container.dataset.loadInUrl;
    if (!item || !url) return;
    const params = { match_id: item.dataset.matchId };
    if (container.dataset.partition) params.partition = container.dataset.partition;
    try {
      const resp = await fetch(url, {
        method: "POST",
        body: new URLSearchParams(params),
        credentials: "same-origin",
      });
      applyFetchResult(resp, await resp.text());
    } catch {
      location.reload();
    }
  });

  async function submitReorder() {
    const url = container.dataset.reorderUrl;
    if (!url) return;
    const params = new URLSearchParams();
    container.querySelectorAll(".up-next-item").forEach((el) => params.append("match_id", el.dataset.matchId));
    if (container.dataset.partition) params.append("partition", container.dataset.partition);
    try {
      const resp = await fetch(url, { method: "POST", body: params, credentials: "same-origin" });
      applyFetchResult(resp, await resp.text());
    } catch {
      location.reload();
    }
  }

  let dragEl = null;
  container.querySelectorAll(".up-next-item").forEach((item) => {
    item.addEventListener("dragstart", () => {
      dragEl = item;
      item.classList.add("dragging");
    });
    item.addEventListener("dragend", async () => {
      item.classList.remove("dragging");
      dragEl = null;
      await submitReorder();
    });
  });

  container.addEventListener("dragover", (e) => {
    e.preventDefault();
    if (!dragEl) return;
    const after = getDragAfterElement(container, e.clientY);
    if (after == null) {
      container.appendChild(dragEl);
    } else {
      container.insertBefore(dragEl, after);
    }
  });

  // The HTML5 drag-and-drop above never fires from touch input at all - on a phone, dragging a
  // `draggable` element just pans the page instead of reordering anything. A dedicated small
  // handle (rather than the whole row) keeps that touch-drag gesture from swallowing normal
  // list scrolling everywhere else, and from fighting the row's own tap-to-load-in click.
  let touchDragEl = null;
  container.querySelectorAll(".drag-handle").forEach((handle) => {
    const item = handle.closest(".up-next-item");
    handle.addEventListener(
      "touchstart",
      (e) => {
        touchDragEl = item;
        item.classList.add("dragging");
        e.preventDefault();
      },
      { passive: false }
    );
  });

  container.addEventListener(
    "touchmove",
    (e) => {
      if (!touchDragEl) return;
      e.preventDefault();
      const touch = e.touches[0];
      const after = getDragAfterElement(container, touch.clientY);
      if (after == null) {
        container.appendChild(touchDragEl);
      } else {
        container.insertBefore(touchDragEl, after);
      }
    },
    { passive: false }
  );

  container.addEventListener("touchend", async () => {
    if (!touchDragEl) return;
    touchDragEl.classList.remove("dragging");
    touchDragEl = null;
    await submitReorder();
  });
}

function getDragAfterElement(container, y) {
  const items = [...container.querySelectorAll(".up-next-item:not(.dragging)")];
  return items.reduce(
    (closest, child) => {
      const box = child.getBoundingClientRect();
      const offset = y - box.top - box.height / 2;
      if (offset < 0 && offset > closest.offset) {
        return { offset, element: child };
      }
      return closest;
    },
    { offset: Number.NEGATIVE_INFINITY, element: null }
  ).element;
}

initTickers();
