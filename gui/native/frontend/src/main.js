import "./style.css";
import App from "./App.svelte";
import { send } from "./bridge.js";

async function start() {
  // In a plain browser (npm run dev) there is no native window to talk to.
  if (import.meta.env.DEV && !window.ipc) await import("./dev.js");
  new App({ target: document.getElementById("app") });
  send({ type: "ready" });
}

start();
