<script lang="ts">
  import type { Channel } from '$lib/chat/types';
  import { t } from '$lib/ui/locale';
  import Icon from './Icon.svelte';

  let {
    channels,
    enabled = $bindable(),
    channelId = $bindable(),
    busy
  }: { channels: Channel[]; enabled: boolean; channelId: string; busy: boolean } = $props();

  const choices = $derived(
    channels.filter((channel) => channel.type === 0 && channel.encryption_mode !== 'e2ee')
  );
  const missing = $derived(channelId && !choices.some((channel) => channel.id === channelId));
</script>

<section id="welcome" class="settings-section">
  <div class="settings-section-heading">
    <span class="section-icon"><Icon name="message" /></span>
    <div>
      <h2>{$t('welcome_messages')}</h2>
      <p>{$t('welcome_description')}</p>
    </div>
  </div>
  <div class="settings-card settings-form">
    <label class="settings-toggle-row">
      <span><strong>{$t('welcome_toggle')}</strong><small>{$t('welcome_hint')}</small></span>
      <input type="checkbox" bind:checked={enabled} disabled={busy} />
    </label>
    {#if enabled}
      <label class="form-field">
        <span>{$t('welcome_channel')}</span>
        <select bind:value={channelId} disabled={busy || (!choices.length && !missing)}>
          <option value="">{$t('welcome_auto')}</option>
          {#if missing}<option disabled value={channelId}>{$t('welcome_missing')}</option>{/if}
          {#each choices as channel (channel.id)}
            <option value={channel.id}># {channel.name}</option>
          {/each}
        </select>
        <small
          >{!choices.length
            ? $t('welcome_empty')
            : missing
              ? $t('welcome_replace')
              : channelId
                ? $t('welcome_visibility')
                : $t('welcome_default')}</small
        >
      </label>
    {/if}
  </div>
</section>

<style>
  select {
    width: 100%;
    min-width: 0;
  }
  small {
    color: var(--text-muted);
    font-weight: normal;
    line-height: 1.5;
  }
</style>
