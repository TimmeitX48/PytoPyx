<script>
  import { afterUpdate } from "svelte";
  import { cfg, env, build, progress, phase, lines, t, send, set, setList } from "./bridge.js";
  import Speed from "./Speed.svelte";
  import { outputFiles, target, base } from "./files.js";

  let log;
  let follow = true;
  $: files = outputFiles($cfg, $env, $t);
  $: running = $build.state === "running" || $build.state === "stopping";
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
      <h2 class="ok">{$build.unchanged ? $t("unchanged") : $t("done")}</h2>
      <p class="selectable">{$build.out}</p>
      <div class="buttons">
        {#if $cfg.mode === "dir" || $cfg.mode === "setup"}
          <button on:click={() => send({ type: "run_program" })}>{$t("run_program")}</button>
        {/if}
        <button on:click={() => send({ type: "open_output" })}>{$t("open_folder")}</button>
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
    {#if $build.state === "done" && $build.speed}
      <Speed report={$build.speed} />
    {/if}
    {#if $build.state === "done" && $build.modules?.length}
      <details>
        <summary>{$t("modules", { count: $build.modules.length })}</summary>
        <div class="log-lines">{#each $build.modules as name (name)}<div>{name}</div>{/each}</div>
      </details>
    {/if}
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
