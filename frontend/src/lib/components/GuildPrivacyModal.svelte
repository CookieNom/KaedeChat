<script lang="ts">
  import { resolve } from '$app/paths';
  import { userErrorMessage } from '$lib/api/client';
  import { entityKey } from '$lib/chat/refs';
  import type { Guild } from '$lib/chat/types';
  import { guildPrivacy } from '$lib/stores/guild-privacy.svelte';
  import { dismissOnBackdrop } from '$lib/ui/dismiss-on-backdrop';
  import { t } from '$lib/ui/locale';
  import { tick } from 'svelte';
  import Icon from './Icon.svelte';

  let {
    guild = null,
    onClose
  }: {
    guild: Guild | null;
    onClose: () => void;
  } = $props();

  let dialog = $state<HTMLDialogElement | null>(null);
  let saving = $state(false);
  let updatingGlobal = $state(false);
  let error = $state('');
  let notice = $state('');
  let loadSequence = 0;

  const allowDirectMessages = $derived(guild ? guildPrivacy.allowsDirectMessages(guild) : true);
  const globalDmPrivacy = $derived(guildPrivacy.dmPrivacy);
  const busy = $derived(saving || updatingGlobal);

  $effect(() => {
    const activeGuild = guild;
    if (!activeGuild) {
      if (dialog?.open) dialog.close();
      return;
    }
    error = '';
    notice = '';
    const key = entityKey(activeGuild);
    const sequence = ++loadSequence;
    const controller = new AbortController();
    void tick().then(() => {
      if (dialog && !dialog.open) dialog.showModal();
    });
    void guildPrivacy.fetchGuildPrivacy(activeGuild, controller.signal).catch((caught) => {
      if (controller.signal.aborted || sequence !== loadSequence) return;
      if (!guild || entityKey(guild) !== key) return;
      error = userErrorMessage(caught, $t('guild_privacy_load_failed'));
    });
    return () => {
      controller.abort();
    };
  });

  async function toggleAllowDirectMessages(nextValue: boolean): Promise<void> {
    if (!guild || busy) return;
    const targetKey = entityKey(guild);
    saving = true;
    error = '';
    notice = '';
    try {
      await guildPrivacy.updateGuildPrivacy(guild, nextValue);
    } catch (caught) {
      if (!guild || entityKey(guild) !== targetKey) return;
      error = userErrorMessage(caught, $t('guild_privacy_save_failed'));
    } finally {
      saving = false;
    }
  }

  async function switchGlobalToSharedGuild(): Promise<void> {
    if (busy) return;
    updatingGlobal = true;
    error = '';
    notice = '';
    try {
      await guildPrivacy.updateGlobalDmPrivacy('shared_guild');
      notice = $t('guild_privacy_global_updated_notice');
    } catch (caught) {
      error = userErrorMessage(caught, $t('guild_privacy_save_failed'));
    } finally {
      updatingGlobal = false;
    }
  }
</script>

<dialog
  {@attach dismissOnBackdrop}
  bind:this={dialog}
  class="guild-modal-dialog"
  aria-labelledby="guild-privacy-modal-title"
  onclose={() => {
    if (!busy) onClose();
  }}
  oncancel={(event) => {
    if (busy) event.preventDefault();
  }}
