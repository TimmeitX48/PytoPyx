<script>
  import { cfg, t, set, setList, browse } from "./bridge.js";
  export let key;
  export let label;
  export let placeholder = "";
  export let pick = false;
  export let list = false;
  export let readonly = false;
  export let type = "text";
  export let min = undefined;
  export let max = undefined;

  let focused = false;
  let text = "";
  $: value = list ? ($cfg[key] || []).join(", ") : $cfg[key] ?? "";
  // Never overwrite what is being typed with an echo of an older state.
  $: if (!focused) text = String(value);

  function commit() {
    focused = false;
    if (text === String(value)) return;
    if (list) setList(key, text.split(",").map((t) => t.trim()).filter(Boolean));
    else set(key, text);
  }
</script>

<div class="field">
  <label for={key}>{label}</label>
  <div class="field-row">
    {#if type === "number"}
      <input id={key} type="number" {min} {max} {placeholder} bind:value={text}
        on:focus={() => (focused = true)} on:blur={commit} on:keydown={(e) => e.key === "Enter" && e.target.blur()} />
    {:else}
      <input id={key} type="text" {placeholder} {readonly} spellcheck="false" bind:value={text}
        on:focus={() => (focused = true)} on:blur={commit} on:keydown={(e) => e.key === "Enter" && e.target.blur()} />
    {/if}
    {#if pick}<button on:click={() => browse(key, label)}>{$t("browse")}</button>{/if}
    <slot />
  </div>
</div>
