<script lang="ts">
  import { onMount } from 'svelte';
  import { SvelteMap } from 'svelte/reactivity';
  import { api, userErrorMessage } from '$lib/api/client';
  import { filterDmFriends } from '$lib/chat/dm-picker';
  import { inviteRecipients, sendInviteToRecipient } from '$lib/chat/invite-recipients';
  import { guildInviteUrl } from '$lib/chat/invites';
  import { entityRef } from '$lib/chat/refs';
  import type { Channel, Guild, UserSummary } from '$lib/chat/types';
  import { userDisplayName, userPublicHandle } from '$lib/chat/users';
  import { assetUrl } from '$lib/media/assets';
  import { chatEntities } from '$lib/stores/entities.svelte';
  import { t } from '$lib/ui/locale';
  import Icon from './Icon.svelte';

  let {
    guild,
    channel,
    sender,
    onClose
  }: {
    guild: Guild;
    channel: Channel;
    sender: UserSummary | null;
    onClose: () => void;
  } = $props();

  let dialog: HTMLDialogElement;
  let link = $state('');
  let creating = $state(true);
  let sending = $state(false);
  let copying = $state(false);
  let linkError = $state('');
  let peopleError = $state('');
  let failures = $state<{ key: string; message: string }[]>([]);
  let query = $state('');
  let selected = $state<string[]>([]);
  const delivery = new SvelteMap<string, 'sent' | 'queued'>();
  const queuedCount = $derived(
    [...delivery.values()].filter((status) => status === 'queued').length
  );
  const nonces = new SvelteMap<string, string>();
  const busy = $derived(sending || copying);
  const recipients = $derived(
    inviteRecipients(chatEntities.channels.values, chatEntities.relationships.values)
  );
  const filtered = $derived(
    filterDmFriends(
      recipients.map(({ user }) => user),
      query
    )
  );
  const targets = $derived(
    recipients.filter(
      ({ user }) => selected.includes(entityRef(user)) && !delivery.has(entityRef(user))
    )
  );

  onMount(() => {
    dialog.showModal();
    void createLink();
    if (!chatEntities.directMessagesLoaded) void loadDirectMessages();
  });

  // A reloaded guild tab can resume its gateway session without receiving the DM list.
  async function loadDirectMessages() {
    peopleError = '';
    const before = chatEntities.channels.records;
    try {
      const dms = await api<Channel[]>('/users/@me/channels');
      if (!dialog?.isConnected || chatEntities.directMessagesLoaded) return;
      const live = chatEntities.channels;
      // Preserve any DM added, updated, or removed while the snapshot was in flight.
      const snapshot = dms.filter((dm) => !before[entityRef(dm)] || live.get(entityRef(dm)));
      const updates = live.values.filter(
        (item) => item.guild_id === null && item !== before[entityRef(item)]
      );
      chatEntities.ingestDirectMessages([...snapshot, ...updates]);
    } catch (caught) {
      peopleError = userErrorMessage(
        caught,
        $t('ui_could_not_load_your_conversations_try_again_72f219e2')
      );
    }
  }

  async function createLink() {
    const authority = guild.origin_domain;
    creating = true;
    linkError = '';
    try {
      const { code } = await api<{ code: string }>(
        `/guilds/${encodeURIComponent(entityRef(guild))}/invites`,
        {
          method: 'POST',
          body: JSON.stringify({ channel_id: entityRef(channel) })
        }
      );
      link = guildInviteUrl(code, authority, window.location.origin);
    } catch (caught) {
      linkError = userErrorMessage(caught, $t('ui_could_not_create_an_invite_try_again_c9c4878d'));
    } finally {
      creating = false;
    }
  }

  function close() {
    if (!busy) onClose();
  }

  async function copyLink() {
    if (busy || !link) return;
    copying = true;
    try {
      await navigator.clipboard.writeText(link);
      if (dialog?.isConnected) onClose();
    } catch {
      linkError = $t('ui_clipboard_access_was_denied_select_and_copy_t_e1c98e9e');
    } finally {
      copying = false;
    }
  }

  function toggle(key: string) {
    if (busy || delivery.has(key)) return;
    const keys = targets.map(({ user }) => entityRef(user));
    if (keys.includes(key)) selected = keys.filter((item) => item !== key);
    else if (keys.length < 5) selected = [...keys, key];
  }

  async function send() {
    if (busy || !link || !sender || !targets.length) return;
    const account = sender;
    const batch = targets;
    sending = true;
    failures = [];
    try {
      const results = await Promise.all(
        batch.map(async (recipient) => {
          const key = entityRef(recipient.user);
          try {
            const nonce = nonces.get(key) ?? crypto.randomUUID();
            nonces.set(key, nonce);
            const status = await sendInviteToRecipient(recipient, link, account, nonce);
            if (status === 'failed') {
              // A terminal delivery failure already has a stored message for this nonce.
              nonces.delete(key);
              throw new Error($t('ui_could_not_send_the_message_try_again_86b6cd6a'));
            }
            delivery.set(key, status);
            return null;
          } catch (caught) {
            return {
              key,
              message: $t('invite_send_failed', {
                name: userDisplayName(recipient.user),
                reason: userErrorMessage(caught, $t('ui_try_again_d8b8392e'))
              })
            };
          }
        })
      );
      failures = results.filter((failure) => failure !== null);
      selected = selected.filter((key) => !delivery.has(key));
    } finally {
      sending = false;
    }
  }
