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
    title,
    onClose
  }: {
    target?: { type: 'task' | 'forum_post'; ref: string; context?: string };
    name?: string;
    title: string;
    onClose: (submitted: boolean) => void;
  } = $props();
  let type = $state('user');
  let reference = $state('');
  const ref = $derived(target?.ref ?? reference.trim());
  let dialog: HTMLDialogElement;
  let category = $state('spam');
  let details = $state('');
  let busy = $state(false);
  let error = $state('');

  onMount(() => {
    const element = dialog;
    element.showModal();
    return () => element.close();
  });

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    event.stopPropagation();
    if (busy || !ref) return;
    busy = true;
    error = '';
    try {
      await api('/reports', {
        method: 'POST',
        body: JSON.stringify({
          target_type: target?.type ?? type,
          target_ref: ref,
          category,
          description: [target?.context, details.trim()].filter(Boolean).join('\n') || null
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
  data-content-report
  aria-label={title}
  onkeydown={(event) => event.stopPropagation()}
  oncancel={(event) => {
    event.preventDefault();
    if (!busy) onClose(false);
  }}
>
  <form onsubmit={submit}>
    <header><h2>{title}</h2></header>
    {#if target}
      <strong>{name}</strong>
      <p>{$t('report_notice_' + target.type)}</p>
      <p class="destination">
        {$t(category === 'csam' ? 'report_safety_destination' : 'report_host_destination')}
      </p>
    {:else}
      <label
        >{$t('report_type')}
        <select bind:value={type} disabled={busy}>
          {#each ['user', 'bot', 'application', 'guild', 'instance', 'invite'] as kind (kind)}
            <option value={kind}>{$t('reports_' + kind)}</option>
          {/each}
        </select>
      </label>
      <label
        >{$t('report_reference')}
        <input required maxlength="320" bind:value={reference} disabled={busy} />
      </label>
    {/if}
    <label
      >{$t('ui_reason_f81ab834')}
      <select bind:value={category} disabled={busy}>
        {#each categories as value (value)}<option {value}>{$t('reports_' + value)}</option>{/each}
      </select>
    </label>
    <label
      >{$t('ui_additional_details_00fcfc37')}
      <textarea
        rows="3"
        maxlength={target?.context ? 1999 - target.context.length : 2000}
        bind:value={details}
        disabled={busy}></textarea>
    </label>
    {#if error}<p role="alert" class="form-error">{error}</p>{/if}
    <footer>
      <button class="secondary-button" type="button" disabled={busy} onclick={() => onClose(false)}
        >{$t('ui_cancel_19766ed6')}</button
      >
      <button class="primary-button" type="submit" disabled={busy || !ref}
        >{busy ? $t('ui_submitting_49195f55') : $t('ui_submit_report_b41fd589')}</button
      >
    </footer>
  </form>
</dialog>

<style>
  dialog.action-dialog {
    width: min(560px, calc(100vw - 32px));
    overflow: auto;
    max-height: 90dvh;
  }
  strong,
  p {
    overflow-wrap: anywhere;
    margin: 0;
  }
  .destination {
    font-size: 0.9rem;
    color: var(--text-soft);
  }
  label {
    display: grid;
    gap: 0.4rem;
    min-width: 0;
  }
  input,
  select,
  textarea {
    width: 100%;
    min-width: 0;
  }
  @media (max-width: 420px) {
    dialog.action-dialog {
      width: calc(100vw - 16px);
      max-width: calc(100vw - 16px);
    }
    dialog.action-dialog form {
      padding: 1rem;
      gap: 0.8rem;
    }
    select {
      min-width: 0;
      padding-inline: 0.4rem;
      font-size: clamp(0.8125rem, 4vw, 0.875rem);
      font-weight: 400;
    }
  }
</style>
