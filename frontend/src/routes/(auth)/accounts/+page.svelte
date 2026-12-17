<script lang="ts">
  import { onMount } from 'svelte';
  import { resolve } from '$app/paths';
  import { initializeNativeInstance, isNativeDesktop, nativeInvoke } from '$lib/platform/native';
  import { assetUrl } from '$lib/media/assets';
  import type { UserSummary } from '$lib/chat/types';
  import { api, userErrorMessage } from '$lib/api/client';

  import { dismissOnBackdrop } from '$lib/ui/dismiss-on-backdrop';
  import Icon from '$lib/components/Icon.svelte';

  type SavedAccount = { account_key: string; instance: string; label: string };
  type AccountRow = SavedAccount & { avatar: string };
  let accounts = $state<AccountRow[]>([]);
  let active = $state<string | null>(null);
  const current = $derived(accounts.find((account) => account.account_key === active));
  let pendingRemoval = $state<SavedAccount | null>(null);
  let busy = $state(true);
  let error = $state('');

  function avatarKey(account: SavedAccount) {
    return `kaede.native.avatar.${account.account_key}`;
  }

  async function refreshAvatar(account: AccountRow) {
    // Never send another instance's sign-ins or email addresses to a profile lookup.
    if (account.instance !== current?.instance) return;
    const username = account.account_key.slice(0, -(account.instance.length + 1));
    if (account !== current && !/^[a-z0-9_.]{2,32}$/.test(username)) return;
    try {
      const profile = await api<UserSummary>(
        account === current ? '/users/@me' : `/users/lookup?handle=${username}`
      );
      if (!accounts.includes(account) || profile.origin_domain !== account.instance) return;
      const hash = profile.avatar_hash;
      account.avatar = hash ? assetUrl(hash, 'thumbnail_128', account.instance) : '';
      if (hash && account.avatar) localStorage.setItem(avatarKey(account), hash);
      else localStorage.removeItem(avatarKey(account));
    } catch {
      // Keep the last known picture when the profile is unavailable.
    }
  }

  async function load() {
    const result = await nativeInvoke<{ accounts: SavedAccount[]; active: string | null }>(
      'native_saved_accounts'
    );
    active = result.active;
    accounts = result.accounts.map((account) => ({
      ...account,
      avatar: assetUrl(
        localStorage.getItem(avatarKey(account)) ?? '',
        'thumbnail_128',
        account.instance
      )
    }));
    for (const account of accounts) void refreshAvatar(account);
  }

  onMount(() => {
    if (!isNativeDesktop()) {
      busy = false;
      return;
    }
    void initializeNativeInstance()
      .then(load)
      .catch((caught) => {
        error = userErrorMessage(caught, 'Could not load saved accounts.');
      })
      .finally(() => {
        busy = false;
      });
  });

  async function choose(account: SavedAccount) {
    busy = true;
    error = '';
    try {
      const instance = await nativeInvoke<string>('native_switch_account', {
        accountKey: account.account_key
      });
      localStorage.setItem('kaede.native.instance', instance);
      sessionStorage.removeItem('kaede.gateway.session');
      sessionStorage.removeItem('kaede.gateway.sequence');
      sessionStorage.removeItem('kaede.return-to');
      localStorage.removeItem('kaede.native.last-route');
      window.location.replace(resolve('home'));
    } catch (caught) {
      error = userErrorMessage(caught, 'Could not switch accounts. Try again or sign in again.');
      busy = false;
    }
  }

  async function forget() {
    const account = pendingRemoval;
    if (!account || busy || account === current) return;
    pendingRemoval = null;
    busy = true;
    error = '';
    try {
      await nativeInvoke('native_forget_account', { accountKey: account.account_key });
      localStorage.removeItem(avatarKey(account));
      await load();
    } catch (caught) {
      error = userErrorMessage(caught, 'Could not remove this saved account.');
    } finally {
      busy = false;
    }
  }
</script>

