<script lang="ts">
  import { untrack } from 'svelte';
  import {
    marketplaceFor,
    platforms,
    relationships,
    type Account,
    type Merchant,
    type Preset
  } from './affiliate';

  let {
    draft,
    initial,
    account,
    preset,
    hosts,
    pendingImport,
    apply,
    close
  }: {
    draft: Merchant;
    initial: Merchant | null;
    account: Account;
    preset: Preset;
    hosts: string[];
    pendingImport: boolean;
    apply: (merchant: Merchant | null) => void;
    close: () => void;
  } = $props();

  const fromCatalog = $derived(draft.source === 'api');
  const fixedTemplate = $derived(['awin', 'rakuten', 'sovrn'].includes(preset.id));
  const fixedMethod = $derived(preset.kind === 'redirect' || preset.id === 'ebay');
  let method = $state(
    untrack(() =>
      draft.replacement_host
        ? 'replace'
        : draft.redirect_template ||
            (preset.kind === 'redirect' && !Object.keys(draft.parameters).length)
          ? 'wrap'
          : 'append'
    )
  );
  let params = $state(
    untrack(() => Object.entries(draft.parameters).map(([key, value]) => ({ key, value })))
  );
  let names = $state(untrack(() => draft.hosts.join(', ')));
  let paths = $state(untrack(() => draft.paths.join(', ')));
  let regions = $state(untrack(() => draft.regions.join(', ')));
  let attribution = $state(untrack(() => draft.attribution.join(', ')));
  let restrictions = $state(untrack(() => draft.restrictions.join('\n')));
  const split = (text: string) =>
    text
      .split(/[,\n]/)
      .map((item) => item.trim())
      .filter(Boolean);
  const webOnly = $derived(
    preset.id === 'amazon' ||
      split(names).some((host) => /(?:^|\.)amazon\.(?:[a-z]{2,3}\.)?[a-z]{2,3}$/i.test(host)) ||
      restrictions.split('\n').includes('Downloadable software prohibited')
  );
  const mobileRestricted = $derived(
    restrictions.split('\n').includes('Mobile tracking not certified')
  );
  function restricted(platform: string) {
    return (
      (webOnly && platform !== 'web') ||
      (mobileRestricted && (platform === 'android' || platform === 'ios'))
    );
  }
  const market = $derived(marketplaceFor(preset, split(names)));
  const parameters = $derived.by((): Record<string, string> => {
    if (method === 'wrap') return {};
    if (preset.marketplaces)
      return {
        campid: draft.parameters.campid ?? '',
        mkevt: '1',
        mkcid: draft.parameters.mkcid ?? preset.parameters.mkcid,
        mkrid: preset.marketplaces[market] ?? '',
        toolid: draft.parameters.toolid ?? preset.parameters.toolid
      };
    return Object.fromEntries(params.map(({ key, value }) => [key, value]));
  });
  const duplicate = $derived(
    draft.program_id !== initial?.program_id &&
      account.merchants.some((item) => item.program_id === draft.program_id)
  );
  const duplicateParameter = $derived(
    method !== 'wrap' && new Set(params.map((p) => p.key.toLowerCase())).size !== params.length
  );
  const reason = $derived.by(() => {
    if (pendingImport) return 'Save the imported catalog before approving programs.';
    if (draft.status !== 'approved') return 'The advertiser must approve this program first.';
    if (!split(names).length) return 'Add an approved retailer hostname.';
    if (
      fromCatalog &&
      draft.catalog_hosts?.length &&
      split(names).some((host) => !draft.catalog_hosts?.includes(host.toLowerCase()))
    )
      return 'Choose only hosts listed in the discovery catalog.';
    if (method === 'wrap') {
      if (!draft.redirect_template.includes('{url}'))
        return 'Enter an approved redirect template with {url}.';
      if (draft.redirect_template.includes('{publisher}') && !account.publisher_id.trim())
        return 'Set the public publisher ID in the account settings first.';
    } else {
      if (method === 'replace' && !draft.replacement_host) return 'Choose a replacement hostname.';
      if (preset.marketplaces) {
        if (!market) return 'Choose one supported eBay marketplace per program.';
        if (!/^\d+$/.test(parameters.campid) || !/^\d+$/.test(parameters.toolid))
          return 'Enter the numeric campaign and tool IDs for this marketplace.';
      }
      if (
        !Object.keys(parameters).length ||
        Object.entries(parameters).some(([key, value]) => !key || !value)
      )
        return 'Complete all affiliate parameters.';
    }
    if (!draft.platforms.some((platform) => !restricted(platform)))
      return 'Select the platforms approved for this program.';
    return '';
  });

  function requireReview() {
    draft.authorized = false;
    draft.enabled = false;
    if (draft.platforms.some(restricted))
      draft.platforms = draft.platforms.filter((platform) => !restricted(platform));
  }

  function submit(event: SubmitEvent) {
    event.preventDefault();
    if (duplicate || duplicateParameter || !draft.name.trim() || !draft.program_id) return;
    const authorized = draft.authorized && !reason;
    apply({
      ...draft,
      name: draft.name.trim(),
      epc_usd: draft.epc_usd ?? undefined,
      kind: method !== 'append' || preset.kind === 'redirect' ? 'redirect' : draft.kind,
      hosts: split(names),
      paths: split(paths),
      regions: fromCatalog ? draft.regions : split(regions),
      restrictions: fromCatalog
        ? draft.restrictions
        : restrictions
            .split('\n')
            .map((line) => line.trim())
            .filter(Boolean),
      attribution: split(attribution),
      replacement_host: method === 'replace' ? draft.replacement_host : '',
      redirect_template: method === 'wrap' ? draft.redirect_template : '',
      parameters,
      platforms: draft.platforms.filter((platform) => !restricted(platform)),
      authorized,
      enabled: authorized && draft.enabled
    });
  }
