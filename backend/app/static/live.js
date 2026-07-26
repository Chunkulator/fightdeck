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

// KO countdown / release timer. The number lives inline inside the relevant button(s) - every
// button showing this countdown has the same value, so all .countdown-suffix elements just get
// updated together each tick. Only the KO countdown auto-resolves when it hits zero - the
// release timer is just a visible prompt with no resolve step.
(function tickCountdown() {
  const el = document.getElementById("countdown-clock");
  if (!el) return;
  let remaining = parseInt(el.dataset.remaining, 10);
  if (Number.isNaN(remaining)) return; // no countdown active right now

  const kind = el.dataset.kind;
  const resolveForm = document.getElementById("countdown-resolve-form");
  const suffixEls = document.querySelectorAll(".countdown-suffix");
  let submitted = false;

  const interval = setInterval(() => {
    if (remaining > 0) remaining -= 1;
    suffixEls.forEach((s) => { s.textContent = ` · ${remaining}s`; });

    if (remaining <= 0) {
      clearInterval(interval);
      if (kind === "ko_countdown" && !submitted && resolveForm) {
        submitted = true;
        resolveForm.submit();
      }
    }
  }, 1000);
})();
