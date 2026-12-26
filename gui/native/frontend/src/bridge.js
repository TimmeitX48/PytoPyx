// The contract with the native window: Rust calls window.__ptp.*, the page
// answers with JSON messages. Python owns the state and sends all of it back
// after every change (setCfg), so nothing here has to be kept in sync by hand.
import { writable, derived, get } from "svelte/store";
import { translate } from "./texts.js";

export const cfg = writable({
  language: "ru", sources: [], main: null, data: [], add_libs: [], skip_libs: [], out: "dist", exe_name: null,
  mode: "dir", windowed: false, auto: true, autodownload: false, cache: true,
  jobs: null, prefer: "gcc", compiler: null, pack_assets: false,
  assets_mode: "serve", vpk_key: "", vpk_level: 9,
  vpk_no_hidden: false, setup_iss: null, exact: false, system_python: false, full_python: false,
});
export const env = writable({ version: "", python: "312", compilers: [], scanning: true, out_dir: "" });
export const build = writable({ state: "idle" });
export const progress = writable(0);
export const phase = writable("");
export const lines = writable([]);
export const command = writable("");
export const askClose = writable(false);

const CMD_PREFIX = "\u001ePTPCMD\u001e";
const MAX_LINES = 2000;
let lineId = 0;

export function send(message) {
  if (window.ipc) window.ipc.postMessage(JSON.stringify(message));
}

export function set(key, value) {
  cfg.update((c) => ({ ...c, [key]: value }));
  send({ type: "set_field", key, value });
}

export function setList(key, paths) {
  cfg.update((c) => ({ ...c, [key]: paths }));
  send({ type: "set_list", key, paths });
}

// $t("key", { name: value }) is the text in the chosen language.
export const t = derived(cfg, ($cfg) => (key, values) => translate($cfg.language, key, values));

// title is the caption of the file dialog.
export const browse = (key, title) => send({ type: "browse", key, title });
export const quit = () => send({ type: "close" });

window.__ptp = {
  line(text, level) {
    text = String(text ?? "");
    if (text.startsWith(CMD_PREFIX)) return command.set(text.slice(CMD_PREFIX.length));
    lines.update((all) => [...all, { id: ++lineId, text, level }].slice(-MAX_LINES));
  },
  progress: (fraction) => progress.set(Math.max(0, Math.min(1, Number(fraction) || 0))),
  status: (text) => phase.set(String(text || "")),
  setCfg({ _env, _build, ...settings }) {
    cfg.update((c) => ({ ...c, ...settings }));
    if (_env) env.set(_env);
    if (_build) build.set(_build);
  },
  // The close button of the window.
  systemClose() {
    if (["running", "stopping"].includes(get(build).state)) askClose.set(true);
    else quit();
  },
};
