<script lang="ts">
  import type { PresencePreference } from '$lib/stores/presence.svelte';

  let { status }: { status: PresencePreference } = $props();
</script>

<i class={`presence-symbol presence-${status}`} aria-hidden="true"></i>

<style>
  .presence-symbol {
    position: relative;
    display: inline-block;
    width: 12px;
    height: 12px;
    flex: 0 0 auto;
    border-radius: 50%;
    background: #747f8d;
  }

  .presence-online {
    background: #3ba55d;
  }

  .presence-idle {
    background: #f0a61b;
  }

  .presence-idle::after {
    position: absolute;
    top: -2px;
    left: -2px;
    width: 9px;
    height: 9px;
    border-radius: 50%;
    background: var(--presence-cutout, var(--surface-raised));
    content: '';
  }

  .presence-dnd {
    background: #ed4245;
  }

  .presence-dnd::after {
    position: absolute;
    top: 4.75px;
    left: 2.5px;
    width: 7px;
    height: 2.5px;
    border-radius: 2px;
    background: var(--presence-cutout, var(--surface-raised));
    content: '';
  }

  .presence-invisible {
    box-shadow: inset 0 0 0 2.75px #747f8d;
    background: transparent;
  }
</style>
