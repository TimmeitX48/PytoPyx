<script>
  import { cfg, set } from "./bridge.js";
  export let key;
  export let label;
  export let hint = "";
  export let invert = false;
</script>

<label class="check">
  <input type="checkbox" checked={invert ? !$cfg[key] : !!$cfg[key]}
    on:change={(e) => set(key, invert ? !e.target.checked : e.target.checked)} />
  <span>{label}{#if hint}<small>{hint}</small>{/if}</span>
</label>
