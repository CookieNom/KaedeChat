<script lang="ts">
  import { untrack } from 'svelte';
  import { api } from '$lib/api/client';
  import { paneError } from './panes';
  import { changes, newAccount, type Account, type AffiliatePane } from './affiliate';
  import MerchantCatalog from './MerchantCatalog.svelte';
  import PublicShoppingSwitch from './PublicShoppingSwitch.svelte';
  import { isNativeDesktop } from '$lib/platform/native';
  import { t } from '$lib/ui/locale';
  import { confirmDialog } from '$lib/ui/dialogs';

  let { pane }: { pane: AffiliatePane } = $props();
  const path = '/administration/extensions/affiliate';
  const copy = () => pane.records.map((item) => ({ ...item, merchants: [...item.merchants] }));
  let accounts = $state<Account[]>(untrack(copy));
  let current = $state(untrack(() => pane.records[0]?.id ?? ''));
  let adding = $state(false);
  let chosen = $state('');
  let dirty = $state(false);
  let editing = $state(false);
  let busy = $state<'sync' | 'save' | ''>('');
  let error = $state('');
  let notice = $state('');
  const account = $derived(accounts.find((a) => a.id === current));
  const saved = $derived(pane.records.find((a) => a.id === current));
  const identityChanged = $derived(
    !!saved &&
      !!account &&
      (account.publisher_id !== saved.publisher_id || account.credential !== saved.credential)
  );
  const preset = $derived(pane.presets.find((p) => p.id === account?.provider));
  const selection = $derived(pane.presets.find((p) => p.id === chosen));
  const profiles = $derived(pane.credentials.filter((item) => item.provider === account?.provider));
  const running = $derived(accounts.find((a) => a.status === 'running'));
  const locked = $derived(Boolean(busy || running));
  const invalid = $derived(
    accounts.find(
      (a) =>
        !a.name.trim() ||
        !Number.isInteger(a.priority) ||
        a.priority < 0 ||
        a.priority > 999 ||
        !Number.isInteger(a.sync_hours) ||
        a.sync_hours < 0 ||
        a.sync_hours > 720
    )
  );
  const canSync = $derived(
    !locked &&
      !dirty &&
      !editing &&
      preset?.discovery &&
      account?.credential &&
      profiles.some((item) => item.key === account?.credential)
  );

  function changed() {
    dirty = true;
    error = notice = '';
  }

  function disableAll() {
    if (busy || editing) return;
    for (const item of accounts) item.enabled = false;
    changed();
  }

  function addAccount() {
    if (!selection || locked || editing || accounts.length >= 100) return;
    const next = newAccount(selection);
    for (let index = 2; accounts.some((item) => item.name === next.name); index++)
      next.name = selection.name + ' ' + index;
    accounts.push(next);
    current = next.id;
    adding = false;
    chosen = '';
    changed();
  }

  async function removeAccount() {
    if (!account || locked || editing) return;
    const targetId = current;
    if (
      account.merchants.length &&
      !(await confirmDialog({
        title: 'Remove account',
        message: `Remove ${account.name} and all ${account.merchants.length} merchant programs?`,
        confirmLabel: 'Remove account',
        danger: true
      }))
    )
      return;
    if (locked || editing || current !== targetId) return;
    accounts = accounts.filter((a) => a.id !== targetId);
    current = accounts[0]?.id ?? '';
    changed();
  }

  function reset() {
    accounts = copy();
    if (!accounts.some((a) => a.id === current)) current = accounts[0]?.id ?? '';
    adding = dirty = false;
    notice = error = '';
  }

  function replace(result: { version: number; records: Account[] }) {
    pane.version = result.version;
    pane.records = result.records;
    reset();
  }

  async function run(action: 'sync' | 'save') {
    if (busy || editing || (action === 'sync' ? !canSync : !dirty || invalid)) return;
    busy = action;
    error = notice = '';
    try {
      const body = JSON.stringify(
        action === 'sync'
          ? { id: current, version: pane.version }
          : { records: changes(accounts, pane.records), version: pane.version }
      );
      if (new TextEncoder().encode(body).length > 2 * 1024 * 1024) {
        error = 'These changes exceed 2 MB. Import or edit fewer merchants at once.';
        return;
      }
      replace(
        await api(action === 'sync' ? path + '/sync' : path, {
          method: action === 'sync' ? 'POST' : 'PUT',
          body
        })
      );
      if (action === 'save') notice = 'Changes saved.';
    } catch (caught) {
      error = paneError(caught);
    } finally {
      busy = '';
    }
  }

  $effect(() => {
    if (!running || dirty || editing) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      try {
        const result = await api<{ version: number; records?: Account[] }>(
          path + '/status?version=' + pane.version
        );
        if (!stopped && !dirty && !editing && result.records)
          replace({ version: result.version, records: result.records });
      } catch {
        if (!stopped) error = 'Could not check synchronization. Retrying…';
      }
      if (!stopped) timer = setTimeout(refresh, 4000);
    }
    timer = setTimeout(refresh, 4000);
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  });
</script>

