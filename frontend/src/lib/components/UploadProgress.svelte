<script lang="ts">
  import { t } from '$lib/ui/locale';

  let {
    progress,
    filename = '',
    label = filename,
    updating = false
  }: {
    progress: number;
    filename?: string;
    label?: string;
    updating?: boolean;
  } = $props();

  const transferring = $derived(!updating && progress > 0 && progress < 100);
  const stage = $derived(
    updating
      ? $t('ui_updating_dfe40efe')
      : progress >= 100
        ? $t('ui_processing_42074396')
        : $t('ui_uploading_5ce44dd7')
  );
</script>

<span class="transfer">
  <span role="status">{stage}{filename ? ` ${filename}` : ''}</span>
  {#if transferring}<span aria-hidden="true">{progress}%</span>{/if}
  <span
    class="track"
    role="progressbar"
    aria-label={label || stage}
    aria-valuenow={transferring ? progress : undefined}
  >
    <span
      class:indeterminate={!transferring}
      style:width={transferring ? `${progress}%` : undefined}
    ></span>
  </span>
</span>

<style>
  .transfer {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    align-items: center;
    gap: 0.25rem 0.5rem;
    min-width: 0;
    color: var(--text-muted);
    font-size: 0.75rem;
    font-variant-numeric: tabular-nums;
  }
  [role='status'] {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .track {
    grid-column: 1 / -1;
    overflow: hidden;
    height: 0.35rem;
    border-radius: 1rem;
    background: color-mix(in srgb, var(--accent) 18%, var(--surface));
  }
  .track > span {
    display: block;
    height: 100%;
    border-radius: inherit;
    background: var(--accent);
  }
  .indeterminate {
    width: 40%;
    animation: slide 1s ease-in-out infinite alternate;
  }
  @keyframes slide {
    to {
      transform: translateX(150%);
    }
  }
  @media (prefers-reduced-motion: reduce) {
    .indeterminate {
      animation: none;
      transform: translateX(75%);
    }
  }
</style>
