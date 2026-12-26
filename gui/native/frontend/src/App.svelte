<script>
  import { cfg, env, build, askClose, t, send, set, browse, quit } from "./bridge.js";
  import { LANGUAGES } from "./texts.js";
  import { stem } from "./files.js";
  import Advanced from "./Advanced.svelte";
  import Check from "./Check.svelte";
  import Field from "./Field.svelte";
  import Output from "./Output.svelte";
  import Paths from "./Paths.svelte";

  const MODES = ["dir", "setup", "pyd", "pyx", "obfuscate"];
  $: obf = $cfg.mode === "obfuscate";

  $: document.documentElement.lang = $cfg.language;
  $: exe = $cfg.mode === "dir" || $cfg.mode === "setup";
  $: running = $build.state === "running" || $build.state === "stopping";
  $: noCompiler = !obf && $cfg.mode !== "pyx" && !$env.scanning && !$env.compilers.length && !$cfg.compiler;
  $: compiler = $cfg.compiler || $env.compilers[0]?.path;

  function start() {
    // Commit the field being edited before the build reads the settings.
    document.activeElement?.blur?.();
    send({ type: running ? "stop" : "start" });
  }
  function onKey(e) {
    if (e.key === "Escape") askClose.set(false);
    if (e.key === "F5") {
      e.preventDefault();
      if ($cfg.main && !running && !noCompiler) start();
    }
  }
</script>

<svelte:window on:keydown={onKey} on:contextmenu|preventDefault />

<main>
  <section class="settings" inert={running || undefined}>
    <Field key="main" pick label={$t(obf ? "obf_source" : "main")} placeholder={$t("main_empty")} readonly>
      {#if obf}<button on:click={() => browse("sources_dir", $t("obf_source"))}>{$t("add_folder")}</button>{/if}
    </Field>

    <fieldset>
      <legend>{$t("mode")}</legend>
      {#each MODES as value}
        <label>
          <input type="radio" name="mode" {value} checked={$cfg.mode === value} on:change={() => set("mode", value)} />
          {$t("mode_" + value)}
        </label>
      {/each}
    </fieldset>

    {#if exe}
      <Field key="exe_name" label={$t("exe_name")} placeholder={stem($cfg.main)} />
    {/if}
    <Field key="out" pick label={$t("out")} placeholder="dist" />

    {#if exe}
      <div class="field">
        <span class="label">{$t("data")}</span>
        <Paths key="data" />
        <div class="buttons">
          <button on:click={() => browse("data_files", $t("data"))}>{$t("add_files")}</button>
          <button on:click={() => browse("data_dir", $t("data"))}>{$t("add_folder")}</button>
        </div>
      </div>
      <Check key="windowed" invert label={$t("console")} />
    {/if}

    {#if exe || $cfg.mode === "pyd"}
      <Check key="obfuscate" label={$t("obf_build")} hint={$t("obf_build_hint")} />
    {/if}
    {#if obf}
      <fieldset>
        <legend>{$t("obf_level")}</legend>
        {#each ["basic", "strings", "full"] as level}
          <label><input type="radio" name="level" checked={($cfg.obf_level || "basic") === level}
            on:change={() => set("obf_level", level)} /> {$t("obf_" + level)}</label>
        {/each}
      </fieldset>
      <Field key="obf_keep" label={$t("obf_keep")} placeholder="main, App, Config" />
      <Check key="obf_public" label={$t("obf_public")} />
      <Check key="obf_strip" label={$t("obf_strip")} />
      <Check key="obf_check" label={$t("obf_check")} hint={$t("obf_hint")} />
    {:else}
      <Advanced />
    {/if}
  </section>

  <Output />
</main>

<footer>
  <select aria-label={$t("language")} value={$cfg.language} on:change={(e) => set("language", e.target.value)}>
    {#each LANGUAGES as [code, name]}<option value={code}>{name}</option>{/each}
  </select>
  {#if noCompiler && !running}
    <p class="bad">{$t("no_compiler")}</p>
    <button on:click={() => send({ type: "rescan" })}>{$t("rescan")}</button>
    <button on:click={() => browse("compiler", $t("compiler"))}>{$t("set_path")}</button>
    <button class="primary" on:click={() => send({ type: "get_compiler" })}>{$t("get_compiler")}</button>
  {:else}
    <p>
      {#if !obf && $cfg.mode !== "pyx"}{compiler ? $t("using_compiler", { path: compiler }) : $t("searching")}{/if}
    </p>
    {#if running}
      <button disabled={$build.state === "stopping"} on:click={start}>{$t("stop")}</button>
    {:else}
      <button class="primary" disabled={!$cfg.main} on:click={start}>{$t(obf ? "obf_start" : "start")}</button>
    {/if}
  {/if}
</footer>

{#if $askClose}
  <div class="backdrop">
    <div class="dialog" role="alertdialog" aria-modal="true" aria-labelledby="ask-close">
      <h2 id="ask-close">{$t("abort_title")}</h2>
      <p>{$t("abort_text")}</p>
      <div class="buttons">
        <button class="primary" on:click={quit}>{$t("abort")}</button>
        <!-- svelte-ignore a11y-autofocus -->
        <button autofocus on:click={() => askClose.set(false)}>{$t("cancel")}</button>
      </div>
    </div>
  </div>
{/if}