>
  {#if guild}
    <div class="guild-modal-shell">
      <header class="guild-modal-header">
        <div>
          <p class="guild-modal-eyebrow">{guild.name}</p>
          <h2 id="guild-privacy-modal-title">
            {$t('guild_privacy_modal_title', { name: guild.name })}
          </h2>
        </div>
        <button
          type="button"
          class="icon-button"
          disabled={busy}
          aria-label={$t('ui_close_7d9eb7ac')}
          onclick={() => dialog?.close()}
        >
          <Icon name="x" size={18} />
        </button>
      </header>

      {#if error}
        <div class="notice-banner error-banner" role="alert">{error}</div>
      {/if}
      {#if notice}
        <div class="notice-banner info-banner" role="status">{notice}</div>
      {/if}

      <div class="guild-modal-body">
        <div class="toggle-list">
          <label class="toggle-row">
            <span>
              <strong>{$t('ui_direct_messages_95e66705')}</strong>
              <small>{$t('guild_privacy_dm_description')}</small>
            </span>
            <input
              type="checkbox"
              checked={allowDirectMessages}
              disabled={busy}
              onchange={(event) => void toggleAllowDirectMessages(event.currentTarget.checked)}
            />
          </label>
        </div>

        {#if globalDmPrivacy === 'friends'}
          <div class="global-dm-awareness" role="region" aria-label={$t('ui_privacy_54a57c31')}>
            <div class="global-dm-copy">
              <strong>{$t('guild_privacy_global_friends_heading')}</strong>
              <p>{$t('guild_privacy_global_friends_notice')}</p>
            </div>
            <button
              type="button"
              class="secondary-button"
              disabled={busy}
              onclick={() => void switchGlobalToSharedGuild()}
            >
              {updatingGlobal
                ? $t('ui_updating_dfe40efe')
                : $t('guild_privacy_switch_to_shared_guild_action')}
            </button>
          </div>
        {:else if globalDmPrivacy === 'everyone'}
          <div class="global-dm-awareness" role="region" aria-label={$t('ui_privacy_54a57c31')}>
            <div class="global-dm-copy">
              <strong>{$t('guild_privacy_global_everyone_heading')}</strong>
              <p>{$t('guild_privacy_global_everyone_notice')}</p>
            </div>
            <button
              type="button"
              class="secondary-button"
              disabled={busy}
              onclick={() => void switchGlobalToSharedGuild()}
            >
              {updatingGlobal
                ? $t('ui_updating_dfe40efe')
                : $t('guild_privacy_limit_to_shared_guild_action')}
            </button>
          </div>
        {/if}

        <p class="guild-privacy-footnote">
          {$t('guild_privacy_default_hint')}
          <a href={resolve('settings#privacy')} onclick={() => dialog?.close()}>
            {$t('ui_user_settings_818ed0c8')}
          </a>.
        </p>
      </div>

      <footer class="guild-modal-footer">
        {#if busy}
          <span class="guild-modal-saving" role="status">{$t('ui_updating_dfe40efe')}</span>
        {/if}
        <button
          type="button"
          class="primary-button"
          disabled={busy}
          onclick={() => dialog?.close()}
        >
          {$t('ui_done_11a6767d')}
        </button>
      </footer>
    </div>
  {/if}
</dialog>

<style>
  .guild-modal-dialog {
    width: min(470px, calc(100% - 24px));
    max-height: calc(100dvh - 32px);
    margin: auto;
    padding: 0;
    border: 1px solid var(--line);
    border-radius: 20px;
    background: var(--surface);
    color: var(--text);
    box-shadow: var(--shadow-lg);
    overflow: hidden;
  }

  .guild-modal-dialog::backdrop {
    background: rgb(0 0 0 / 62%);
  }

  .guild-modal-shell {
    display: flex;
    flex-direction: column;
    max-height: calc(100dvh - 32px);
  }

  .guild-modal-header {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 12px;
    padding: clamp(16px, 3.5vw, 22px) clamp(16px, 4vw, 24px) 14px;
    border-bottom: 1px solid var(--line-soft);
  }

  .guild-modal-header h2 {
    margin: 2px 0 0;
    font-size: 1.15rem;
    line-height: 1.3;
  }

  .guild-modal-eyebrow {
    margin: 0;
    color: var(--text-muted);
    font-size: var(--text-xs);
    font-weight: var(--weight-semibold);
    text-transform: uppercase;
    letter-spacing: 0.04em;
  }

  .guild-modal-shell > .notice-banner {
    margin: 12px clamp(16px, 4vw, 24px) 0;
  }

  .guild-modal-body {
    display: grid;
    gap: 16px;
    padding: 16px clamp(16px, 4vw, 24px);
    overflow-y: auto;
  }

  .global-dm-awareness {
    display: grid;
    gap: 12px;
    padding: 14px;
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    background: var(--surface-hover);
  }

  .global-dm-copy {
    display: grid;
    gap: 4px;
  }

  .global-dm-copy strong {
    font-size: var(--text-label);
    line-height: 1.35;
  }

  .global-dm-copy p {
    margin: 0;
    color: var(--text-muted);
    font-size: var(--text-sm);
    line-height: 1.45;
  }

  .global-dm-awareness button {
    justify-self: start;
  }

  .guild-privacy-footnote {
    margin: 0;
    color: var(--text-muted);
    font-size: var(--text-sm);
    line-height: 1.45;
  }

  .guild-privacy-footnote a {
    color: var(--accent-text);
  }

  .guild-modal-footer {
    display: flex;
    align-items: center;
    justify-content: flex-end;
    gap: 12px;
    padding: 12px clamp(16px, 4vw, 24px) clamp(14px, 3vw, 20px);
    border-top: 1px solid var(--line-soft);
  }

  .guild-modal-saving {
    margin-right: auto;
    color: var(--text-muted);
    font-size: var(--text-sm);
  }

  @media (max-width: 460px) {
    .global-dm-awareness button {
      width: 100%;
      justify-self: stretch;
    }
  }
</style>
