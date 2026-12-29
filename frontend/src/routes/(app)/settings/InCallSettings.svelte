<script lang="ts">
  import { goto } from '$app/navigation';
  import { page } from '$app/state';
  import { inCallSettingsReturnPath } from '$lib/navigation/routes';
  import { t } from '$lib/ui/locale';
  import { untrack } from 'svelte';

  let { onOpen }: { onOpen: () => void } = $props();
  const guildSettings = $derived(
    Boolean(page.params.guildId) && page.url.searchParams.get('settings') === 'guild'
  );
  const returnHref = $derived(inCallSettingsReturnPath(page.url, guildSettings ? 'guild' : 'user'));

  function show(dialog: HTMLDialogElement) {
    untrack(onOpen);
    dialog.showModal();
    return () => dialog.close();
  }
</script>

{#if returnHref}
  <dialog
    {@attach show}
    aria-label={guildSettings ? $t('ui_server_settings_f2c21feb') : $t('ui_user_settings_2b363e87')}
    oncancel={(event) => {
      // Let the settings page guard unsaved edits on Escape, too.
      event.preventDefault();
      if (returnHref) void goto(returnHref);
    }}
  >
    {#await guildSettings ? import('../g/[guildId]/settings/+page.svelte') : import('./+page.svelte')}
      <p role="status">
        {guildSettings
          ? $t('ui_loading_guild_settings_c0d32e73')
          : $t('ui_loading_personal_settings_6a01e198')}
      </p>
    {:then { default: Settings }}
      <Settings />
    {:catch}
      <p role="alert">{$t('ui_could_not_load_settings_try_again_e5375e07')}</p>
      <a href={returnHref}>{$t('ui_back_to_kaede_e13fc875')}</a>
    {/await}
  </dialog>
{/if}

<style>
  dialog {
    width: 100%;
    max-width: none;
    height: 100dvh;
    max-height: none;
    margin: 0;
    padding: 0;
    border: 0;
    background: var(--app-bg);
    color: var(--text);
    overscroll-behavior: contain;
  }
</style>
