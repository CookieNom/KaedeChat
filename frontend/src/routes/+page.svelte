<script lang="ts">
  import { loadLanding } from '$lib/branding/landing';
  import CustomLanding from '$lib/components/landing/CustomLanding.svelte';
  import DefaultLanding from '$lib/components/landing/DefaultLanding.svelte';
</script>

{#await loadLanding() then config}
  {#if config.isCustomLanding}
    <CustomLanding operatorLegalConfig={config.operatorLegalConfig} />
  {:else}
    <DefaultLanding />
  {/if}
{:catch}
  <p>Could not load server settings. Reload the page to try again.</p>
{/await}
