<script lang="ts">
  import { onMount } from 'svelte';
  import { t } from '$lib/ui/locale';
  import { clearDeviceCache, cacheUsage, setMediaPreferences } from '$lib/chat/device-cache';
  import {
    mediaLimits,
    maximumMediaMB,
    mediaPreferences,
    defaultPreferences,
    type Preferences,
    MiB
  } from '$lib/chat/media-budget';
  let { busy = false }: { busy?: boolean } = $props();
  let custom = $state(false);
  let amount = $state<number | undefined>();
  function format(mb: number) {
    return mb >= 1024 && mb % 1024 === 0 ? mb / 1024 + ' GB' : mb + ' MB';
  }
  let clearingCache = $state(false);
  let updatingCache = $state(false);
  const locked = $derived(busy || clearingCache || updatingCache);
  let cachePrefs = $state({ ...defaultPreferences });
  let usage = $state<Awaited<ReturnType<typeof cacheUsage>>>();
  const empty = $derived(usage?.messages === 0 && usage.media === 0);
  function used(bytes: number) {
    return bytes > 0 && bytes / MiB < 0.1 ? '< 0.1' : (bytes / MiB).toFixed(1);
  }
  onMount(() => {
    cachePrefs = mediaPreferences();
    custom = !mediaLimits.includes(cachePrefs.limit);
    amount = cachePrefs.limit > 0 ? cachePrefs.limit : undefined;
    void cacheUsage()
      .then((result) => {
        usage = result;
      })
      .catch(() => undefined);
  });
  async function changeCache(patch: Partial<Preferences>) {
    if (updatingCache || clearingCache || busy) return;
    updatingCache = true;
    cacheResult = null;
    try {
      const next = { ...cachePrefs, ...patch };
      await setMediaPreferences(next);
      cachePrefs = next;
      if (patch.limit !== undefined) custom = !mediaLimits.includes(next.limit);
      usage = await cacheUsage();
    } catch {
      cachePrefs = mediaPreferences();
      custom = !mediaLimits.includes(cachePrefs.limit);
      amount = cachePrefs.limit > 0 ? cachePrefs.limit : undefined;
      cacheResult = 'failed';
    } finally {
      updatingCache = false;
    }
  }

  let cacheResult = $state<'done' | 'failed' | null>(null);
  async function clearCache() {
    if (locked || empty) return;
    clearingCache = true;
    cacheResult = null;
    try {
      await clearDeviceCache();
      usage = await cacheUsage();
      cacheResult = 'done';
    } catch {
      cacheResult = 'failed';
    } finally {
      clearingCache = false;
    }
  }
</script>

<label class="toggle-row">
  <span>
    <strong>{$t('vvc_playback')}</strong>
    <small>{$t('vvc_help')}</small>
  </span>
  <input
    type="checkbox"
    disabled={locked}
    checked={cachePrefs.vvc}
    onchange={(event) => changeCache({ vvc: event.currentTarget.checked })}
  />
