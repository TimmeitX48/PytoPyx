<script>
  import { cfg, t, setList } from "./bridge.js";
  import { base } from "./files.js";
  export let key;
  export let skip = null;
  $: items = ($cfg[key] || []).filter((p) => p !== skip);
</script>

{#if items.length}
  <ul class="paths">
    {#each items as path (path)}
      <li title={path}>
        <span>{path}</span>
        <button aria-label={`${$t("remove")} ${base(path)}`}
          on:click={() => setList(key, $cfg[key].filter((p) => p !== path))}>{$t("remove")}</button>
      </li>
    {/each}
  </ul>
{/if}
