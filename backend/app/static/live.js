// "Cancel Fight" is a two-step confirm, entirely client-side - the button itself never submits
// anything. First click reveals the real "Confirm" submit button; clicking "Cancel Fight" again
// (instead of Confirm) just hides it again - "cancels the cancellation".
function toggleCancelConfirm() {
  const btn = document.getElementById("cancel-confirm-btn");
  if (!btn) return;
  btn.style.display = btn.style.display === "none" ? "inline-block" : "none";
}

function connectLive(channel) {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws/${channel}`);
  ws.onmessage = () => {
    // simplest-robust approach for the v1 demo: any live update just reloads the page.
    location.reload();
  };
  ws.onclose = () => {
    setTimeout(() => connectLive(channel), 2000);
  };
}

// Main match clock. Auto-advances to the judges' decision when it hits zero, unless a KO
// countdown was blocking at page-load time - if one resolves while this page is open, that
// happens via a full page reload (the KO countdown's own form submit below), which re-renders
// this element fresh with an up-to-date "blocking" flag, so a static read here is enough.
(function tickClock() {
  const el = document.getElementById("clock");
  if (!el) return;
  let remaining = parseInt(el.dataset.remaining, 10);
  const running = el.dataset.running === "1";
  if (!running) return;

  const blocking = el.dataset.blocking === "1";
  const timeExpireForm = document.getElementById("time-expire-form");
  let submitted = false;

  const interval = setInterval(() => {
    if (remaining > 0) remaining -= 1;
    const m = Math.floor(remaining / 60).toString().padStart(2, "0");
    const s = (remaining % 60).toString().padStart(2, "0");
    el.textContent = `${m}:${s}`;

    if (remaining <= 0 && !blocking && !submitted && timeExpireForm) {
      submitted = true;
      clearInterval(interval);
      timeExpireForm.submit();
    }
  }, 1000);
})();

// KO countdown - one shared match-level clock, driven off match-elapsed-time server-side (see
// match_state.py). It only ticks client-side while the match is actually running; if the match
// is paused, the server-computed remaining value is already frozen, so there's nothing to tick -
// any pause/resume flips this page via a full reload anyway (see connectLive), which re-renders
// a fresh value. Every "Counting" button shows the same value, so all .countdown-suffix elements
// just get updated together each tick, and it auto-resolves (submits the hidden form) at zero.
(function tickCountdown() {
  const el = document.getElementById("countdown-clock");
  if (!el) return;
  let remaining = parseInt(el.dataset.remaining, 10);
  if (Number.isNaN(remaining)) return; // no countdown active right now
  if (el.dataset.running !== "1") return; // match is paused - stay frozen until reload

  const resolveForm = document.getElementById("countdown-resolve-form");
  const suffixEls = document.querySelectorAll(".countdown-suffix");
  let submitted = false;

  const interval = setInterval(() => {
    if (remaining > 0) remaining -= 1;
    suffixEls.forEach((s) => { s.textContent = remaining; });

    if (remaining <= 0 && !submitted && resolveForm) {
      submitted = true;
      clearInterval(interval);
      resolveForm.submit();
    }
  }, 1000);
})();

// Release timers run independently per robot (each .release-suffix carries its own starting
// value), also driven off match-elapsed-time server-side. They count down and hold at 0 - no
// resolve step, no disappearing, just sits at zero until the judge clicks the button again to
// reset it. Reuses the main clock's "running" flag: same reasoning as tickCountdown above -
// while paused the server-rendered value is already frozen, and any pause/resume reloads the
// page fresh anyway.
(function tickReleaseTimers() {
  const els = document.querySelectorAll(".release-suffix");
  if (!els.length) return;
  const clockEl = document.getElementById("clock");
  if (clockEl && clockEl.dataset.running !== "1") return;
  setInterval(() => {
    els.forEach((el) => {
      let remaining = parseInt(el.dataset.remaining, 10);
      if (remaining > 0) remaining -= 1;
      el.dataset.remaining = remaining;
      el.textContent = remaining;
    });
  }, 1000);
})();

// Pre-match "3, 2, 1, fight" beat. Counts down the seconds, shows "FIGHT!" for one more beat,
// then auto-submits to actually start the match clock.
(function tickPrematch() {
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
      form.submit();
    }
  }, 1000);
})();
