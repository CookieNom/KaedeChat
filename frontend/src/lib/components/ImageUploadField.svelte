<script lang="ts">
  import { t } from '$lib/ui/locale';

  import Icon from './Icon.svelte';

  let {
    id,
    file = null,
    accept = 'image/png,image/jpeg,image/gif,image/webp',
    hint = '',
    disabled = false,
    required = false,
    onSelect
  }: {
    id: string;
    file?: File | null;
    accept?: string;
    hint?: string;
    disabled?: boolean;
    required?: boolean;
    onSelect: (file: File | null, input: HTMLInputElement) => void;
  } = $props();
  let input = $state<HTMLInputElement | null>(null);
</script>

<div class="image-upload-field">
  <input
    bind:this={input}
    {id}
    class="visually-hidden"
    type="file"
    {accept}
    {required}
    {disabled}
    onclick={(event) => {
      if (!required) event.currentTarget.value = '';
    }}
    onchange={(event) => onSelect(event.currentTarget.files?.[0] ?? null, event.currentTarget)}
  />
  <button type="button" {disabled} onclick={() => input?.click()}>
    <span class="upload-icon"><Icon name="image" size={22} /><b>+</b></span>
    <span
      ><strong>{file ? $t('ui_change_image_87b8b008') : $t('ui_choose_image_f7e6f67f')}</strong
      ><small>{file?.name ?? (hint || $t('ui_png_jpeg_gif_or_webp_f15287a9'))}</small></span
    >
  </button>
</div>

<style>
  .image-upload-field {
    position: relative;
  }
  .image-upload-field button {
    display: flex;
    width: 100%;
    min-width: min(220px, 100%);
    align-items: center;
    gap: 11px;
    padding: 10px 12px;
    border: 1px dashed var(--line);
    border-radius: 12px;
    background: var(--surface-soft);
    color: var(--text);
    text-align: left;
    cursor: pointer;
  }
  .image-upload-field button:hover:not(:disabled) {
    border-color: var(--accent);
    background: var(--surface-hover);
  }
  .upload-icon {
    position: relative;
    display: grid;
    width: 38px;
    height: 38px;
    flex: 0 0 auto;
    place-items: center;
    border-radius: 10px;
    background: color-mix(in srgb, var(--accent) 15%, transparent);
    color: var(--accent);
  }
  .upload-icon b {
    position: absolute;
    right: 3px;
    bottom: 0;
    font-size: 0.85rem;
  }
  button > span:last-child {
    display: grid;
    min-width: 0;
    gap: var(--space-2xs);
  }
  button strong {
    font-size: var(--text-label);
    font-weight: var(--weight-semibold);
    line-height: 1.35;
  }
  small {
    overflow: hidden;
    color: var(--text-muted);
    font-size: var(--text-sm);
    font-weight: var(--weight-regular);
    line-height: 1.4;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
</style>
