<script lang="ts">
  import { dismissOnBackdrop } from '$lib/ui/dismiss-on-backdrop';
  import { t } from '$lib/ui/locale';

  let {
    canEnable,
    busy,
    onEnable
  }: {
    canEnable: boolean;
    busy: boolean;
    onEnable: () => Promise<void>;
  } = $props();
  let confirmation = $state<HTMLDialogElement>();
</script>

<section class="encryption-setting">
  <div>
    <strong>{$t('ui_end_to_end_encryption_1b3f0f02')}</strong>
    <small>{canEnable ? $t('group_encryption_off') : $t('ui_off_ca7981b4')}</small>
  </div>
  {#if canEnable}
    <button
      class="secondary-button"
      type="button"
      aria-haspopup="dialog"
      disabled={busy}
      onclick={() => confirmation?.showModal()}>{$t('ui_turn_on_5a1f096a')}</button
    >
    <dialog
      {@attach dismissOnBackdrop}
      bind:this={confirmation}
      class="action-dialog"
      aria-labelledby="group-encryption-title"
    >
      <h2 id="group-encryption-title">{$t('group_encryption_title')}</h2>
      <div class="warnings">
        <p><strong>{$t('group_encryption_permanent')}</strong> {$t('group_encryption_scope')}</p>
        <p>{$t('group_encryption_features')}</p>
        <p>{$t('group_encryption_recovery')}</p>
        <p>{$t('group_encryption_access')}</p>
        <p>{$t('group_encryption_privacy')}</p>
        <p>{$t('group_encryption_verify')}</p>
      </div>
      <footer>
        <button class="secondary-button" type="button" onclick={() => confirmation?.close()}
          >{$t('ui_cancel_19766ed6')}</button
        >
        <button
          class="primary-button"
          type="button"
          disabled={busy}
          onclick={() => {
            confirmation?.close();
            void onEnable();
          }}>{$t('ui_turn_on_5a1f096a')}</button
        >
      </footer>
    </dialog>
  {/if}
</section>

<style>
  .encryption-setting {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }

  @media (max-width: 440px) {
    .encryption-setting {
      flex-direction: column;
      align-items: stretch;
    }
  }

  small {
    display: block;
    margin-top: 4px;
    color: var(--text-muted);
  }

  button {
    flex-shrink: 0;
    min-height: 44px;
  }

  dialog[open] {
    display: grid;
    grid-template-rows: auto minmax(0, 1fr) auto;
    width: min(540px, calc(100vw - 32px));
    max-height: calc(100dvh - 32px);
    padding: clamp(16px, 4vw, 24px);
    gap: 16px;
  }

  h2,
  p {
    margin: 0;
  }

  h2 {
    font-size: 1.25rem;
  }

  .warnings {
    overflow-y: auto;
    outline-offset: 4px;
    font-size: 0.9rem;
    line-height: 1.5;
  }

  p + p {
    margin-top: 12px;
  }
</style>
