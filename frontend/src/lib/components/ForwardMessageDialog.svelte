<script lang="ts">
  import ConversationIcon from './ConversationIcon.svelte';
  import { t } from '$lib/ui/locale';

  import { userErrorMessage } from '$lib/api/client';
  import { forwardingDestinationTitle } from '$lib/chat/forwarding';
  import { chatEntities } from '$lib/stores/entities.svelte';
  import { entityRef } from '$lib/chat/refs';
  import type { Channel, Message } from '$lib/chat/types';
  import { portal } from '$lib/ui/portal';
  import { onMount, tick } from 'svelte';

  let {
    message,
    channels,
    onForward,
    onClose
  }: {
    message: Message;
    channels: Channel[];
    onForward: (channels: Channel[], note: string) => Promise<void>;
    onClose: () => void;
  } = $props();

  let selectedRefs = $state<string[]>([]);
  let note = $state('');
  let query = $state('');
  function detail(channel: Channel): string {
    if (channel.guild_id === null) {
      return (channel.recipients ?? []).map((user) => user.username).join(', ');
    }
    return (
      chatEntities.guilds.get(`${channel.guild_id}@${channel.guild_domain}`)?.name ??
      channel.guild_domain ??
      ''
    );
  }
  const filteredChannels = $derived(
    channels.filter((channel) =>
      `${forwardingDestinationTitle(channel)} ${detail(channel)}`
        .toLocaleLowerCase()
        .includes(query.trim().toLocaleLowerCase())
    )
  );
  let busy = $state(false);
  let error = $state('');
  let plaintextDisclosureAcknowledged = $state(false);
  let form = $state<HTMLFormElement | null>(null);
  const requiresPlaintextDisclosure = $derived(
    Boolean(
      message.e2ee &&
      channels.some(
        (channel) => selectedRefs.includes(entityRef(channel)) && channel.encryption_mode !== 'e2ee'
      )
    )
  );

  onMount(() => {
    if (channels.length === 1) selectedRefs = [entityRef(channels[0])];
    void tick().then(() => form?.querySelector<HTMLInputElement>('input[type="search"]')?.focus());
  });

  function toggle(channel: Channel, checked: boolean) {
    const ref = entityRef(channel);
    if (checked) {
      if (selectedRefs.length >= 5 || selectedRefs.includes(ref)) return;
      selectedRefs = [...selectedRefs, ref];
    } else {
      selectedRefs = selectedRefs.filter((item) => item !== ref);
    }
    if (!requiresPlaintextDisclosure) plaintextDisclosureAcknowledged = false;
    error = '';
  }

  async function submit() {
    const targets = channels.filter((channel) => selectedRefs.includes(entityRef(channel)));
    if (
      !targets.length ||
      busy ||
      (requiresPlaintextDisclosure && !plaintextDisclosureAcknowledged)
    )
      return;
    busy = true;
    error = '';
    try {
      await onForward(targets, note);
    } catch (caught) {
      error = userErrorMessage(caught, $t('ui_could_not_forward_this_message_try_again_6d3e6cae'));
    } finally {
      busy = false;
    }
  }
</script>

