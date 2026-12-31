<script lang="ts">
  import { t } from '$lib/ui/locale';

  let {
    progress,
    filename = '',
    label = filename,
    updating = false,
    stage: explicitStage,
    stageLabel
  }: {
    progress: number;
    filename?: string;
    label?: string;
    updating?: boolean;
    stage?: 'preparing' | 'uploading' | 'scanning' | 'finalizing';
    stageLabel?: string;
  } = $props();

  const clampedProgress = $derived(
    Math.min(100, Math.max(0, Number.isFinite(progress) ? Math.round(progress) : 0))
  );
  const determinate = $derived(
    Boolean(explicitStage) || (!updating && clampedProgress > 0 && clampedProgress < 100)
  );
  const activePulse = $derived(
    explicitStage === 'preparing' ||
      explicitStage === 'scanning' ||
      explicitStage === 'finalizing' ||
      updating ||
      clampedProgress >= 100
  );
  const stageText = $derived(
    stageLabel
      ? stageLabel
      : explicitStage === 'preparing'
        ? 'Preparing…'
        : explicitStage === 'scanning'
          ? $t('ui_scanning_38d96da6')
          : explicitStage === 'finalizing'
            ? 'Applying…'
            : explicitStage === 'uploading'
              ? $t('ui_uploading_5ce44dd7')
              : updating
                ? $t('ui_updating_dfe40efe')
                : clampedProgress >= 100
                  ? $t('ui_processing_42074396')
                  : $t('ui_uploading_5ce44dd7')
  );
  const showPercent = $derived(
    explicitStage ? clampedProgress > 0 && clampedProgress < 100 : determinate
  );
</script>

<span class="transfer" class:staged={Boolean(explicitStage)} class:pulsing={activePulse}>
  <span class="status" role="status">
    <span class="dot" aria-hidden="true"></span>
    <span class="status-text">{stageText}{filename ? ` ${filename}` : ''}</span>
  </span>
  {#if showPercent}<span class="pct" aria-hidden="true">{clampedProgress}%</span>{/if}
  <span
    class="track"
    role="progressbar"
    aria-label={label || stageText}
    aria-valuemin={0}
    aria-valuemax={100}
    aria-valuenow={determinate ? clampedProgress : undefined}
  >
    <span
      class="fill"
      class:indeterminate={!determinate}
      class:shimmer={determinate && activePulse}
      style:width={determinate ? `${Math.max(4, clampedProgress)}%` : undefined}
    ></span>
  </span>
</span>

<style>
  .transfer {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    align-items: center;
    gap: 0.35rem 0.65rem;
    min-width: 0;
    color: var(--text-soft);
    font-size: 0.78rem;
    font-variant-numeric: tabular-nums;
  }
  .transfer.staged {
    padding: 0.6rem 0.75rem;
    border: 1px solid var(--line-soft);
    border-radius: 10px;
    background: var(--surface-subtle);
  }
  .status {
    display: flex;
    align-items: center;
    gap: 0.45rem;
    min-width: 0;
  }
  .status-text {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font-weight: var(--weight-medium);
  }
  .dot {
    width: 0.45rem;
    height: 0.45rem;
    flex: 0 0 auto;
    border-radius: 50%;
    background: var(--accent);
  }
  .pulsing .dot {
    animation: dot-pulse 1.2s ease-in-out infinite;
  }
  .pct {
    color: var(--text-muted);
    font-family: var(--font-mono);
    font-size: 0.72rem;
    font-weight: var(--weight-semibold);
  }
  .track {
    grid-column: 1 / -1;
    position: relative;
    overflow: hidden;
    height: 0.42rem;
    border-radius: 999px;
    background: color-mix(in srgb, var(--accent) 16%, var(--surface-hover));
  }
  .fill {
    display: block;
    height: 100%;
    border-radius: inherit;
    background: linear-gradient(
      90deg,
      var(--accent),
      color-mix(in srgb, var(--accent-hover) 82%, var(--warning))
    );
    transition: width 240ms ease;
  }
  .fill.shimmer {
    background-size: 200% 100%;
    background-image: linear-gradient(
      90deg,
      var(--accent) 0%,
      color-mix(in srgb, var(--accent-hover) 72%, var(--on-accent)) 50%,
      var(--accent) 100%
    );
    animation: shimmer 1.4s linear infinite;
  }
  .fill.indeterminate {
    width: 40%;
    animation: slide 1s ease-in-out infinite alternate;
  }
  @keyframes slide {
    to {
      transform: translateX(150%);
    }
  }
  @keyframes shimmer {
    from {
      background-position: 200% 0;
    }
    to {
      background-position: -200% 0;
    }
  }
  @keyframes dot-pulse {
    0%,
    100% {
      opacity: 1;
      transform: scale(1);
    }
    50% {
      opacity: 0.45;
      transform: scale(0.82);
    }
  }
  @media (prefers-reduced-motion: reduce) {
    .fill {
      transition: none;
    }
    .fill.shimmer,
    .pulsing .dot {
      animation: none;
    }
    .fill.indeterminate {
      animation: none;
      transform: translateX(75%);
    }
  }
</style>
