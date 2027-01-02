// A stand-in for the native window, for working on the page in a browser:
// npm run dev, then http://localhost:5173/?state=ready|empty|nocc|running|done|speed|failed
const state = new URLSearchParams(location.search).get("state") || "ready";
const main = "C:\\projects\\weather\\main.py";
const gcc = { kind: "gcc", name: "MinGW-w64 gcc 16.1.0", path: "C:\\w64devkit\\bin\\gcc.exe" };
let cfg = {
  language: new URLSearchParams(location.search).get("lang") || "ru",
  sources: state === "empty" ? [] : [main],
  main: state === "empty" ? null : main,
  data: state === "empty" ? [] : ["C:\\projects\\weather\\images", "C:\\projects\\weather\\cities.json"],
  windowed: true,
  mode: state === "speed" ? "pyd" : "dir",
  _env: {
    version: "2.6.1", python: "312", scanning: false,
    compilers: state === "nocc" ? [] : [gcc],
    out_dir: "C:\\projects\\weather\\dist",
  },
  _build: {
    running: { state: "running" },
    done: { state: "done", out: "C:\\projects\\weather\\dist\\main.exe", modules: ["forecast.api", "forecast.icons", "main"] },
    speed: {
      state: "done", out: "C:\\projects\\weather\\dist\\main.pyd", modules: [],
      speed: {
        functions: [
          { name: "", line: 0, state: "python", when: [], note: "module", slow: [] },
          { name: "checksum", line: 8, state: "c", when: [{ name: "data", kinds: ["bytes"] }], note: "", slow: [] },
          { name: "mean", line: 15, state: "c", when: [{ name: "a", kinds: ["array", "floats"] }], note: "", slow: [] },
          { name: "count_primes", line: 22, state: "python", when: [], note: "", slow: [
            { line: 26, text: "while d * d <= n:", why: "int", name: "d" },
            { line: 27, text: "if n % d == 0:", why: "int", name: "n" },
          ] },
          { name: "route", line: 40, state: "partly", when: [{ name: "grid", kinds: ["array"] }], note: "", slow: [
            { line: 47, text: "f, x, y = heappop(queue)", why: "call", name: "heappop" },
          ] },
        ],
        others: 3,
      },
    },
    failed: {
      state: "failed",
      error: "auto-collection found unresolvable imports: requests; if a missing C-extension is not needed by your app, pass --skip-libs requests",
    },
  }[state] || { state: "idle" },
};

window.ipc = {
  postMessage(raw) {
    const m = JSON.parse(raw);
    const ptp = window.__ptp;
    if (m.type === "set_field") cfg = { ...cfg, [m.key]: m.value };
    if (m.type === "set_list") cfg = { ...cfg, [m.key]: m.paths };
    if (m.type === "start") cfg = { ...cfg, _build: { state: "running" } };
    if (m.type === "stop") cfg = { ...cfg, _build: { state: "idle" } };
    ptp.setCfg(cfg);
    if (m.type === "ready") {
      ptp.line("\u001ePTPCMD\u001epytopyx embed " + main + " -o C:\\projects\\weather\\dist --windowed");
      ptp.line("using [gcc] MinGW-w64 gcc 16.1.0: C:\\w64devkit\\bin\\gcc.exe", "info");
      ptp.line("PytoPyx embed: timings: graph=2.30s cythonize=1.12s compile=1.05s", "info");
      if (new URLSearchParams(location.search).has("open"))
        requestAnimationFrame(() => {
          const more = document.querySelector(".advanced");
          more.open = true;
          more.scrollIntoView();
          for (const d of document.querySelectorAll(".speed details")) d.open = true;
        });
      if (state === "running") { ptp.progress(0.46); ptp.status("Компиляция 3/11"); }
    }
  },
};