</script>

<dialog
  bind:this={dialog}
  class="action-dialog channel-dialog quick-invite-dialog"
  aria-labelledby="quick-invite-title"
  oncancel={(event) => {
    event.preventDefault();
    close();
  }}
  onclick={(event) => {
    if (event.target === dialog) close();
  }}
>
  <header>
    <h2 id="quick-invite-title">
      {$t('ui_invite_people_to_value0_f3229b9a', { value0: guild.name })}
    </h2>
    <button type="button" aria-label={$t('ui_close_7d9eb7ac')} disabled={busy} onclick={close}
      >×</button
    >
  </header>
  <div class="quick-invite-content">
    <section class="dm-friend-picker" aria-labelledby="invite-dm-heading">
      <div class="dm-friend-picker-heading">
        <strong id="invite-dm-heading">{$t('invite_send_by_dm')}</strong>
        {#if recipients.length}
          <span
            >{$t('ui_value0_of_value1_selected_86733e5e', {
              value0: targets.length,
              value1: 5
            })}</span
          >
        {/if}
      </div>
      {#if !chatEntities.directMessagesLoaded}
        {#if peopleError}
          <p class="form-error" role="alert">{peopleError}</p>
          <button type="button" class="secondary-button" onclick={() => void loadDirectMessages()}>
            {$t('ui_retry_942087cc')}
          </button>
        {:else}
          <p class="field-note" role="status">{$t('ui_loading_ba3bbbe1')}</p>
        {/if}
      {:else if recipients.length}
        <input
          type="search"
          bind:value={query}
          placeholder={$t('invite_search_people')}
          aria-label={$t('invite_search_people')}
          disabled={busy}
        />
        <div class="dm-friend-results">
          {#each filtered as user (entityRef(user))}
            {@const key = entityRef(user)}
            {@const sent = delivery.get(key)}
            {@const checked = selected.includes(key)}
            <button
              type="button"
              class:selected={checked}
              aria-pressed={checked}
              disabled={busy || !!sent || (!checked && targets.length >= 5)}
              onclick={() => toggle(key)}
            >
              <span class="avatar avatar-small" aria-hidden="true">
                {#if user.avatar_hash}
                  <img
                    src={assetUrl(user.avatar_hash, 'thumbnail_128', user)}
                    alt=""
                    referrerpolicy="no-referrer"
                  />
                {:else}
                  {userDisplayName(user).slice(0, 1).toUpperCase()}
                {/if}
              </span>
              <span
                ><strong>{userDisplayName(user)}</strong><small
                  >{userPublicHandle(user) ?? user.origin_domain}</small
                ></span
              >
              {#if sent}
                <small>{sent === 'sent' ? $t('invite_sent') : $t('invite_queued')}</small>
              {:else}
                <span class="selection-box" aria-hidden="true"
                  >{#if checked}<Icon name="check" size={15} />{/if}</span
                >
              {/if}
            </button>
          {:else}
            <p class="dm-friend-empty" role="status">{$t('invite_no_matches')}</p>
          {/each}
        </div>
        <button
          class="primary-button send-invite"
          type="button"
          disabled={busy || !link || !sender || !targets.length}
          onclick={() => void send()}
        >
          {sending ? $t('ui_sending_b8ed5279') : $t('invite_send')}
        </button>
      {:else}
        <p class="field-note">{$t('invite_no_people')}</p>
      {/if}
      {#if delivery.size}
        <p class="delivery-summary" role="status">
          {#if delivery.size > queuedCount}{$t('invite_delivery_count', {
              count: delivery.size - queuedCount
            })}{/if}
          {#if queuedCount}{$t('invite_queued_count', { count: queuedCount })}{/if}
        </p>
      {/if}
      {#if failures.length}
        <div class="form-error" role="alert">
          {#each failures as failure (failure.key)}<p>{failure.message}</p>{/each}
        </div>
      {/if}
    </section>
    <section class="invite-link-section">
      <label for="quick-invite-link">{$t('ui_invite_link_826c2722')}</label>
      {#if creating}
        <p class="quick-invite-status" role="status">
          {$t('ui_creating_a_secure_invite_f6ee8ece')}
        </p>
      {:else if link}
        <div class="quick-invite-link">
          <input
            id="quick-invite-link"
            value={link}
            readonly
            onclick={(event) => event.currentTarget.select()}
          />
          <button
            class="secondary-button"
            type="button"
            disabled={busy}
            onclick={() => void copyLink()}
          >
            <Icon name="copy" size={16} />{$t('ui_copy_e21f935f')}
          </button>
        </div>
        <p class="field-note">
          {$t('ui_this_link_opens_fb8b9aa5')} <strong>#{channel.name}</strong>
          {$t('ui_after_the_person_joins_it_expires_in_24_hours_03bdacf3')}
        </p>
      {/if}
      {#if linkError}
        <p class="form-error" role="alert">{linkError}</p>
        {#if !link && !creating}
          <button type="button" class="secondary-button" onclick={() => void createLink()}
            >{$t('ui_retry_942087cc')}</button
          >
        {/if}
      {/if}
    </section>
  </div>
</dialog>

<style>
  .quick-invite-dialog {
    position: fixed;
    width: min(500px, calc(100vw - 2rem));
  }
  .dm-friend-picker-heading strong {
    letter-spacing: normal;
    text-transform: none;
    font-size: 0.85rem;
  }
  .dm-friend-results {
    max-height: clamp(6rem, calc(100dvh - 31rem), 15rem);
  }
  .dm-friend-picker-heading span,
  .delivery-summary {
    color: var(--text-soft);
    font-size: 0.8rem;
  }
  .dm-friend-results button:disabled {
    cursor: default;
    opacity: 0.65;
  }
  .selection-box {
    display: grid;
    width: 20px;
    height: 20px;
    place-items: center;
    border: 1px solid var(--line-strong);
    border-radius: 5px;
  }
  .selected .selection-box {
    border-color: var(--accent);
    background: var(--accent);
    color: var(--on-accent);
  }
  .send-invite {
    justify-self: end;
  }
  .invite-link-section {
    display: grid;
    gap: 0.5rem;
    border-top: 1px solid var(--line-soft);
    padding-top: 1rem;
  }
  .invite-link-section label {
    font-weight: 700;
    font-size: 0.85rem;
  }
  .quick-invite-link,
  .field-note {
    margin: 0;
  }
</style>
