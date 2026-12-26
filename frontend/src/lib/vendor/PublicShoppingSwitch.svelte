<script lang="ts">
  import { onMount } from 'svelte';
  import { userErrorMessage } from '$lib/api/client';
  import {
    fetchAdminPublicPages,
    savePublicShopping,
    type AdminPublicPages
  } from '$lib/admin/public-pages';
  import { isStalePublicPages, publicReason } from '$lib/chat/public-pages';
  import { t } from '$lib/ui/locale';

  let config = $state.raw<AdminPublicPages | null>(null);
  let busy = $state(false);
  let error = $state('');
  let notice = $state('');
  let loadFailed = $state(false);

  const shopping = $derived(config?.shopping);
  const blocked = $derived(
    !config || !shopping
      ? ''
      : !config.can_manage_shopping
        ? $t('public_admin_no_permission')
        : !shopping.enabled && (!shopping.available || shopping.reason)
          ? publicReason(shopping.reason) || $t('public_reason_other')
          : ''
  );

  async function load() {
    loadFailed = false;
    try {
      config = await fetchAdminPublicPages();
    } catch {
      loadFailed = true;
    }
  }
  onMount(() => void load());

  async function save(enabled: boolean) {
    if (!config || busy) return;
    busy = true;
    error = notice = '';
    try {
      config = await savePublicShopping(config.version, enabled);
      notice = $t(enabled ? 'public_shopping_on' : 'public_shopping_off');
    } catch (caught) {
      if (isStalePublicPages(caught)) {
        await load();
        error = $t('public_settings_stale');
      } else error = userErrorMessage(caught, $t('public_settings_save_failed'));
    } finally {
      busy = false;
    }
  }
</script>

{#if loadFailed && !config}
  <section aria-label={$t('public_shopping_title')}>
    <div class="row">
      <p role="status">{$t('public_shopping_load_failed')}</p>
      <button class="secondary-button" type="button" onclick={() => void load()}
        >{$t('ui_try_again_d8b8392e')}</button
      >
    </div>
  </section>
{:else if shopping && (shopping.available || shopping.enabled)}
  <section aria-label={$t('public_shopping_title')}>
    <label class="toggle-row">
      <span>
        <strong>{$t('public_shopping_title')}</strong>
        <small>{$t('public_shopping_help')}</small>
      </span>
      <input
        type="checkbox"
        checked={shopping.enabled}
        disabled={busy || Boolean(blocked)}
        onchange={(event) => {
          const next = event.currentTarget.checked;
          // Show the saved value until the server accepts the change.
          event.currentTarget.checked = shopping.enabled;
          void save(next);
        }}
      />
    </label>
    {#if blocked}<p>{blocked}</p>{/if}
    {#if shopping.programs || !blocked}
      <p>{$t('public_shopping_programs', { count: shopping.programs })}</p>
    {/if}
    {#if error}<p class="error" role="alert">{error}</p>
    {:else if notice}<p role="status">{notice}</p>{/if}
  </section>
{/if}

<style>
  .toggle-row {
    padding: 0;
  }
</style>
