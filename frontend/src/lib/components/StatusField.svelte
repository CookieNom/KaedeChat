<script lang="ts">
  import { tick } from 'svelte';
  import EmojiPicker from './EmojiPicker.svelte';
  import Icon from './Icon.svelte';
  import {
    MAX_STATUS_DURATION_MINUTES,
    minutesUntilEndOfToday,
    splitStatus,
    statusClock
  } from '$lib/chat/status';
  import { activeLocale, t } from '$lib/ui/locale';

  type ClearChoice = '-1' | 'none' | '30' | '60' | '240' | 'today' | 'custom';
  type CustomMode = 'duration' | 'time';
  type DurationUnit = 'minutes' | 'hours' | 'days';

  const UNIT_FACTORS: Record<DurationUnit, number> = {
    minutes: 1,
    hours: 60,
    days: 1440
  };
  const UNIT_MAX: Record<DurationUnit, number> = {
    minutes: MAX_STATUS_DURATION_MINUTES,
    hours: 168,
    days: 7
  };

  let {
    value = $bindable(),
    minutes = $bindable(),
    invalidReason = $bindable(''),
    disabled = false,
    expires = null
  }: {
    value: string;
    minutes: number | null;
    invalidReason?: string;
    disabled?: boolean;
    expires?: string | null;
  } = $props();

  let picking = $state(false);
  const id = $props.id();
  const clearId = `${id}-clear`;
  let emoji = $state('');
  let text = $state('');
  let last = '';

  function choiceFromMinutes(next: number | null, hasExpires: boolean): ClearChoice {
    if (next === -1 && hasExpires) return '-1';
    if (next === null || next === -1) return 'none';
    if (next === 30) return '30';
    if (next === 60) return '60';
    if (next === 240) return '240';
    return 'custom';
  }

  let choice = $state<ClearChoice>('none');
  let textareaEl = $state<HTMLTextAreaElement>();
  let customPanel = $state<HTMLDivElement>();
  let customMode = $state<CustomMode>('duration');
  let customAmount = $state('2');
  let customUnit = $state<DurationUnit>('hours');
  let selectedDay = $state(0);
  let customTime = $state('17:00');
  let customSeeded = false;
  let lastMinutes: number | null | undefined;

  function seedTimeFromTarget(targetMs: number, baseNowMs: number) {
    const minTarget = baseNowMs + 60_000;
    const maxTarget = baseNowMs + MAX_STATUS_DURATION_MINUTES * 60_000;
    const clamped = Math.max(minTarget, Math.min(maxTarget, targetMs));
    const targetDate = new Date(clamped);
    selectedDay = new Date(
      targetDate.getFullYear(),
      targetDate.getMonth(),
      targetDate.getDate()
    ).getTime();
    customTime = `${String(targetDate.getHours()).padStart(2, '0')}:${String(targetDate.getMinutes()).padStart(2, '0')}`;
  }

  function seedCustomFromMinutes(nextMinutes: number, nowMs = Date.now()) {
    if (nextMinutes >= 1440 && nextMinutes % 1440 === 0) {
      customUnit = 'days';
      customAmount = String(nextMinutes / 1440);
    } else if (nextMinutes >= 60 && nextMinutes % 60 === 0) {
      customUnit = 'hours';
      customAmount = String(nextMinutes / 60);
    } else {
      customUnit = 'minutes';
      customAmount = String(nextMinutes);
    }
    seedTimeFromTarget(nowMs + nextMinutes * 60_000, nowMs);
    customSeeded = true;
  }

  function formatRelativeMinutes(totalMinutes: number): string {
    const days = Math.floor(totalMinutes / 1440);
    const hours = Math.floor((totalMinutes % 1440) / 60);
    const mins = totalMinutes % 60;
    const parts: string[] = [];
    if (days > 0) parts.push($t('status_days', { days }));
    if (hours > 0) parts.push($t('status_hours', { hours }));
    if (mins > 0) parts.push($t('status_minutes', { mins }));
    return parts.join(' ');
  }

  function formatClearTimestamp(targetMs: number, nowMs: number): string {
    const now = new Date(nowMs);
    const target = new Date(targetMs);
    const nowStart = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
    const targetStart = new Date(
      target.getFullYear(),
      target.getMonth(),
      target.getDate()
    ).getTime();
    const dayDiff = Math.round((targetStart - nowStart) / 86_400_000);
    const timeLabel = target.toLocaleTimeString($activeLocale, {
      hour: 'numeric',
      minute: '2-digit'
    });
    if (dayDiff === 0) return $t('status_clears_today', { time: timeLabel });
    if (dayDiff === 1) return $t('status_clears_tomorrow', { time: timeLabel });
    const dateLabel = target.toLocaleDateString($activeLocale, {
      weekday: 'short',
      month: 'short',
      day: 'numeric'
    });
    return $t('status_clears_on', { date: dateLabel, time: timeLabel });
  }

  function evaluateCustom(nowMs: number): { minutes: number; error: string; summary: string } {
    if (customMode === 'duration') {
      const trimmed = customAmount.trim();
      if (!/^\d+$/.test(trimmed) || Number(trimmed) < 1) {
        return { minutes: 0, error: $t('status_min_duration'), summary: '' };
      }
      const amount = Number(trimmed);
      const total = amount * UNIT_FACTORS[customUnit];
      if (total > MAX_STATUS_DURATION_MINUTES) {
        const error =
          customUnit === 'days'
            ? $t('status_max_days')
            : customUnit === 'hours'
              ? $t('status_max_hours')
              : $t('status_max_minutes');
        return { minutes: 0, error, summary: '' };
      }
      return {
        minutes: total,
        error: '',
        summary: formatClearTimestamp(nowMs + total * 60_000, nowMs)
      };
    }

    const match = /^(\d{2}):(\d{2})$/.exec(customTime);
    if (!match) {
      return { minutes: 0, error: $t('status_invalid_time'), summary: '' };
    }
    // Anchor a specific time to its calendar date even if the editor stays open past midnight.
    const day = new Date(selectedDay);
    const target = new Date(
      day.getFullYear(),
      day.getMonth(),
      day.getDate(),
      Number(match[1]),
      Number(match[2]),
      0,
      0
    );
    if (target.getHours() !== Number(match[1]) || target.getMinutes() !== Number(match[2])) {
      return { minutes: 0, error: $t('status_invalid_time'), summary: '' };
    }
    const diff = Math.ceil((target.getTime() - nowMs) / 60_000);
    if (diff < 1) {
      return { minutes: 0, error: $t('status_future_time'), summary: '' };
    }
    if (diff > MAX_STATUS_DURATION_MINUTES) {
      return { minutes: 0, error: $t('status_within_week'), summary: '' };
    }
    return {
      minutes: diff,
      error: '',
      summary: $t('status_clears_in', { duration: formatRelativeMinutes(diff) })
    };
  }

  const dayOptions = $derived.by(() => {
    const base = new Date($statusClock);
    return Array.from({ length: 8 }, (_, offset) => {
      const date = new Date(base.getFullYear(), base.getMonth(), base.getDate() + offset);
      const label =
        offset === 0
          ? $t('status_today')
          : offset === 1
            ? $t('status_tomorrow')
            : date.toLocaleDateString($activeLocale, {
                weekday: 'short',
                month: 'short',
                day: 'numeric'
              });
      return { offset, label, timestamp: date.getTime() };
    });
  });

  const parsedDurationAmount = $derived(
    /^\d+$/.test(customAmount.trim()) ? Number(customAmount.trim()) : 0
  );
  const maxForCurrentUnit = $derived(UNIT_MAX[customUnit]);
  const customEvaluation = $derived(evaluateCustom($statusClock));

  function writeOutput(nextMinutes: number | null, nextError = '') {
    lastMinutes = nextMinutes;
    if (minutes !== nextMinutes) minutes = nextMinutes;
    if (invalidReason !== nextError) invalidReason = nextError;
  }

  function syncOutputs(nowMs = $statusClock) {
    if (!value.trim()) {
      if (choice !== 'none') choice = 'none';
      writeOutput(null, '');
      return;
    }
    if (choice === '-1') {
      if (!expires) {
        choice = 'none';
        writeOutput(null, '');
      } else {
        writeOutput(-1, '');
      }
      return;
    }
    if (choice === 'none') {
      writeOutput(null, '');
      return;
    }
    if (choice === '30' || choice === '60' || choice === '240') {
      writeOutput(Number(choice), '');
      return;
    }
    if (choice === 'today') {
      writeOutput(minutesUntilEndOfToday(nowMs), '');
      return;
    }
    const evaluated = evaluateCustom(nowMs);
    writeOutput(evaluated.minutes, evaluated.error);
  }

  function syncTextareaHeight() {
    if (!textareaEl) return;
    textareaEl.style.height = 'auto';
    textareaEl.style.height = `${Math.min(textareaEl.scrollHeight, 108)}px`;
  }

  $effect(() => {
    if (value !== last) {
      last = value;
      ({ emoji, text } = splitStatus(value));
    }
  });

  $effect(() => {
    void text;
    void tick().then(syncTextareaHeight);
  });

  $effect(() => {
    const nowMs = $statusClock;
    if (minutes !== lastMinutes) {
      lastMinutes = minutes;
      const mapped = choiceFromMinutes(minutes, Boolean(expires));
      if (mapped === 'custom') {
        if (
          choice !== 'today' &&
          choice !== 'custom' &&
          typeof minutes === 'number' &&
          minutes > 0
        ) {
          choice = 'custom';
          seedCustomFromMinutes(minutes, nowMs);
        }
      } else {
        choice = mapped;
      }
    }
    syncOutputs(nowMs);
  });

  function update() {
    last = value = [emoji, text].filter(Boolean).join(' ');
    if (!value.trim()) {
      choice = 'none';
      writeOutput(null, '');
    } else {
      syncOutputs();
    }
  }

  function clearStatus() {
    if (disabled) return;
    emoji = '';
    text = '';
    picking = false;
    update();
    textareaEl?.focus();
  }

  async function revealCustomPanel() {
    await tick();
    customPanel?.scrollIntoView?.({ block: 'nearest' });
  }

  function selectChoice(next: ClearChoice) {
    choice = next;
    if (next === 'custom' && !customSeeded) {
      const nowMs = $statusClock;
      const existingExpiryMs = expires ? Date.parse(expires) : Number.NaN;
      const remaining = Math.ceil((existingExpiryMs - nowMs) / 60_000);
      seedCustomFromMinutes(
        remaining > 0 && remaining <= MAX_STATUS_DURATION_MINUTES ? remaining : 120,
        nowMs
      );
    }
    syncOutputs();
    if (next === 'custom') void revealCustomPanel();
  }

  function switchCustomMode(nextMode: CustomMode) {
    if (customMode === nextMode) return;
    const nowMs = $statusClock;
    if (nextMode === 'duration') {
      const current = evaluateCustom(nowMs);
      if (current.minutes > 0) seedCustomFromMinutes(current.minutes, nowMs);
    } else {
      const current = evaluateCustom(nowMs);
      if (current.minutes > 0) {
        seedTimeFromTarget(nowMs + current.minutes * 60_000, nowMs);
      }
    }
    customMode = nextMode;
    syncOutputs(nowMs);
    void revealCustomPanel();
  }

  function stepAmount(delta: number) {
    const max = UNIT_MAX[customUnit];
    const current = /^\d+$/.test(customAmount.trim()) ? Number(customAmount.trim()) : 1;
    const next = Math.max(1, Math.min(max, current + delta));
    customAmount = String(next);
    syncOutputs();
  }

  function selectUnit(nextUnit: DurationUnit) {
    customUnit = nextUnit;
    const max = UNIT_MAX[nextUnit];
    if (/^\d+$/.test(customAmount.trim())) {
      const current = Number(customAmount.trim());
      if (current > max) customAmount = String(max);
      else if (current < 1) customAmount = '1';
    }
    syncOutputs();
  }
