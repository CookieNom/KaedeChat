<script lang="ts">
  import { userErrorMessage } from '$lib/api/client';
  import { fetchPublicPages, type PublicPages } from '$lib/chat/public-pages';
  import { t } from '$lib/ui/locale';
  import PublicForumSetting from './PublicForumSetting.svelte';

  let {
    guildRef,
    channelRef,
    disabled = false
  }: { guildRef: string; channelRef: string; disabled?: boolean } = $props();

  let pages = $state.raw<PublicPages | null>(null);
  let error = $state('');
  let attempt = $state(0);
  const forum = $derived(pages?.forums.find((item) => item.channel_ref === channelRef));

  $effect(() => {
    void attempt;
    let active = true;
    pages = null;
    error = '';
    fetchPublicPages(guildRef).then(
      (loaded) => {
        if (active) pages = loaded;
      },
      (caught) => {
        if (active) error = userErrorMessage(caught, $t('public_settings_load_failed'));
      }
    );
    return () => {
      active = false;
    };
  });
</script>

<fieldset class="forum-settings-group">
  <legend>{$t('public_visibility')}</legend>
  <small>{$t('public_visibility_help')}</small>
  {#if pages && forum}
    <PublicForumSetting
      {guildRef}
      {pages}
      {forum}
      {disabled}
      showName={false}
      onUpdate={(next) => (pages = next)}
    />
  {:else if error}
    <p class="form-error" role="alert">{error}</p>
    <button class="secondary-button small-button" type="button" onclick={() => (attempt += 1)}
      >{$t('ui_try_again_d8b8392e')}</button
    >
  {:else}
    <small role="status">{$t(pages ? 'public_reason_other' : 'public_loading')}</small>
  {/if}
</fieldset>

<style>
  button {
    justify-self: start;
  }
</style>