<div use:portal class="forward-dialog-layer" role="presentation">
  <button
    class="backdrop"
    type="button"
    aria-label={$t('ui_cancel_forward_c10a0603')}
    disabled={busy}
    onclick={onClose}
  ></button>
  <form
    bind:this={form}
    class="forward-dialog"
    aria-label={$t('ui_forward_message_c3922b22')}
    onsubmit={(event) => {
      event.preventDefault();
      void submit();
    }}
  >
    <header>
      <div>
        <small>{$t('ui_message_action_aed12200')}</small>
        <h2>{$t('ui_forward_f1c65e14')}</h2>
      </div>
    </header>
    <p>{$t('forward_choose_destinations')}</p>
    <fieldset disabled={busy}>
      <legend>{$t('ui_send_to_value0_5_915ca61a', { value0: String(selectedRefs.length) })}</legend>
      <input
        class="search"
        type="search"
        bind:value={query}
        placeholder={$t('ui_search_49c266ba')}
        aria-label={$t('ui_search_49c266ba')}
      />
      <div class="destinations">
        {#each filteredChannels as channel (entityRef(channel))}
          {@const ref = entityRef(channel)}
          {@const selected = selectedRefs.includes(ref)}
          <label class:selected>
            <ConversationIcon {channel} />
            <input
              type="checkbox"
              checked={selected}
              disabled={!selected && selectedRefs.length >= 5}
              onchange={(event) => toggle(channel, event.currentTarget.checked)}
            />
            <span class="destination-name">
              <strong>{forwardingDestinationTitle(channel)}</strong>
              <small>{detail(channel)}</small>
            </span>
          </label>
        {:else}
          <p role="status">{$t('forward_no_destinations')}</p>
        {/each}
      </div>
    </fieldset>
    {#if requiresPlaintextDisclosure}
      <label class="disclosure">
        <input type="checkbox" bind:checked={plaintextDisclosureAcknowledged} disabled={busy} />
        <span>{$t('ui_i_understand_that_forwarding_to_an_unencrypte_1e95749c')}</span>
      </label>
    {/if}
    <label class="note">
      {$t('ui_add_a_note_322c0e13')} <span>{$t('ui_optional_59be7133')}</span>
      <textarea
        bind:value={note}
        maxlength="3000"
        rows="3"
        placeholder={$t('ui_say_something_about_this_message_8d64d127')}
        disabled={busy}></textarea>
    </label>
    <small class="source"
      >{$t('ui_original_value0_f1509acc', {
        value0: String(message.content?.slice(0, 120) || 'rich message or attachment')
      })}</small
    >
    {#if error}<p class="error" role="alert">{error}</p>{/if}
    <footer>
      <button type="button" disabled={busy} onclick={onClose}>{$t('ui_cancel_19766ed6')}</button>
      <button
        class="primary"
        type="submit"
        disabled={busy ||
          selectedRefs.length === 0 ||
          (requiresPlaintextDisclosure && !plaintextDisclosureAcknowledged)}
        >{busy
          ? $t('ui_sending_b8ed5279')
          : `Send${selectedRefs.length > 1 ? ` (${selectedRefs.length})` : ''}`}</button
      >
    </footer>
  </form>
</div>

<style>
  .forward-dialog-layer {
    position: fixed;
    z-index: 4000;
    inset: 0;
    display: grid;
    place-items: center;
    padding: 1rem;
  }
  .backdrop {
    position: absolute;
    inset: 0;
    border: 0;
    background: rgb(0 0 0 / 58%);
  }
  .forward-dialog {
    position: relative;
    display: block;
    width: min(480px, 100%);
    max-height: calc(100dvh - 2rem);
    overflow-y: auto;
    box-sizing: border-box;
    border: 1px solid var(--line);
    border-radius: 14px;
    padding: 1rem;
    color: var(--text);
    background: var(--surface-raised);
  }
  header h2,
  header small {
    margin: 0;
  }
  p,
  .source {
    color: var(--text-muted);
  }
  .note {
    display: grid;
    gap: 0.35rem;
    margin: 1rem 0;
    font-size: 0.78rem;
    font-weight: 700;
  }
  .note span {
    color: var(--text-muted);
    font-weight: 500;
  }
  .disclosure {
    display: flex;
    align-items: flex-start;
    gap: 0.55rem;
    border: 1px solid color-mix(in srgb, var(--warning) 55%, var(--line));
    border-radius: 8px;
    padding: 0.7rem;
    color: var(--text-soft);
    font-size: 0.78rem;
  }
  fieldset {
    min-width: 0;
    margin: var(--space-md) 0;
    border: 0;
    padding: 0;
  }
  legend {
    width: 100%;
    margin-bottom: var(--space-xs);
    padding: 0;
    font-size: var(--text-label);
    font-weight: var(--weight-semibold);
  }
  .destinations {
    display: grid;
    max-height: 240px;
    overflow: auto;
    gap: 4px;
  }
  .destinations label {
    display: flex;
    align-items: center;
    gap: 9px;
    border-radius: 7px;
    padding: 10px 9px;
    min-height: 44px;
    box-sizing: border-box;
    background: var(--surface-subtle);
    cursor: pointer;
  }
  .destinations label.selected {
    background: color-mix(in srgb, var(--accent) 16%, var(--surface-subtle));
  }
  .destinations input {
    order: 1;
    margin-left: auto;
    width: 20px;
    height: 20px;
    min-height: 17px;
    flex-shrink: 0;
    margin: 0 0 0 auto;
    accent-color: var(--accent);
  }
  .search,
  textarea,
  button {
    border: 1px solid var(--line);
    border-radius: 8px;
    padding: 0.6rem;
    color: var(--text);
    background: var(--surface-subtle);
  }
  .search {
    width: 100%;
    box-sizing: border-box;
    margin-bottom: 0.6rem;
    font: inherit;
  }
  .destination-name {
    display: grid;
    gap: 3px;
    min-width: 0;
    flex: 1;
    overflow-wrap: anywhere;
  }
  .destination-name small {
    color: var(--text-muted);
  }
  .destinations label:has(input:disabled) {
    opacity: 0.55;
    cursor: default;
  }
  button:disabled {
    opacity: 0.55;
    cursor: default;
  }
  textarea {
    width: 100%;
    resize: vertical;
    font: inherit;
  }
  footer {
    position: sticky;
    bottom: -1rem;
    padding: 0.6rem 0;
    background: var(--surface-raised);
    display: flex;
    justify-content: flex-end;
    gap: 0.6rem;
    margin-top: 1rem;
  }
  .primary {
    border-color: var(--accent);
    background: var(--accent);
    color: white;
  }
  .error {
    color: var(--danger);
  }
</style>
