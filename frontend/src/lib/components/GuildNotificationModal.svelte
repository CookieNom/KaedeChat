<script lang="ts">
  import { userErrorMessage } from '$lib/api/client';
  import { entityKey } from '$lib/chat/refs';
  import type { Guild } from '$lib/chat/types';
  import {
    browserNotifications,
    GUILD_MUTE_DURATION_MINUTES,
    muteDurationExpiresAt,
    type GuildMuteDurationMinutes,
    type GuildNotificationLevel,
    type GuildNotificationSettingsUpdate
  } from '$lib/notifications/browser.svelte';
  import { dismissOnBackdrop } from '$lib/ui/dismiss-on-backdrop';
  import { activeLocale, t } from '$lib/ui/locale';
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
  let error = $state('');
  let selectedDuration = $state<GuildMuteDurationMinutes>(null);
  let loadSequence = 0;

  const settings = $derived(guild ? browserNotifications.guildSettingsFor(guild) : null);
  const isMuted = $derived(guild ? browserNotifications.isGuildMuted(guild) : false);
  const mobilePushUnavailable = $derived(
    Boolean(!settings || isMuted || settings.level === 'none')
  );

  function formatMuteUntil(iso: string | null): string {
    if (!iso) return '';
    const parsed = new Date(iso);
    if (!Number.isFinite(parsed.getTime())) return '';
    return parsed.toLocaleString($activeLocale, {
      month: 'short',
      day: 'numeric',
      hour: 'numeric',
      minute: '2-digit'
    });
  }

  function durationLabel(minutes: GuildMuteDurationMinutes): string {
    switch (minutes) {
      case 15:
        return $t('guild_mute_duration_15m');
      case 60:
        return $t('guild_mute_duration_1h');
      case 180:
        return $t('guild_mute_duration_3h');
      case 480:
        return $t('guild_mute_duration_8h');
      case 1440:
        return $t('guild_mute_duration_24h');
      case null:
        return $t('guild_mute_duration_indefinite');
    }
  }

  $effect(() => {
    const activeGuild = guild;
    if (!activeGuild) {
      if (dialog?.open) dialog.close();
      return;
    }
    error = '';
    selectedDuration = null;
    const key = entityKey(activeGuild);
    const sequence = ++loadSequence;
    const controller = new AbortController();
    void tick().then(() => {
      if (dialog && !dialog.open) dialog.showModal();
    });
    void browserNotifications.fetchGuildSettings(activeGuild, controller.signal).catch((caught) => {
      if (controller.signal.aborted || sequence !== loadSequence) return;
      if (!guild || entityKey(guild) !== key) return;
      error = userErrorMessage(caught, $t('guild_notification_load_failed'));
    });
    return () => {
      controller.abort();
    };
  });

  async function applyPatch(patch: GuildNotificationSettingsUpdate): Promise<void> {
    if (!guild || saving) return;
    const targetKey = entityKey(guild);
    saving = true;
    error = '';
    try {
      await browserNotifications.updateGuildSettings(guild, patch);
    } catch (caught) {
      if (!guild || entityKey(guild) !== targetKey) return;
      error = userErrorMessage(caught, $t('guild_notification_save_failed'));
    } finally {
      saving = false;
    }
  }

  function toggleMute(nextMuted: boolean): void {
    if (!nextMuted) {
      selectedDuration = null;
      void applyPatch({ muted: false, mute_expires_at: null });
      return;
    }
    const expiresAt = muteDurationExpiresAt(selectedDuration);
    void applyPatch({ muted: true, mute_expires_at: expiresAt });
  }

  function selectMuteDuration(minutes: GuildMuteDurationMinutes): void {
    selectedDuration = minutes;
    const expiresAt = muteDurationExpiresAt(minutes);
    void applyPatch({ muted: true, mute_expires_at: expiresAt });
  }

  function selectLevel(level: GuildNotificationLevel): void {
    if (!settings || settings.level === level) return;
    void applyPatch({ level });
  }
</script>

