<script>
  import { afterUpdate } from "svelte";
  import { cfg, env, build, progress, phase, lines, t, send, set, setList } from "./bridge.js";
  import { outputFiles, target, base } from "./files.js";

  let log;
  let follow = true;
  $: files = outputFiles($cfg, $env, $t);
  $: running = $build.state === "running" || $build.state === "stopping";
  $: isExe = /\.exe$/i.test($build.out || "") && $cfg.mode !== "setup";
  $: missing = missingLibs($build.error);

  function missingLibs(error) {
    const m = /unresolvable imports[^:]*: ([^;]+)/.exec(error || "");
    return m ? [...new Set(m[1].split(",").map((n) => n.trim().split(".")[0]).filter(Boolean))] : [];
  }
  function skipMissing() {
    setList("skip_libs", [...new Set([...$cfg.skip_libs, ...missing])]);
    send({ type: "start" });
  }
  function download() {
    set("autodownload", true);
    send({ type: "start" });
  }
  afterUpdate(() => { if (log && follow) log.scrollTop = log.scrollHeight; });
</script>

<section class="output" aria-live="polite">
  {#if !$cfg.main}
    <p class="muted">{$t("no_main")}</p>
  {:else if running}
    <h2>{$build.state === "stopping" ? $t("stopping") : $t("building", { name: target($cfg) })}</h2>
    <progress max="1" value={$progress} aria-label={$t("progress")}></progress>
    <p>{$phase}</p>
  {:else if $build.state === "failed"}
    <h2 class="bad">{$t("failed")}</h2>
    {#if missing.length}
      <p>{$t("missing", { names: missing.join(", ") })}</p>
      <div class="buttons">
        <button on:click={download}>{$t("download")}</button>
        <button on:click={skipMissing}>{$t("skip_missing")}</button>
      </div>
    {:else}
      <pre>{$build.error}</pre>
    {/if}
  {:else}
    {#if $build.state === "done"}
      <h2 class="ok">{$t("done")}</h2>
      <p class="selectable">{$build.out}</p>
      <div class="buttons">
        <button on:click={() => send({ type: "open_output" })}>{$t("open_folder")}</button>
        {#if isExe}<button on:click={() => send({ type: "run_output" })}>{$t("run")}</button>{/if}
      </div>
      {#if $cfg.mode === "dir"}
        <p class="muted">{$t("keep_together", { name: base($build.out) })}</p>
      {/if}
    {:else}
      <h2>{$t("contents")}</h2>
      <p class="muted selectable">{$env.out_dir}</p>
    {/if}
    <table>
      {#each files as [name, note] (name)}
        <tr><td>{name}</td><td>{note}</td></tr>
      {/each}
    </table>
  {/if}

  {#if $lines.length}
    <details class="log">
      <summary>{$t("log")}</summary>
      <div class="log-lines" bind:this={log}
        on:scroll={() => (follow = log.scrollHeight - log.scrollTop - log.clientHeight < 8)}>
        {#each $lines as l (l.id)}<div class={l.level}>{l.text}</div>{/each}
      </div>
    </details>
  {/if}
</section>
