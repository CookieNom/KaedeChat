<script lang="ts">
  import type { BotInviteReference } from '$lib/chat/bot-invites';
  import { t } from '$lib/ui/locale';
  import InviteEmbed from './InviteEmbed.svelte';
  import BotInviteEmbed from './BotInviteEmbed.svelte';

  let {
    reference,
    requireConsent
  }: { reference: string | BotInviteReference; requireConsent: boolean } = $props();
  let loaded = $state(false);
  const identity = $derived(typeof reference === 'string' ? reference : reference.applicationRef);
  const [id, domain] = $derived(identity.split('@'));
</script>

{#if requireConsent && !loaded}
  <aside class="invite-prompt">
    <strong>
      {typeof reference === 'string' ? $t('ui_guild_invitation_b70f19ee') : $t('bot_invitation')}
      <small>{typeof reference === 'string' ? id : `${id}/${reference.templateSlug}`}</small>
    </strong>
    <p>
      {typeof reference === 'string'
        ? $t('encrypted_guild_invite_preview_disclosure', { domain })
        : $t('encrypted_bot_invite_preview_disclosure', { domain })}
    </p>
    <button class="secondary-button" type="button" onclick={() => (loaded = true)}>
      {$t('load_invite_preview')}
    </button>
  </aside>
{:else if typeof reference === 'string'}
  <InviteEmbed {reference} showIcon={!requireConsent} />
{:else}
  <BotInviteEmbed {reference} showIcon={!requireConsent} />
{/if}

<style>
  .invite-prompt {
    display: grid;
    gap: 0.6rem;
    width: min(430px, 100%);
    margin-top: 10px;
    padding: 1rem;
    box-sizing: border-box;
    border: 1px solid var(--line);
    border-left: 4px solid var(--pine);
    border-radius: 14px;
    background: var(--surface-raised);
    overflow-wrap: anywhere;
  }

  strong {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 0.25rem 0.6rem;
  }

  small,
  p {
    color: var(--text-muted);
    font-weight: normal;
  }

  p {
    margin: 0;
    font-size: 0.875rem;
  }

  button {
    justify-self: start;
    min-height: 2.75rem;
  }
</style>
