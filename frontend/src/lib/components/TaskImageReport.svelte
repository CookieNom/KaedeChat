<script lang="ts">
  import { dismissOnBackdrop } from '$lib/ui/dismiss-on-backdrop';
  import { onMount } from 'svelte';
  import { api, userErrorMessage } from '$lib/api/client';
  import { categories } from '$lib/reports/categories';
  import { portal } from '$lib/ui/portal';
  import { t } from '$lib/ui/locale';

  let {
    target,
    name,
    onClose
  }: {
    target: { guildRef: string; context: string };
    name: string;
    onClose: (submitted: boolean) => void;
  } = $props();
  let dialog: HTMLDialogElement;
  let category = $state('spam');
  let details = $state('');
  let busy = $state(false);
  let error = $state('');

  onMount(() => dialog.showModal());

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    event.stopPropagation();
    if (busy) return;
    busy = true;
    error = '';
    try {
      await api('/reports', {
        method: 'POST',
        body: JSON.stringify({
          target_type: 'guild',
          target_ref: target.guildRef,
          category,
          description: [target.context, details.trim()].filter(Boolean).join('\n')
        })
      });
      onClose(true);
    } catch (caught) {
      error = userErrorMessage(caught, $t('ui_could_not_submit_this_report_try_again_1364fabc'));
      busy = false;
    }
  }
</script>

<dialog
  {@attach dismissOnBackdrop}
  use:portal
  bind:this={dialog}
  class="action-dialog"
  aria-label={$t('report_image')}
  oncancel={(event) => {
    event.preventDefault();
    if (!busy) onClose(false);
  }}
>
  <form onsubmit={submit}>
    <header><h2>{$t('report_image')}</h2></header>
    <strong>{name}</strong>
    <p>{$t('task_image_report_notice')}</p>
    <label
      >{$t('ui_reason_f81ab834')}
      <select bind:value={category} disabled={busy}>
        {#each categories as [value, label] (value)}<option {value}>{label}</option>{/each}
      </select>
    </label>
    <label
      >{$t('ui_additional_details_00fcfc37')}
      <textarea
        rows="3"
        maxlength={1999 - target.context.length}
        bind:value={details}
        disabled={busy}></textarea>
    </label>
    {#if error}<p role="alert" class="form-error">{error}</p>{/if}
    <footer>
      <button class="secondary-button" type="button" disabled={busy} onclick={() => onClose(false)}
        >{$t('ui_cancel_19766ed6')}</button
      >
      <button class="primary-button" type="submit" disabled={busy}
        >{busy ? $t('ui_submitting_49195f55') : $t('ui_submit_report_b41fd589')}</button
      >
    </footer>
  </form>
</dialog>

<style>
  dialog.action-dialog {
    overflow: auto;
    max-height: 90dvh;
  }
  strong,
  p {
    overflow-wrap: anywhere;
    margin: 0;
  }
  label {
    display: grid;
    gap: 0.4rem;
    min-width: 0;
  }
  select,
  textarea {
    width: 100%;
    min-width: 0;
  }
</style>