<svelte:head><title>Switch accounts · Kaede Chat</title></svelte:head>
<div class="account-switcher">
  <header>
    <h1>Switch accounts</h1>
    {#if isNativeDesktop()}
      <p>Switching accounts ends your current call.</p>
    {/if}
  </header>
  {#if isNativeDesktop()}
    <div class="accounts" aria-busy={busy}>
      {#each accounts as account (account.account_key)}
        {@const selected = account === current}
        <div class="account" class:current={selected}>
          <button class="identity" disabled={busy || selected} onclick={() => choose(account)}>
            <span class="initial" aria-hidden="true">
              {#if account.avatar}
                <img src={account.avatar} alt="" onerror={() => (account.avatar = '')} />
              {:else}
                {Array.from(account.label)[0]}
              {/if}
            </span>
            <span class="details">
              <strong>{account.label}</strong>
              <small>{account.instance}</small>
            </span>
            {#if selected}
              <span class="status"><Icon name="check" size={16} />Current</span>
            {:else}
              <Icon name="chevron-right" size={18} />
            {/if}
          </button>
          {#if !selected}
            <button
              class="icon-button remove"
              disabled={busy}
              title="Remove saved sign-in from this device"
              aria-label={`Remove saved sign-in for ${account.label}`}
              aria-haspopup="dialog"
              onclick={() => (pendingRemoval = account)}><Icon name="trash" size={18} /></button
            >
          {/if}
        </div>
      {:else}
        {#if !error}<p>{busy ? 'Loading accounts…' : 'No saved accounts yet.'}</p>{/if}
      {/each}
    </div>
  {:else}
    <p>Saved-account switching is available in the desktop app.</p>
  {/if}
  {#if error}<p class="form-error" role="alert">{error}</p>{/if}
  <div class="actions">
    {#if isNativeDesktop()}
      <a
        class="primary-button"
        href={busy ? undefined : resolve('login?add-account=1')}
        aria-disabled={busy}
      >
        <Icon name="user-plus" size={19} />Add an account
      </a>
    {/if}
    {#if current}
      <button class="quiet-button" disabled={busy} onclick={() => current && choose(current)}>
        <Icon name="arrow-left" size={17} />Back to current account
      </button>
    {:else}
      <a class="quiet-button" href={resolve('home')}
        ><Icon name="arrow-left" size={17} />Back to chat</a
      >
    {/if}
  </div>
</div>

{#if pendingRemoval}
  <dialog
    class="action-dialog"
    aria-labelledby="remove-title"
    aria-describedby="remove-description"
    {@attach dismissOnBackdrop}
    {@attach (dialog) => dialog.showModal()}
    onclose={() => (pendingRemoval = null)}
  >
    <form method="dialog">
      <h2 id="remove-title">Remove saved sign-in?</h2>
      <p id="remove-description">
        You’ll need to sign in again to use <strong>{pendingRemoval.label}</strong> on
        <strong>{pendingRemoval.instance}</strong> from this device. Your account won’t be deleted.
      </p>
      <footer>
        <button class="secondary-button">Cancel</button>
        <button type="button" class="danger-button" disabled={busy} onclick={forget}>
          Remove sign-in
        </button>
      </footer>
    </form>
  </dialog>
{/if}

<style>
  .action-dialog {
    overflow: auto;
  }
  .action-dialog form,
  .action-dialog h2,
  .action-dialog p {
    margin: 0;
    overflow-wrap: anywhere;
  }
  @media (max-width: 380px) {
    .action-dialog footer button {
      width: 100%;
    }
  }
  .account-switcher,
  .accounts,
  .actions {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 0.625rem;
    text-align: center;
  }
  .account-switcher {
    gap: 1.5rem;
  }
  h1 {
    margin: 0;
    font-size: clamp(1.65rem, 5vw, 2rem);
    line-height: 1.15;
    letter-spacing: -0.03em;
  }
  p {
    margin: 0.5rem 0 0;
    color: var(--text-soft);
    font-size: 0.9rem;
    line-height: 1.5;
  }
  .account {
    display: flex;
    align-items: center;
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    background: var(--surface-raised);
  }
  .current {
    background: var(--surface-subtle);
    border-color: var(--line-soft);
  }
  .identity {
    display: flex;
    align-items: center;
    min-width: 0;
    flex: 1;
    gap: clamp(0.5rem, 2vw, 0.875rem);
    padding: 0.875rem clamp(0.625rem, 3vw, 1rem);
    border: none;
    border-radius: inherit;
    background: transparent;
    color: var(--text-soft);
    text-align: left;
    line-height: 1.35;
  }
  .identity:enabled {
    cursor: pointer;
  }
  .identity:enabled:hover {
    background: var(--surface-hover);
  }
  .current .identity {
    opacity: 1;
    filter: none;
    cursor: default;
  }
  .initial {
    display: grid;
    place-items: center;
    flex: none;
    width: 2.5rem;
    height: 2.5rem;
    border-radius: 50%;
    background: var(--accent-soft);
    color: var(--accent-text);
    font-weight: 700;
    text-transform: uppercase;
  }
  .initial img {
    width: 100%;
    height: 100%;
    border-radius: inherit;
    object-fit: cover;
  }
  .current .initial,
  .status {
    color: var(--pine);
    background: var(--pine-soft);
  }
  .details {
    display: grid;
    flex: 1;
    min-width: 0;
    gap: 0.15rem;
    overflow-wrap: anywhere;
  }
  strong {
    color: var(--text);
  }
  .status {
    display: flex;
    align-items: center;
    gap: 0.25rem;
    padding: 0.25rem 0.5rem;
    border-radius: 1rem;
    font-size: 0.78rem;
    font-weight: 600;
  }
  .remove {
    margin-inline: 0.25rem;
    flex: none;
  }
  .remove:enabled:hover {
    background: var(--danger-soft);
    color: var(--danger);
  }
  .actions .primary-button {
    margin: 0;
  }
  .actions .quiet-button {
    color: var(--text-soft);
    white-space: normal;
  }
  .primary-button[aria-disabled='true'],
  .account:not(.current) .identity:disabled {
    pointer-events: none;
    opacity: 0.6;
  }
</style>
