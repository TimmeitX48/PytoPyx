<script>
  import { t } from "./bridge.js";

  export let report;

  const state = (f, t) => t("speed_" + f.state) + (f.when.length ? " (" + f.when.map(
    (w) => w.name + ": " + w.kinds.map((k) => t("kind_" + k)).join(t("speed_or"))).join(", ") + ")" : "");
</script>

{#if report.functions.length}
  <div class="speed">
    <h3>{$t("speed")}</h3>
    {#each report.functions as f (f.line + f.name)}
      {#if f.state !== "c" && (f.slow.length || f.note)}
        <details>
          <summary>{f.name || $t("speed_module")} <span class="muted">{state(f, $t)}</span></summary>
          {#if f.note}
            <p class="muted">{$t("speed_module_hint")}</p>
          {:else}
            {#each f.slow as s (s.line)}
              <div class="slow"><span class="muted">{s.line}</span><code>{s.text}</code><small>{$t("why_" + s.why, { name: s.name })}</small></div>
            {/each}
          {/if}
        </details>
      {:else}
        <p>{f.name} <span class="muted">{state(f, $t)}</span></p>
      {/if}
    {/each}
    {#if report.others}<p class="muted">{$t("speed_others", { count: report.others })}</p>{/if}
  </div>
{/if}