</label>
<label class="toggle-row cache-choice">
  <span><strong>{$t('device_media_limit')}</strong></span>
  <select
    value={custom ? -2 : cachePrefs.limit}
    disabled={locked}
    onchange={(event) => {
      const limit = Number(event.currentTarget.value);
      if (limit === -2) {
        custom = true;
        amount = cachePrefs.limit > 0 ? cachePrefs.limit : undefined;
      } else {
        custom = false;
        void changeCache({ limit });
      }
    }}
  >
    {#each mediaLimits as limit (limit)}
      <option value={limit}
        >{limit === -1 ? $t('cache_auto') : limit ? format(limit) : $t('ui_off_ca7981b4')}</option
      >
    {/each}
    <option value={-2}>{$t('cache_custom')}</option>
  </select>
</label>
{#if custom}
  <div class="toggle-row cache-choice">
    <label for="cache-size">1 – {maximumMediaMB} MB</label>
    <input
      type="number"
      id="cache-size"
      min="1"
      max={maximumMediaMB}
      bind:value={amount}
      disabled={locked}
    />
    <button
      class="secondary-button"
      type="button"
      disabled={locked ||
        !amount ||
        !Number.isInteger(amount) ||
        amount < 1 ||
        amount > maximumMediaMB ||
        amount === cachePrefs.limit}
      onclick={() => changeCache({ limit: amount })}>{$t('ui_apply_31e392d1')}</button
    >
  </div>
{/if}
{#if cachePrefs.limit}
  <label class="toggle-row cache-choice">
    <span><strong>{$t('device_media_age')}</strong></span>
    <select
      value={cachePrefs.days}
      disabled={locked}
      onchange={(event) => changeCache({ days: Number(event.currentTarget.value) })}
    >
      <option value={7}>{$t('ui_7_days_7f920bb6')}</option>
      <option value={30}>{$t('ui_30_days_ffd72805')}</option>
      <option value={90}>{$t('device_media_90')}</option>
      <option value={0}>{$t('ui_never_6300ef80')}</option>
    </select>
  </label>
  <label class="toggle-row cache-choice">
    <span><strong>{$t('cache_playback')}</strong><small>{$t('cache_explain')}</small></span>
    <select
      value={cachePrefs.mode}
      disabled={locked}
      onchange={(event) => changeCache({ mode: event.currentTarget.value })}
    >
      <option value="auto">{$t('cache_auto')}</option>
      <option value="demand">{$t('cache_demand')}</option>
      <option value="ahead">{$t('cache_ahead')}</option>
    </select></label
  >
  {#if cachePrefs.mode !== 'demand'}
    {#each ['battery', 'calls', 'metered'] as option (option)}
      {@const key = option as 'battery' | 'calls' | 'metered'}
      <label class="toggle-row"
        ><span
          >{$t(
            key === 'battery' ? 'cache_battery' : key === 'calls' ? 'cache_calls' : 'cache_metered'
          )}</span
        >
        <input
          type="checkbox"
          disabled={locked}
          checked={cachePrefs[key]}
          onchange={(event) => changeCache({ [key]: event.currentTarget.checked })}
        /></label
      >
    {/each}
  {/if}
{/if}
<div class="toggle-row cache-row">
  <span>
    <strong>{$t('device_cache_title')}</strong>
    {#if usage}<small
        >{$t('device_cache_messages')}
        {used(usage.messages)} MB · {$t('device_cache_files')}
        {used(usage.media)} MB / {format(Math.floor(usage.budget / MiB))}
        {#if usage.prepared}
          · {$t('cache_prepared')} {used(usage.prepared)} MB{/if}</small
      >{/if}
    <small>{$t('device_cache_help')}</small>
    {#if cacheResult}
      <small role="status"
        >{cacheResult === 'done' ? $t('device_cache_done') : $t('device_cache_failed')}</small
      >
    {/if}
  </span>
  <button type="button" class="secondary-button" disabled={locked || empty} onclick={clearCache}>
    {clearingCache ? $t('device_cache_clearing') : $t('device_cache_clear')}
  </button>
</div>

<style>
  .cache-choice select {
    width: auto;
    max-width: 100%;
    min-height: 2.75rem;
  }
  .cache-row {
    padding: 0.95rem 0.8rem;
    cursor: default;
    flex-wrap: wrap;
  }

  .cache-row > span {
    flex: 1 1 18rem;
  }

  .cache-row button {
    min-height: 2.75rem;
  }

  @media (max-width: 540px) {
    .cache-row button {
      width: 100%;
    }
  }

  .cache-choice input[type='number'] {
    min-width: 0;
    width: 7rem;
    min-height: 2.75rem;
  }
  .cache-choice {
    gap: 0.75rem;
    flex-wrap: wrap;
  }
  .cache-choice span {
    flex: 1 1 10rem;
  }
  @media (max-width: 540px) {
    .cache-choice select {
      width: 100%;
    }
  }
</style>
