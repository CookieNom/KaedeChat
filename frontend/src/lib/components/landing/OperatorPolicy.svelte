<script lang="ts">
  import type { Snippet } from 'svelte';
  import LegalPage from './LegalPage.svelte';
  import UnconfiguredLegalPage from './UnconfiguredLegalPage.svelte';
  import { onMount } from 'svelte';
  import { loadLanding, policyTemplate, type PolicyFields } from '$lib/branding/landing';

  let {
    title,
    policy,
    children
  }: { title: string; policy: string; children: Snippet<[PolicyFields]> } = $props();
  let operatorLegalConfig = $state<PolicyFields | null>(policyTemplate);
  let failed = $state(false);
  let ready = $state(false);
  onMount(() => {
    const controller = new AbortController();
    loadLanding(controller.signal)
      .then((config) => {
        operatorLegalConfig = config.operatorLegalConfig;
        ready = true;
      })
      .catch(() => {
        failed = true;
      });
    return () => controller.abort();
  });
</script>

{#if failed}
  <p>Could not load the server policy. Reload the page to try again.</p>
{/if}
<div hidden={!ready}>
  {#if operatorLegalConfig}
    <LegalPage {title} updated={operatorLegalConfig.effectiveDate}>
      {@render children(operatorLegalConfig)}
    </LegalPage>
  {:else}
    <UnconfiguredLegalPage {title} {policy} />
  {/if}
</div>
