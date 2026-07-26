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
  setInterval(() => {
    if (remaining > 0) remaining -= 1;
    const m = Math.floor(remaining / 60).toString().padStart(2, "0");
    const s = (remaining % 60).toString().padStart(2, "0");
    el.textContent = `${m}:${s}`;
  }, 1000);
})();