</script>

<div class="status-field">
  <label class="field-count" for={id}>
    <span>{$t('ui_custom_status_ad05b1c0')}</span>
    <small class:over-limit={value.length > 128}>{value.length}/128</small>
  </label>
  <div class="status-box" class:is-disabled={disabled}>
    <div class="entry">
      <button
        type="button"
        class="emoji-btn"
        aria-label={$t('status_emoji')}
        title={$t('status_emoji')}
        aria-expanded={picking}
        {disabled}
        onclick={() => (picking = !picking)}>{emoji || '☺'}</button
      >
      <textarea
        bind:this={textareaEl}
        {id}
        autocomplete="off"
        rows="1"
        placeholder={$t('status_placeholder')}
        {disabled}
        value={text}
        oninput={(event) => {
          text = event.currentTarget.value;
          update();
          syncTextareaHeight();
        }}
        maxlength={128 - (emoji ? emoji.length + 1 : 0)}></textarea>
      {#if emoji || text}
        <button
          type="button"
          class="clear-btn"
          aria-label={$t('profile_clear_status')}
          title={$t('profile_clear_status')}
          {disabled}
          onclick={clearStatus}
        >
          <Icon name="x" size={16} />
        </button>
      {/if}
    </div>

    <div class="duration-row">
      <label class="duration-label" for={clearId}>
        <Icon name="clock" size={14} />
        <span>{$t('status_clear_after')}</span>
      </label>
      <div class="select-wrap clear-select">
        <select
          id={clearId}
          value={choice}
          disabled={disabled || !value.trim()}
          onchange={(event) => selectChoice(event.currentTarget.value as ClearChoice)}
        >
          {#if expires}<option value="-1"
              >{$t('status_keep_until', {
                time: new Date(expires).toLocaleString($activeLocale, {
                  month: 'short',
                  day: 'numeric',
                  hour: 'numeric',
                  minute: '2-digit'
                })
              })}</option
            >{/if}
          <option value="none">{$t('status_keep')}</option>
          <option value="30">{$t('ui_30_minutes_f01a042b')}</option>
          <option value="60">{$t('ui_1_hour_f8b8883f')}</option>
          <option value="240">{$t('ui_4_hours_e5bc9927')}</option>
          <option value="today">{$t('status_today')}</option>
          <option value="custom">{$t('ui_custom_494ca78f')}</option>
        </select>
        <span class="select-chevron" aria-hidden="true">
          <Icon name="chevron-down" size={14} />
        </span>
      </div>
    </div>

    {#if choice === 'custom' && value.trim()}
      <div
        bind:this={customPanel}
        class="custom-panel"
        role="group"
        aria-label={$t('status_custom_clear')}
      >
        <div class="custom-mode-tabs" role="tablist" aria-label={$t('status_custom_mode')}>
          <button
            type="button"
            role="tab"
            aria-selected={customMode === 'duration'}
            class:active={customMode === 'duration'}
            {disabled}
            onclick={() => switchCustomMode('duration')}
          >
            {$t('ui_duration_4fc52a3c')}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={customMode === 'time'}
            class:active={customMode === 'time'}
            {disabled}
            onclick={() => switchCustomMode('time')}
          >
            {$t('status_specific')}
          </button>
        </div>

        {#if customMode === 'duration'}
          <div class="custom-controls-row">
            <div class="stepper">
              <button
                type="button"
                class="step-btn"
                aria-label={$t('status_decrease')}
                disabled={disabled || parsedDurationAmount <= 1}
                onclick={() => stepAmount(-1)}>−</button
              >
              <input
                type="number"
                inputmode="numeric"
                min="1"
                max={maxForCurrentUnit}
                aria-label={$t('status_amount')}
                {disabled}
                value={customAmount}
                oninput={(event) => {
                  customAmount = event.currentTarget.value;
                  syncOutputs();
                }}
              />
              <button
                type="button"
                class="step-btn"
                aria-label={$t('status_increase')}
                disabled={disabled || parsedDurationAmount >= maxForCurrentUnit}
                onclick={() => stepAmount(1)}>+</button
              >
            </div>
            <div class="select-wrap unit-select">
              <select
                aria-label={$t('status_unit')}
                value={customUnit}
                {disabled}
                onchange={(event) => selectUnit(event.currentTarget.value as DurationUnit)}
              >
                <option value="minutes"
                  >{$t('status_unit_minutes', { count: parsedDurationAmount })}</option
                >
                <option value="hours"
                  >{$t('status_unit_hours', { count: parsedDurationAmount })}</option
                >
                <option value="days"
                  >{$t('status_unit_days', { count: parsedDurationAmount })}</option
                >
              </select>
              <span class="select-chevron" aria-hidden="true">
                <Icon name="chevron-down" size={14} />
              </span>
            </div>
          </div>
        {:else}
          <div class="custom-controls-row">
            <div class="select-wrap day-select">
              <select
                aria-label={$t('status_clear_day')}
                value={String(dayOptions.findIndex((day) => day.timestamp === selectedDay))}
                {disabled}
                onchange={(event) => {
                  selectedDay = dayOptions[Number(event.currentTarget.value)].timestamp;
                  syncOutputs();
                }}
              >
                {#each dayOptions as day (day.offset)}
                  <option value={String(day.offset)}>{day.label}</option>
                {/each}
              </select>
              <span class="select-chevron" aria-hidden="true">
                <Icon name="chevron-down" size={14} />
              </span>
            </div>
            <input
              class="time-input"
              type="time"
              aria-label={$t('status_clear_time')}
              {disabled}
              value={customTime}
              oninput={(event) => {
                customTime = event.currentTarget.value;
                syncOutputs();
              }}
            />
          </div>
        {/if}

        {#if customEvaluation.error}
          <p class="custom-hint error" role="alert">{customEvaluation.error}</p>
        {:else if customEvaluation.summary}
          <p class="custom-hint">
            <Icon name="clock" size={13} />
            <span>{customEvaluation.summary}</span>
          </p>
        {/if}
      </div>
    {/if}
  </div>

  {#if picking}
    <EmojiPicker
      inline
      onSelect={(item) => {
        if (disabled) return;
        emoji = item;
        update();
        picking = false;
      }}
      onClose={() => (picking = false)}
    />
  {/if}
  {#if value.length > 128}<small class="length-alert" role="alert"
      >{$t('settings_status_too_long')}</small
    >{/if}
</div>

<style>
  .status-field {
    display: grid;
    gap: var(--space-xs);
    min-width: 0;
  }
  .field-count small.over-limit {
    color: var(--danger);
    font-weight: var(--weight-semibold);
  }
  .status-box {
    display: grid;
    min-width: 0;
    background: var(--surface-subtle);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    overflow: hidden;
    transition: border-color 120ms ease;
  }
  .status-box:hover:not(.is-disabled) {
    border-color: var(--line-strong);
  }
  .status-box:focus-within {
    border-color: var(--accent);
  }
  .entry {
    display: flex;
    align-items: flex-start;
    gap: 6px;
    padding: 5px 6px;
    min-width: 0;
  }
  .emoji-btn,
  .clear-btn {
    flex: 0 0 auto;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 34px;
    height: 34px;
    min-height: 34px;
    padding: 0;
    border: 1px solid transparent;
    border-radius: 8px;
    background: transparent;
    cursor: pointer;
    transition:
      background-color 120ms ease,
      border-color 120ms ease,
      color 120ms ease;
  }
  .emoji-btn {
    color: var(--text-soft);
    font-size: 1.2rem;
    line-height: 1;
  }
  .emoji-btn[aria-expanded='true'] {
    background: var(--surface-hover);
    border-color: var(--line);
    color: var(--text);
  }
  .clear-btn {
    color: var(--text-muted);
  }
  .emoji-btn:hover:not(:disabled),
  .clear-btn:hover:not(:disabled) {
    background: var(--surface-hover);
    color: var(--text);
  }
  .emoji-btn:disabled,
  .clear-btn:disabled {
    opacity: 0.45;
    cursor: not-allowed;
  }
  .entry textarea {
    resize: none;
    field-sizing: content;
    padding: 6.5px 2px;
    min-height: 34px;
    max-height: 108px;
    overflow-y: auto;
    flex: 1;
    min-width: 0;
    background: transparent;
    border: 0;
    border-radius: 0;
    outline: none;
    box-shadow: none;
    color: var(--text);
    font: inherit;
    font-size: 0.9rem;
    font-weight: 400;
    line-height: 1.45;
  }
  .length-alert {
    color: var(--danger);
    font-size: 0.76rem;
    font-weight: 500;
  }
  .duration-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 6px 8px 6px 12px;
    border-top: 1px solid var(--line-soft);
    background: var(--surface);
  }
  .duration-label {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    color: var(--text-muted);
    font-size: 0.8rem;
    font-weight: 500;
    line-height: 1.2;
  }
  .select-wrap {
    position: relative;
    display: inline-flex;
    align-items: center;
    min-width: 0;
    max-width: 100%;
  }
  .select-wrap select {
    appearance: none;
    width: 100%;
    min-height: 32px;
    height: 32px;
    border-radius: 8px;
    color: var(--text);
    background: var(--surface-subtle);
    border: 1px solid var(--line);
    padding: 4px 28px 4px 10px;
    font: inherit;
    font-size: 0.8rem;
    font-weight: 500;
    line-height: 1.25;
    cursor: pointer;
    transition:
      border-color 120ms ease,
      background-color 120ms ease;
  }
  .clear-select select {
    width: auto;
  }
  .select-wrap select:hover:not(:disabled) {
    border-color: var(--line-strong);
    background: var(--surface-hover);
  }
  .select-wrap select:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }
  .select-chevron {
    position: absolute;
    right: 8px;
    display: inline-flex;
    align-items: center;
    color: var(--text-muted);
    pointer-events: none;
  }
  .custom-panel {
    display: grid;
    gap: 9px;
    padding: 10px 12px;
    border-top: 1px solid var(--line-soft);
    background: var(--surface-subtle);
  }
  :global(.settings-content) .custom-panel {
    scroll-margin-block: 5rem 6rem;
  }
  .custom-mode-tabs {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 3px;
    padding: 3px;
    border-radius: 9px;
    background: var(--surface);
    border: 1px solid var(--line-soft);
  }
  .custom-mode-tabs button {
    min-height: 30px;
    padding: 4px 8px;
    border: 0;
    border-radius: 6px;
    background: transparent;
    color: var(--text-muted);
    font: inherit;
    font-size: 0.78rem;
    font-weight: 600;
    cursor: pointer;
    transition:
      background-color 120ms ease,
      color 120ms ease,
      box-shadow 120ms ease;
  }
  .custom-mode-tabs button:hover:not(:disabled):not(.active) {
    color: var(--text);
  }
  .custom-mode-tabs button.active {
    background: var(--surface-raised);
    color: var(--text);
    box-shadow: var(--shadow-sm);
  }
  .custom-controls-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }
  .stepper {
    display: inline-grid;
    grid-template-columns: 34px 52px 34px;
    align-items: stretch;
    height: 38px;
    border: 1px solid var(--line);
    border-radius: 10px;
    background: var(--surface-raised);
    overflow: hidden;
    flex: 0 0 auto;
    transition: border-color 120ms ease;
  }
  .stepper:focus-within {
    border-color: var(--accent);
  }
  .step-btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    min-height: 0;
    height: 100%;
    padding: 0;
    border: 0;
    border-radius: 0;
    background: transparent;
    color: var(--text-soft);
    font-size: 1rem;
    font-weight: 600;
    line-height: 1;
    cursor: pointer;
    transition:
      background-color 120ms ease,
      color 120ms ease;
  }
  .step-btn:hover:not(:disabled) {
    background: var(--surface-hover);
    color: var(--text);
  }
  .step-btn:disabled {
    opacity: 0.4;
    cursor: not-allowed;
  }
  .stepper input {
    appearance: textfield;
    width: 100%;
    min-width: 0;
    min-height: 0;
    height: 100%;
    padding: 0 4px;
    border: 0;
    border-inline: 1px solid var(--line-soft);
    border-radius: 0;
    background: transparent;
    color: var(--text);
    font: inherit;
    font-size: 0.85rem;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    text-align: center;
    outline: none;
  }
  .stepper input::-webkit-inner-spin-button,
  .stepper input::-webkit-outer-spin-button {
    -webkit-appearance: none;
    margin: 0;
  }
  .unit-select {
    flex: 1 1 112px;
  }
  .day-select {
    flex: 1.2 1 124px;
  }
  .custom-panel .select-wrap select {
    min-height: 38px;
    height: 38px;
    border-radius: 10px;
    padding: 6px 30px 6px 11px;
    font-size: 0.84rem;
    background: var(--surface-raised);
  }
  .custom-panel .select-wrap select:hover:not(:disabled) {
    background: var(--surface-hover);
  }
  .time-input {
    flex: 1 1 112px;
    min-width: 0;
    width: auto;
    min-height: 38px;
    height: 38px;
    padding: 6px 10px;
    border: 1px solid var(--line);
    border-radius: 10px;
    background: var(--surface-raised);
    color: var(--text);
    font: inherit;
    font-size: 0.84rem;
    font-weight: 500;
    font-variant-numeric: tabular-nums;
    transition:
      border-color 120ms ease,
      background-color 120ms ease;
  }
  .time-input:hover:not(:disabled) {
    border-color: var(--line-strong);
  }
  .custom-hint {
    display: flex;
    align-items: center;
    gap: 6px;
    margin: 0;
    color: var(--text-muted);
    font-size: 0.76rem;
    font-weight: 500;
    line-height: 1.35;
  }
  .custom-hint.error {
    color: var(--danger);
  }
  .status-field :global(.emoji-picker.inline) {
    max-width: 100%;
    width: 100%;
    height: min(340px, 50dvh);
    box-shadow: none;
  }
</style>