<div class="shopping-admin">
  {#if !editing}<PublicShoppingSwitch />{/if}
  {#if !editing}
    <section aria-label="Affiliate accounts">
      <div class="row">
        <h3>Affiliate accounts</h3>
        {#if accounts.length && !adding}
          <div class="row">
            {#if accounts.length > 1 && accounts.some((item) => item.enabled)}
              <button class="secondary-button" disabled={!!busy} onclick={disableAll}
                >Disable all accounts</button
              >
            {/if}
            <button
              class="secondary-button"
              disabled={locked || editing || accounts.length >= 100}
              onclick={() => (adding = true)}>Add account</button
            >
          </div>
        {/if}
      </div>
      {#if !accounts.length || adding}
        <div class="row bottom">
          <label class="grow"
            >Provider preset
            <select bind:value={chosen} disabled={locked}>
              <option value="">Choose a provider</option>
              {#each ['direct', 'redirect'] as kind (kind)}
                <optgroup label={kind === 'direct' ? 'Direct programs' : 'Redirects and networks'}>
                  {#each pane.presets.filter((p) => p.kind === kind) as option (option.id)}
                    <option value={option.id}>{option.name}</option>
                  {/each}
                </optgroup>
              {/each}
            </select>
          </label>
          <button
            class="primary-button"
            disabled={locked || !selection || accounts.length >= 100}
            onclick={addAccount}>Create account</button
          >
          {#if adding}
            <button class="secondary-button" onclick={() => (adding = false)}>Cancel</button>
          {/if}
        </div>
        <p>
          {selection?.notes ||
            'Connect an existing affiliate account. New accounts and merchants start disabled.'}
        </p>
      {:else if account && preset}
        <label
          >Account
          <select bind:value={current} disabled={!!busy || editing}>
            {#each accounts as item (item.id)}
              <option value={item.id}>
                {item.name || 'Unnamed account'} · {item.enabled ? 'Enabled' : 'Disabled'}
              </option>
            {/each}
          </select>
        </label>
        <div class="row">
          <strong>{preset.name}</strong>
          <label class="check"
            ><input
              type="checkbox"
              bind:checked={account.enabled}
              onchange={changed}
              disabled={!!busy || (!!running && !account.enabled)}
            />Account enabled</label
          >
        </div>
        <fieldset disabled={locked || editing} oninput={changed} onchange={changed}>
          <legend class="visually-hidden">{preset.name} account settings</legend>
          <p>
            Enable only after the provider accepts this account. Each merchant also needs approval
            for use in Kaede.
          </p>
          {#if account.public_hosts || pane.records.some((item) => item.public_hosts)}
            <!-- The desktop app has no public hostname of its own to approve. -->
            <label class="check">
              <input
                type="checkbox"
                checked={isNativeDesktop()
                  ? Boolean(account.public_hosts?.length)
                  : Boolean(account.public_hosts?.includes(location.hostname))}
                disabled={isNativeDesktop()}
                onchange={(event) => {
                  account!.public_hosts = event.currentTarget.checked ? [location.hostname] : [];
                }}
              />
              {isNativeDesktop()
                ? $t('public_shopping_approve_web_only')
                : $t('public_shopping_approve', { hostname: location.hostname })}
            </label>
            <p>{$t('public_shopping_approve_help')}</p>
          {/if}
          {#key account.id}
            <details open={!saved}>
              <summary>Account settings</summary>
              <div class="settings">
                {#if preset.notes}<p>{preset.notes}</p>{/if}
                <div class="columns">
                  <label
                    >Account name<input bind:value={account.name} required maxlength="253" /></label
                  >
                  <label
                    >Priority<input
                      type="number"
                      min="0"
                      max="999"
                      required
                      bind:value={account.priority}
                    /></label
                  >
                  {#if (preset.kind === 'redirect' && !preset.replacement_host) || preset.id === 'custom'}
                    <label
                      >Public publisher ID
                      <input
                        bind:value={account.publisher_id}
                        maxlength="128"
                        autocomplete="off"
                        placeholder="Shared ID only"
                      />
                    </label>
                  {/if}
                </div>
                <p>
                  Higher earnings per click come first. Ties favor direct links, then lower priority
                  numbers.
                </p>
                {#if preset.discovery}
                  <h4>Merchant discovery</h4>
                  <div class="columns">
                    <label
                      >Server credentials
                      <select
                        bind:value={account.credential}
                        disabled={!profiles.length && !account.credential}
                      >
                        <option value="">No profile selected</option>
                        {#if account.credential && !profiles.some((item) => item.key === account?.credential)}
                          <option value={account.credential} disabled
                            >{account.credential} (unavailable)</option
                          >
                        {/if}
                        {#each profiles as item (item.key)}
                          <option value={item.key}>{item.key}</option>
                        {/each}
                      </select>
                    </label>
                    <label
                      >Sync interval in hours
                      <input
                        type="number"
                        min="0"
                        max="720"
                        bind:value={account.sync_hours}
                        disabled={!account.credential}
                      />
                    </label>
                  </div>
                  <p>
                    {#if !profiles.length}
                      Configure a credential profile on the server to use automatic discovery.
                    {:else if !account.credential}
                      Choose a server profile to sync the catalog.
                    {:else}
                      Periodic sync runs for enabled accounts. Use 0 for manual sync only.
                    {/if}
                  </p>
                {/if}
                <div class="row">
                  <button class="danger-text-button" onclick={removeAccount}>Remove account</button>
                </div>
              </div>
            </details>
          {/key}
          {#if identityChanged}
            <p class="error" role="alert">
              Changing the publisher ID or server profile clears all merchant approvals. Save or
              discard these changes before editing programs.
            </p>
          {/if}
          {#if preset.discovery}
            <div class="row">
              <div>
                <strong
                  >{{
                    never: 'Never synced',
                    success: 'Sync complete',
                    error: 'Sync failed',
                    running: 'Syncing…'
                  }[account.status]}</strong
                >
                {#if account.last_sync}<p>
                    Last sync {new Date(account.last_sync).toLocaleString()}
                  </p>{/if}
              </div>
              <button class="secondary-button" disabled={!canSync} onclick={() => run('sync')}
                >{busy === 'sync' || account.status === 'running' ? 'Syncing…' : 'Sync now'}</button
              >
            </div>
            {#if !account.credential || !profiles.some((item) => item.key === account?.credential)}
              <p>Select server credentials in Account settings to sync.</p>
            {:else if dirty}<p>Save changes before syncing.</p>{/if}
            {#if account.earnings_status && !account.error && !identityChanged && account.status === 'success'}
              <p>{account.earnings_status}</p>
            {/if}
            {#if account.error}<p class="error" role="alert">{account.error}</p>{/if}
          {/if}
        </fieldset>
      {/if}
      {#if running}
        <p role="status">
          Syncing {running.name}. You can still disable accounts. Other settings will be available
          when the catalog is ready.
        </p>
      {/if}
    </section>
  {/if}
  {#if !adding && account && preset}
    {#key account}
      <MerchantCatalog
        {account}
        {preset}
        hosts={pane.tracking_hosts}
        {saved}
        locked={locked || identityChanged}
        bind:editing
        {changed}
      />
    {/key}
  {/if}
  {#if !editing && (dirty || error || notice)}
    <div class="save row">
      <div class="grow">
        {#if error}<p class="error" role="alert">{error}</p>
        {:else if notice}<p role="status">{notice}</p>
        {:else if invalid}<p class="error">
            Check the name, priority and sync interval for {invalid.name || 'the unnamed account'}.
          </p>
        {:else}<strong>Unsaved changes</strong>{/if}
      </div>
      {#if dirty}
        <button class="secondary-button" disabled={!!busy} onclick={reset}>Discard</button>
        <button class="primary-button" disabled={!!busy || !!invalid} onclick={() => run('save')}>
          {busy === 'save' ? 'Saving…' : 'Save changes'}
        </button>
      {/if}
    </div>
  {/if}
</div>

<style>
  .shopping-admin,
  .shopping-admin :global(:is(section, fieldset)),
  .settings {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: var(--space-md);
  }
  .shopping-admin :global(fieldset) {
    border: 0;
    margin: 0;
    padding: 0;
    gap: var(--space-sm);
  }
  .shopping-admin :global(section),
  .save {
    background: var(--surface);
    border: 1px solid var(--line);
    border-radius: var(--radius-lg);
    padding: clamp(0.875rem, 2vw, 1.5rem);
  }
  .shopping-admin :global(.row) {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    justify-content: space-between;
    gap: var(--space-xs) var(--space-sm);
  }
  .shopping-admin :global(.bottom) {
    align-items: end;
  }
  .shopping-admin :global(.grow) {
    flex: 1 1 15rem;
  }
  .shopping-admin :global(.columns) {
    display: grid;
    align-items: start;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 13rem), 1fr));
    gap: var(--space-sm);
  }
  .shopping-admin :global(:is(label, input, select, .row > *)) {
    min-width: 0;
    overflow-wrap: anywhere;
  }
  .shopping-admin :global(.check) {
    display: flex;
    gap: var(--space-xs);
    align-items: center;
    min-height: 42px;
  }
  .shopping-admin :global(.check input) {
    flex-shrink: 0;
  }
  .shopping-admin :global(h4) {
    margin: 0;
  }
  .shopping-admin :global(p) {
    color: var(--text-soft);
    font-size: var(--text-label);
    line-height: 1.5;
  }
  .shopping-admin :global(.error) {
    color: var(--danger);
  }
  .shopping-admin :global(button) {
    white-space: normal;
  }
  .shopping-admin :global(:is(button, select, input, textarea, summary)) {
    scroll-margin-block: 9rem;
  }
  .shopping-admin :global(summary) {
    font-weight: var(--weight-semibold);
    color: var(--accent-text);
    cursor: pointer;
    padding-block: var(--space-xs);
  }
  .settings {
    margin-top: var(--space-xs);
    gap: var(--space-sm);
  }
  .save {
    position: sticky;
    bottom: var(--space-xs);
    box-shadow: var(--shadow-md);
    padding: var(--space-sm);
  }
  @media (max-width: 540px) {
    .save button {
      padding-inline: var(--space-xs);
      flex: 1 1 auto;
    }
  }
</style>
