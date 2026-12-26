<script>
  import { cfg, env, command, t, set, browse } from "./bridge.js";
  import Check from "./Check.svelte";
  import Field from "./Field.svelte";
  import Paths from "./Paths.svelte";

  $: exe = $cfg.mode === "dir" || $cfg.mode === "setup";
</script>

<details class="advanced">
  <summary>{$t("advanced")}</summary>

  {#if exe}
    <h3>{$t("dependencies")}</h3>
    <Check key="auto" label={$t("auto")} />
    <Check key="autodownload" label={$t("autodownload")} />
    <Check key="system_python" label={$t("system_python")} />
    {#if !$cfg.system_python}
      <Check key="full_python" label={$t("full_python")} />
    {/if}
    <Field key="add_libs" list label={$t("add_libs")} placeholder="openpyxl, lxml" />
    <Field key="skip_libs" list label={$t("skip_libs")} placeholder="tkinter, matplotlib" />
    <div class="field">
      <span class="label">{$t("sources")}</span>
      <Paths key="sources" skip={$cfg.main} />
      <div class="buttons">
        <button on:click={() => browse("sources", $t("sources"))}>{$t("add_files")}</button>
        <button on:click={() => browse("sources_dir", $t("sources"))}>{$t("add_folder")}</button>
      </div>
    </div>

    <h3>{$t("protection")}</h3>
    <Check key="pack_assets" label={$t("pack_assets")}
      hint={$t("pack_assets_hint")} />
    {#if $cfg.pack_assets}
      <div class="field">
        <label for="assets_mode">{$t("assets_mode")}</label>
        <select id="assets_mode" value={$cfg.assets_mode} on:change={(e) => set("assets_mode", e.target.value)}>
          <option value="serve">{$t("assets_serve")}</option>
          <option value="extract">{$t("assets_extract")}</option>
          <option value="none">{$t("assets_none")}</option>
        </select>
      </div>
      <Field key="vpk_key" label={$t("vpk_key")} placeholder={$t("vpk_key_empty")}>
        <button on:click={() => set("vpk_key", "auto")}>{$t("generate")}</button>
      </Field>
      <Field key="vpk_level" type="number" min="1" max="19" label={$t("vpk_level")} />
      <Check key="vpk_no_hidden" invert label={$t("vpk_hidden")} />
    {/if}

    {#if $cfg.mode === "setup"}
      <h3>{$t("installer")}</h3>
      <Field key="setup_iss" pick label={$t("setup_iss")} placeholder={$t("setup_iss_empty")} />
    {/if}
  {:else}
    <h3>{$t("translation")}</h3>
    <Check key="exact" label={$t("exact")}
      hint={$t("exact_hint")} />
  {/if}

  {#if $cfg.mode !== "pyx"}
    <h3>{$t("compilation")}</h3>
    <div class="field">
      <label for="compiler">{$t("compiler")}</label>
      <div class="field-row">
        <select id="compiler" value={$cfg.compiler || ""} on:change={(e) => set("compiler", e.target.value)}>
          <option value="">{$env.compilers.length ? $t("compiler_auto", { name: $env.compilers[0].name }) : $t("compiler_none")}</option>
          {#each $env.compilers as c (c.path)}<option value={c.path}>{c.name}, {c.path}</option>{/each}
          {#if $cfg.compiler && !$env.compilers.some((c) => c.path === $cfg.compiler)}
            <option value={$cfg.compiler}>{$cfg.compiler}</option>
          {/if}
        </select>
        <button on:click={() => browse("compiler", $t("compiler"))}>{$t("browse")}</button>
      </div>
    </div>
    {#if exe}
      <Field key="jobs" type="number" min="1" max="64" label={$t("jobs")} placeholder={$t("jobs_empty")} />
      <Check key="cache" label={$t("cache")} />
    {/if}
  {/if}

  {#if $cfg.main}
    <h3>{$t("command")}</h3>
    <div class="field-row">
      <code>{$command}</code>
      <button on:click={() => navigator.clipboard?.writeText($command)}>{$t("copy")}</button>
    </div>
  {/if}
</details>
