<script lang="ts">
  import { tick } from 'svelte';
  import {
    canEnable,
    merchantLimit,
    newMerchant,
    parseCatalog,
    relationships,
    type Account,
    type Merchant,
    type Preset
  } from './affiliate';
  import MerchantEditor from './MerchantEditor.svelte';

  let {
    account,
    saved,
    preset,
    hosts,
    locked,
    editing = $bindable(),
    changed
  }: {
    account: Account;
    saved?: Account;
    preset: Preset;
    hosts: string[];
    locked: boolean;
    editing: boolean;
    changed: () => void;
  } = $props();

  let heading: HTMLHeadingElement;
  let search = $state('');
  let filter = $state('all');
  let page = $state(0);
  let selected = $state<string[]>([]);
  let draft = $state<Merchant | null>(null);
  let initial = $state<Merchant | null>(null);
  let importing = $state(false);
  let message = $state('');
  let failed = $state(false);
  const pageSize = 20;
  const query = $derived(search.trim().toLowerCase());
  const matches = $derived(
    !query && filter === 'all'
      ? account.merchants
      : account.merchants.filter((m) => {
          if (
            query &&
            ![m.name, m.program_id, ...m.hosts, ...m.regions]
              .join(' ')
              .toLowerCase()
              .includes(query)
          )
            return false;
          if (filter === 'enabled') return m.enabled;
          if (filter === 'disabled') return !m.enabled;
          if (filter === 'review') return m.status === 'approved' && !m.authorized;
          return filter === 'all' || m.status === filter || m.source === filter;
        })
  );
  const last = $derived(Math.max(0, Math.ceil(matches.length / pageSize) - 1));
  const start = $derived(Math.min(page, last) * pageSize);
  const visible = $derived(matches.slice(start, start + pageSize));
  const checked = $derived(visible.filter((m) => selected.includes(m.program_id)));
  const eligible = $derived(checked.filter((m) => !m.enabled && canEnable(m, account)));
  const enabled = $derived(checked.filter((m) => m.enabled));
  const full = $derived(account.merchants.length >= merchantLimit);
  const pendingImport = $derived(
    draft?.source === 'import' &&
      !saved?.merchants.some((item) => item.program_id === draft?.program_id)
  );

  function showPage(number = 0) {
    page = number;
    selected = [];
  }

  async function edit(merchant?: Merchant) {
    if (locked || editing || (!merchant && full)) return;
    message = '';
    initial = merchant ?? null;
    draft = merchant ? $state.snapshot(merchant) : newMerchant(preset);
    editing = true;
    await tick();
    heading.focus();
  }

  async function close() {
    editing = false;
    draft = initial = null;
    selected = [];
    await tick();
    heading.focus();
  }

  function apply(merchant: Merchant | null) {
    if (locked || !draft) return;
    if (initial) {
      const index = account.merchants.indexOf(initial);
      if (index < 0) return;
      if (merchant) account.merchants[index] = merchant;
      else account.merchants.splice(index, 1);
    } else if (merchant) {
      account.merchants.unshift(merchant);
      search = '';
      filter = 'all';
      showPage();
    }
    changed();
    void close();
  }

  function toggle(enable: boolean) {
    const targets = enable ? eligible : enabled;
    if (locked || editing || !targets.length) return;
    for (const merchant of targets) {
      const index = account.merchants.indexOf(merchant);
      account.merchants[index] = { ...merchant, enabled: enable };
    }
    selected = [];
    changed();
  }

  async function upload(input: HTMLInputElement) {
    const file = input.files?.[0];
    if (!file || locked || editing || full) return;
    input.value = '';
    editing = importing = true;
    message = '';
    failed = false;
    try {
      if (file.size > 5 * 1024 * 1024) throw new Error('Choose a catalog up to 5 MB.');
      const records = parseCatalog(await file.text(), preset, account.merchants);
      if (new TextEncoder().encode(JSON.stringify(records)).length > 2_000_000)
        throw new Error(
          'Split this catalog into smaller files. Each saved batch must fit in 2 MB.'
        );
      account.merchants.unshift(...records);
      changed();
      search = '';
      filter = 'import';
      showPage();
      message = `Added ${records.length} disabled programs. Review each merchant before enabling it.`;
    } catch (error) {
      failed = true;
      message =
        error instanceof Error && !(error instanceof SyntaxError)
          ? error.message
          : 'Choose a valid JSON catalog.';
    } finally {
      editing = importing = false;
    }
  }
</script>

