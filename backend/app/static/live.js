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

(function tickClock() {
  const el = document.getElementById("clock");
  if (!el) return;
  let remaining = parseInt(el.dataset.remaining, 10);
  const running = el.dataset.running === "1";
  if (!running) return;

  let countdownRemaining = el.dataset.countdownRemaining === "" ? null : parseInt(el.dataset.countdownRemaining, 10);
  const timeExpireForm = document.getElementById("time-expire-form");
  let submitted = false;

  const interval = setInterval(() => {
    if (remaining > 0) remaining -= 1;
    const m = Math.floor(remaining / 60).toString().padStart(2, "0");
    const s = (remaining % 60).toString().padStart(2, "0");
    el.textContent = `${m}:${s}`;

    if (countdownRemaining !== null) {
      countdownRemaining -= 1;
      if (countdownRemaining <= 0) countdownRemaining = null; // KO/double-KO countdown window has cleared
    }

    // main clock hit zero with no KO countdown in the way - move straight to the judges'
    // decision instead of making the judge click a "time's up" button
    if (remaining <= 0 && countdownRemaining === null && !submitted && timeExpireForm) {
      submitted = true;
      clearInterval(interval);
      timeExpireForm.submit();
    }
  }, 1000);
})();