<dialog
  {@attach dismissOnBackdrop}
  bind:this={dialog}
  class="guild-modal-dialog"
  aria-labelledby="guild-notification-modal-title"
  onclose={() => {
    if (!saving) onClose();
  }}
  oncancel={(event) => {
    if (saving) event.preventDefault();
  }}
>
  {#if guild && settings}
    {@const mutedUntilText = formatMuteUntil(settings.mute_expires_at)}
    <div class="guild-modal-shell">
      <header class="guild-modal-header">
        <div>
          <p class="guild-modal-eyebrow">{guild.name}</p>
          <h2 id="guild-notification-modal-title">
            {$t('guild_notification_modal_title', { name: guild.name })}
          </h2>
        </div>
        <button
          type="button"
          class="icon-button"
          disabled={saving}
          aria-label={$t('ui_close_7d9eb7ac')}
          onclick={() => dialog?.close()}
        >
          <Icon name="x" size={18} />
        </button>
      </header>

      {#if error}
        <div class="notice-banner error-banner" role="alert">{error}</div>
      {/if}

      <div class="guild-modal-body">
        <section class="guild-modal-card">
          <label class="toggle-row">
            <span>
              <strong>{$t('guild_mute_named', { name: guild.name })}</strong>
              <small>{$t('guild_mute_description')}</small>
              {#if isMuted && mutedUntilText}
                <small class="mute-status-pill"
                  >{$t('guild_muted_until', { time: mutedUntilText })}</small
                >
              {/if}
            </span>
            <input
              type="checkbox"
              checked={isMuted}
              disabled={saving}
              onchange={(event) => toggleMute(event.currentTarget.checked)}
            />
          </label>

          {#if isMuted}
            <div class="mute-duration-panel">
              <span class="mute-duration-label">{$t('guild_mute_duration_label')}</span>
              <div
                class="mute-duration-grid"
                role="group"
                aria-label={$t('guild_mute_duration_label')}
              >
                {#each GUILD_MUTE_DURATION_MINUTES as minutes (minutes ?? 'indefinite')}
                  {@const activeChoice =
                    minutes === null
                      ? settings.mute_expires_at === null && selectedDuration === null
                      : selectedDuration === minutes}
                  <button
                    type="button"
                    class:selected={activeChoice}
                    class="mute-duration-chip"
                    disabled={saving}
                    aria-pressed={activeChoice}
                    onclick={() => selectMuteDuration(minutes)}
                  >
                    {durationLabel(minutes)}
                  </button>
                {/each}
              </div>
              <p class="mute-paused-notice" role="status">
                {$t('guild_notifications_paused_while_muted')}
              </p>
            </div>
          {/if}
        </section>

        <section class="guild-modal-section">
          <h3>{$t('guild_notification_level_heading')}</h3>
          <div class="toggle-list">
            <label
              class:selected={settings.level === 'all'}
              class="toggle-row notification-level-row"
            >
              <span>
                <strong>{$t('ui_all_messages_5eb8f655')}</strong>
                <small>{$t('ui_notify_you_whenever_a_message_is_sent_in_a_ch_7b46fbb3')}</small>
              </span>
              <input
                type="radio"
                name="modal-guild-notification-level"
                value="all"
                checked={settings.level === 'all'}
                disabled={saving}
                onchange={() => selectLevel('all')}
              />
            </label>
            <label
              class:selected={settings.level === 'mentions'}
              class="toggle-row notification-level-row"
            >
              <span>
                <strong>{$t('guild_only_mentions_label')}</strong>
                <small>{$t('ui_notify_you_only_when_a_message_directly_menti_902bdf7e')}</small>
              </span>
              <input
                type="radio"
                name="modal-guild-notification-level"
                value="mentions"
                checked={settings.level === 'mentions'}
                disabled={saving}
                onchange={() => selectLevel('mentions')}
              />
            </label>
            <label
              class:selected={settings.level === 'none'}
              class="toggle-row notification-level-row"
            >
              <span>
                <strong>{$t('ui_nothing_67e1bca0')}</strong>
                <small>{$t('guild_nothing_level_description')}</small>
              </span>
              <input
                type="radio"
                name="modal-guild-notification-level"
                value="none"
                checked={settings.level === 'none'}
                disabled={saving}
                onchange={() => selectLevel('none')}
              />
            </label>
          </div>
        </section>

        <section class="guild-modal-section">
          <h3>{$t('guild_mention_suppression_heading')}</h3>
          <div class="toggle-list">
            <label class="toggle-row">
              <span>
                <strong>{$t('guild_suppress_everyone_label')}</strong>
                <small>{$t('guild_suppress_everyone_description')}</small>
              </span>
              <input
                type="checkbox"
                checked={settings.suppress_everyone}
                disabled={saving}
                onchange={(event) =>
                  void applyPatch({ suppress_everyone: event.currentTarget.checked })}
              />
            </label>
            <label class="toggle-row">
              <span>
                <strong>{$t('guild_suppress_roles_label')}</strong>
                <small>{$t('guild_suppress_roles_description')}</small>
              </span>
              <input
                type="checkbox"
                checked={settings.suppress_roles}
                disabled={saving}
                onchange={(event) =>
                  void applyPatch({ suppress_roles: event.currentTarget.checked })}
              />
            </label>
          </div>
        </section>

        <section class="guild-modal-section">
          <div class="toggle-list">
            <label class="toggle-row">
              <span>
                <strong>{$t('guild_mobile_push_label')}</strong>
                <small>
                  {mobilePushUnavailable
                    ? $t('guild_mobile_push_unavailable_reason')
                    : $t('guild_mobile_push_description')}
                </small>
              </span>
              <input
                type="checkbox"
                checked={settings.mobile_push}
                disabled={saving || mobilePushUnavailable}
                onchange={(event) => void applyPatch({ mobile_push: event.currentTarget.checked })}
              />
            </label>
          </div>
        </section>
      </div>

      <footer class="guild-modal-footer">
        {#if saving}
          <span class="guild-modal-saving" role="status">{$t('ui_updating_dfe40efe')}</span>
        {/if}
        <button
          type="button"
          class="primary-button"
          disabled={saving}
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
    width: min(500px, calc(100% - 24px));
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
    grid-auto-rows: max-content;
    gap: 16px;
    padding: 16px clamp(16px, 4vw, 24px);
    overflow-y: auto;
  }

  .guild-modal-card {
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    overflow: hidden;
  }

  .guild-modal-section {
    display: grid;
    gap: 8px;
  }

  .guild-modal-section h3 {
    margin: 0;
    color: var(--text-muted);
    font-size: var(--text-xs);
    font-weight: var(--weight-bold);
    text-transform: uppercase;
    letter-spacing: 0.04em;
  }

  .mute-status-pill {
    display: inline-block;
    margin-top: 2px;
    color: var(--accent-text);
    font-weight: var(--weight-semibold);
  }

  .mute-duration-panel {
    display: grid;
    gap: 10px;
    padding: 12px 14px;
    border-top: 1px solid var(--line-soft);
    background: var(--surface-hover);
  }

  .mute-duration-label {
    font-size: var(--text-xs);
    font-weight: var(--weight-semibold);
    color: var(--text-muted);
  }

  .mute-duration-grid {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }

  .mute-duration-chip {
    min-height: 34px;
    padding: 6px 11px;
    border: 1px solid var(--line);
    border-radius: 999px;
    background: var(--surface);
    color: var(--text);
    font: inherit;
    font-size: var(--text-sm);
    font-weight: var(--weight-medium);
    cursor: pointer;
    transition:
      background-color 120ms ease,
      border-color 120ms ease,
      color 120ms ease;
  }

  .mute-duration-chip:hover:not(:disabled) {
    border-color: var(--accent);
    background: var(--accent-soft);
  }

  .mute-duration-chip.selected {
    border-color: var(--accent);
    background: var(--accent);
    color: var(--on-accent);
  }

  .mute-duration-chip:disabled {
    opacity: 0.6;
    cursor: not-allowed;
  }

  .mute-paused-notice {
    margin: 0;
    color: var(--text-muted);
    font-size: var(--text-sm);
    line-height: 1.4;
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
</style>