</script>

<form onsubmit={submit}>
  <fieldset oninput={requireReview} onchange={requireReview}>
    <legend class="visually-hidden">Program details</legend>
    <div class="columns">
      <label>Merchant name<input required bind:value={draft.name} maxlength="253" /></label>
      <label
        >Program ID<input
          bind:value={draft.program_id}
          maxlength="128"
          required
          readonly={fromCatalog}
          pattern="[A-Za-z0-9._~\-]+"
          title="Use letters, numbers, dots, hyphens, underscores and tildes."
        /></label
      >
      <label
        >Advertiser approval
        <select bind:value={draft.status} disabled={fromCatalog}>
          {#each Object.entries(relationships) as [key, label] (key)}
            <option value={key}>{label}</option>
          {/each}
        </select>
      </label>
    </div>
    {#if duplicate}<p role="alert" class="error">
        This program ID is already in use on this account.
      </p>{/if}
    {#if fromCatalog}
      <p>Synced regions · {draft.regions.join(', ') || 'Unspecified'}</p>
      {#if draft.catalog_hosts?.length}<p>
          Discovered hosts · {draft.catalog_hosts.join(', ')}
        </p>{/if}
      {#each draft.restrictions as restriction, index (index)}<p>{restriction}</p>{/each}
    {:else}
      <div class="columns">
        <label>Regions<input placeholder="US, CA" bind:value={regions} /></label>
        <label
          >Program restrictions<textarea
            placeholder="One restriction per line"
            bind:value={restrictions}></textarea></label
        >
      </div>
    {/if}
    <h4>Eligible destinations</h4>
    <p>
      Use exact hostnames and optional path prefixes to enforce regional limits. Region labels alone
      don’t restrict links. Separate entries with commas.
    </p>
    <div class="columns">
      {#if preset.marketplaces}
        <label
          >eBay marketplace
          <select
            value={market}
            onchange={(event) => {
              const host = event.currentTarget.value;
              names = 'www.' + host + ', ' + host;
            }}
          >
            <option disabled value="">Choose a marketplace</option>
            {#each Object.keys(preset.marketplaces) as host (host)}
              <option value={host}>{host}</option>
            {/each}
          </select>
        </label>
      {/if}
      <label
        >Retailer hostnames<input
          placeholder="shop.example.com, www.example.com"
          bind:value={names}
        /></label
      >
      <label>Path prefixes<input placeholder="/us, /ca" bind:value={paths} /></label>
    </div>
    <h4>Link settings</h4>
    {#if !fixedMethod || method !== 'wrap'}
      <div class="columns">
        {#if !fixedMethod}
          <label
            >Link method
            <select bind:value={method}>
              <option value="append">Add query parameters</option>
              <option value="replace">Replace hostname and add parameters</option>
              <option value="wrap">Use a redirect template</option>
            </select>
          </label>
        {/if}
        {#if method === 'append'}
          <label
            >Retailer behavior
            <select bind:value={draft.kind}>
              <option value="direct">Direct to retailer</option>
              <option value="redirect">Redirects through a network</option>
            </select>
          </label>
        {:else if method === 'replace'}
          <label
            >Replacement hostname
            <select bind:value={draft.replacement_host} disabled={fixedMethod}>
              <option value="">Choose a trusted host</option>
              {#each hosts as host (host)}<option value={host}>{host}</option>{/each}
            </select>
          </label>
        {/if}
      </div>
    {/if}
    {#if method !== 'append' || draft.kind === 'redirect'}
      <p>Only people who choose Extended support will use these links.</p>
    {/if}
    {#if method === 'wrap'}
      {#if fixedTemplate}
        <p>Provider template · <code>{draft.redirect_template}</code></p>
      {:else}
        <label
          >Approved HTTPS redirect template
          <textarea bind:value={draft.redirect_template} maxlength="2048" autocomplete="off"
          ></textarea>
        </label>
        <p>
          Use <code>{'{url}'}</code> once for the encoded destination. <code>{'{publisher}'}</code>
          and <code>{'{program}'}</code> insert the public publisher and program IDs.
        </p>
        {#if preset.id === 'partnerize'}
          <p>
            For Partnerize, use your approved campaign link ending in <code
              >{'/destination:{url}'}</code
            >.
          </p>
        {/if}
        <p>
          Trusted hosts · {hosts.filter((host) => host !== 'af.gog.com').join(', ') ||
            'None configured'}
        </p>
      {/if}
    {:else if preset.marketplaces}
      <div class="columns">
        <label
          >Campaign ID (campid)
          <input
            bind:value={draft.parameters.campid}
            inputmode="numeric"
            pattern="[0-9]+"
            maxlength="128"
          />
        </label>
        <label
          >Tool ID (toolid)
          <input
            bind:value={draft.parameters.toolid}
            inputmode="numeric"
            pattern="[0-9]+"
            maxlength="128"
          />
        </label>
        <label
          >Marketing channel (mkcid)
          <select bind:value={draft.parameters.mkcid}>
            {#each ['1', '2', '3', '4', '7', '8', '16'] as id (id)}
              <option value={id}>{id}</option>
            {/each}
          </select>
        </label>
      </div>
      {#if market}
        <p>
          Kaede uses rotation ID <code>{parameters.mkrid}</code> for {market} and sets
          <code>mkevt=1</code> for clicks.
        </p>
      {:else}
        <p>
          Each program can cover one eBay marketplace. Choose a supported domain above to set its
          rotation ID.
        </p>
      {/if}
    {:else}
      {#each params as pair, i (pair)}
        <div class="row bottom">
          <label class="grow"
            >Parameter<input
              bind:value={pair.key}
              required
              maxlength="64"
              pattern="[A-Za-z0-9_\-]+"
            /></label
          >
          <label class="grow"
            >Public value<input
              bind:value={pair.value}
              maxlength="128"
              pattern="[A-Za-z0-9._~\-]+"
              autocomplete="off"
            /></label
          >
          <button
            type="button"
            class="danger-text-button"
            onclick={() => {
              params.splice(i, 1);
              requireReview();
            }}>Remove parameter</button
          >
        </div>
      {/each}
      {#if duplicateParameter}<p class="error" role="alert">
          Use each parameter name only once.
        </p>{/if}
      <div>
        <button
          type="button"
          class="secondary-button"
          disabled={params.length >= 32}
          onclick={() => {
            params.push({ key: '', value: '' });
            requireReview();
          }}>Add parameter</button
        >
      </div>
    {/if}
    <label
      >Other attribution parameters to preserve
      <input bind:value={attribution} placeholder="Comma-separated parameter names" />
    </label>
    <p>
      Use shared public affiliate IDs only. Keep API secrets on the server. Kaede skips links that
      already have affiliate attribution.
    </p>
    <h4>Approved platforms</h4>
    <div class="platforms">
      {#each Object.entries(platforms) as [value, label] (value)}
        <label class="check"
          ><input
            type="checkbox"
            {value}
            bind:group={draft.platforms}
            disabled={restricted(value)}
          />{label}</label
        >
      {/each}
    </div>
    {#if webOnly}<p>This program’s downloadable software restrictions limit it to the web.</p>
    {:else if mobileRestricted}<p>
        This merchant hasn’t certified tracking for Android or iOS.
      </p>{/if}
  </fieldset>
  <fieldset>
    <legend>Program priority</legend>
    {#if draft.reported_epc_usd != null}
      <p>
        Over the last 30 days, this program earned ${draft.reported_epc_usd.toLocaleString(
          'en-US',
          { maximumSignificantDigits: 5 }
        )}
        per click. Leave the estimate blank to use this amount.
      </p>
    {/if}
    <label>
      Estimated earnings per click (USD, optional)
      <input
        class="earnings"
        type="number"
        min="0"
        step="any"
        placeholder="0.00"
        bind:value={draft.epc_usd}
      />
    </label>
    <p>
      A manual estimate overrides synced earnings. The highest eligible amount wins. Without either
      value, the program ranks at zero.
    </p>
  </fieldset>
  <fieldset>
    <legend>Kaede approval</legend>
    {#if reason}<p>{reason}</p>{/if}
    <label class="check"
      ><input
        type="checkbox"
        disabled={!!reason}
        checked={draft.authorized && !reason}
        onchange={(event) => {
          draft.authorized = event.currentTarget.checked;
          if (!draft.authorized) draft.enabled = false;
        }}
      />
      I verified permission to promote this merchant in chat for the selected platforms and regions.
    </label>
    <label class="check"
      ><input
        type="checkbox"
        disabled={!!reason || !draft.authorized}
        bind:checked={draft.enabled}
      />Merchant enabled</label
    >
    {#if initial?.authorized && !draft.authorized}<p>
        Program details changed. Confirm approval again to enable this merchant.
      </p>{/if}
  </fieldset>
  <div class="row">
    <div>
      {#if initial}<button class="danger-text-button" type="button" onclick={() => apply(null)}
          >Remove merchant</button
        >{/if}
    </div>
    <div class="row">
      <button class="secondary-button" type="button" onclick={close}>Cancel</button>
      <button
        class="primary-button"
        disabled={duplicate || duplicateParameter || !draft.name.trim() || !draft.program_id}
      >
        Apply changes
      </button>
    </div>
  </div>
</form>

<style>
  .earnings {
    max-width: 18rem;
  }
  .platforms {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-xs) var(--space-md);
  }
</style>