<section aria-label="Merchant programs">
  <div class="row">
    <h3 tabindex="-1" bind:this={heading}>
      {draft
        ? initial
          ? 'Edit merchant'
          : 'New merchant'
        : 'Merchant programs (' + account.merchants.length + ')'}
    </h3>
    {#if !draft}
      <button class="secondary-button" disabled={locked || editing || full} onclick={() => edit()}
        >Add merchant</button
      >
    {/if}
  </div>
  {#if draft}
    <p>{account.name === preset.name ? preset.name : account.name + ' · ' + preset.name}</p>
    <MerchantEditor {draft} {initial} {account} {preset} {hosts} {apply} {close} {pendingImport} />
  {:else}
    {#if !account.enabled}<p>
        This account is disabled. Its merchants won’t generate affiliate links.
      </p>{/if}
    {#if full}
      <p>This account has reached the merchant limit.</p>
    {:else}
      <details>
        <summary>Import catalog</summary>
        <p>
          Choose a JSON array of merchants. Give each one a unique <code>program_id</code> and
          <code>name</code>
          as text. Optionally include <code>status</code> and lists of hosts, paths, regions and restrictions.
          All imported programs start disabled.
        </p>
        <label
          >Catalog file<input
            type="file"
            accept=".json,application/json"
            disabled={locked || editing}
            onchange={(event) => upload(event.currentTarget)}
          /></label
        >
      </details>
    {/if}
    {#if importing}<p role="status">Reading catalog…</p>{/if}
    {#if message}<p class:error={failed} role={failed ? 'alert' : 'status'}>{message}</p>{/if}
    {#if !account.merchants.length}
      <p>
        No merchants yet. Add a program or import a catalog{preset.discovery
          ? ' or sync this account'
          : ''}.
      </p>
    {:else}
      <div class="columns">
        <label
          >Search merchants
          <input
            type="search"
            placeholder="Name, program ID, host or region"
            bind:value={search}
            oninput={() => showPage()}
          />
        </label>
        <label
          >Filter merchants
          <select bind:value={filter} onchange={() => showPage()}>
            <option value="all">All merchants</option>
            <option value="review">Needs Kaede approval</option>
            <option value="enabled">Enabled</option>
            <option value="disabled">Disabled</option>
            <optgroup label="Advertiser status">
              {#each Object.entries(relationships) as [value, label] (value)}
                <option {value}>{label}</option>
              {/each}
            </optgroup>
            <optgroup label="Source">
              <option value="manual">Manual</option>
              <option value="api">Discovered</option>
              <option value="import">Imported</option>
            </optgroup>
          </select>
        </label>
      </div>
      {#if !matches.length}
        <p>No matching merchants. Change your search or filter.</p>
      {:else}
        <div class="row">
          <label class="check">
            <input
              type="checkbox"
              disabled={locked || editing}
              checked={checked.length === visible.length}
              indeterminate={!!checked.length && checked.length < visible.length}
              onchange={(event) =>
                (selected = event.currentTarget.checked ? visible.map((m) => m.program_id) : [])}
            />
            Select page ({visible.length} of {matches.length})
          </label>
          {#if checked.length}
            <div class="row">
              <button
                class="secondary-button"
                disabled={locked || editing || !eligible.length}
                onclick={() => toggle(true)}>Enable approved ({eligible.length})</button
              >
              <button
                class="secondary-button"
                disabled={locked || editing || !enabled.length}
                onclick={() => toggle(false)}>Disable ({enabled.length})</button
              >
            </div>
          {/if}
        </div>
        {#if checked.length > eligible.length + enabled.length}
          <p>
            Review inactive programs individually. Only approved merchants with complete settings
            can be enabled.
          </p>
        {/if}
        <div>
          {#each visible as merchant (merchant.program_id)}
            <div class="row merchant">
              <label class="check grow">
                <input
                  type="checkbox"
                  value={merchant.program_id}
                  bind:group={selected}
                  disabled={locked || editing}
                />
                <span>
                  {merchant.name}
                  <small>{merchant.program_id} · {merchant.hosts.join(', ') || 'No hosts'}</small>
                  <small
                    >{merchant.kind === 'direct' ? 'Direct' : 'Redirect'} · {relationships[
                      merchant.status
                    ]} by advertiser{merchant.authorized ? ' · Approved for Kaede' : ''}</small
                  >
                </span>
              </label>
              <span class="badge" class:active={merchant.enabled}
                >{merchant.enabled ? 'Enabled' : 'Disabled'}</span
              >
              <button
                class="secondary-button"
                disabled={locked || editing}
                onclick={() => edit(merchant)}
                aria-label={'Edit ' + merchant.name}>Edit</button
              >
            </div>
          {/each}
        </div>
        {#if last}
          <div class="row">
            <button
              class="secondary-button"
              disabled={!start}
              onclick={() => showPage(Math.min(page, last) - 1)}>Previous</button
            >
            <p>Page {Math.min(page, last) + 1} of {last + 1}</p>
            <button
              class="secondary-button"
              disabled={page >= last}
              onclick={() => showPage(page + 1)}>Next</button
            >
          </div>
        {/if}
      {/if}
    {/if}
  {/if}
</section>

<style>
  details p {
    margin-bottom: var(--space-sm);
  }
  .merchant {
    padding: var(--space-sm) 0;
    border-top: 1px solid var(--line);
  }
  small {
    display: block;
    margin-top: var(--space-2xs);
    color: var(--text-soft);
    font-size: var(--text-sm);
    font-weight: var(--weight-regular);
  }
  .badge {
    border-radius: var(--radius-sm);
    padding: 0.3rem 0.55rem;
    background: var(--surface-hover);
    font-size: var(--text-sm);
    font-weight: var(--weight-semibold);
  }
  .active {
    color: var(--pine);
    background: var(--pine-soft);
  }
</style>
