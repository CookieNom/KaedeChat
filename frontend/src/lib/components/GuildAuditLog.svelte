<script lang="ts">
  import { t } from '$lib/ui/locale';

  import { SvelteMap } from 'svelte/reactivity';

  import { api, userErrorMessage } from '$lib/api/client';
  import {
    AUDIT_ACTION_OPTIONS,
    auditActionFilterValue,
    auditActionLabel,
    auditActorName,
    auditActorRef,
    auditChangeRows,
    auditLogQueryString,
    auditSummary,
    auditTargetName,
    canonicalAuditActorRef,
    parseAuditActionFilter,
    type AuditActionOption,
    type AuditLogEntry
  } from '$lib/chat/audit';
  import { entityRef } from '$lib/chat/refs';
  import type { Guild, GuildMemberSummary } from '$lib/chat/types';
  import { userDisplayName } from '$lib/chat/users';
  import { formatDateTime, preferredLocale } from '$lib/ui/locale';
  import GuildMemberPicker from './GuildMemberPicker.svelte';
  import Icon from './Icon.svelte';

  let { guild, members }: { guild: Guild; members: GuildMemberSummary[] } = $props();

  let entries = $state.raw<AuditLogEntry[]>([]);
  let loading = $state(false);
  let loadingMore = $state(false);
  let error = $state('');
  let hasMore = $state(true);
  let actorFilter = $state('');
  let viewport = $state<HTMLDivElement>();
  let moreButton = $state<HTMLButtonElement>();
  const day = new Intl.DateTimeFormat(preferredLocale(), { dateStyle: 'long' });
  const time = new Intl.DateTimeFormat(preferredLocale(), { timeStyle: 'short' });

  $effect(() => {
    if (
      !viewport ||
      !moreButton ||
      loadingMore ||
      error ||
      typeof IntersectionObserver === 'undefined'
    )
      return;
    const observer = new IntersectionObserver(
      ([entry]) => {
        if (entry.isIntersecting) void loadEntries(true);
      },
      { root: viewport, rootMargin: '0px 0px 280px' }
    );
    observer.observe(moreButton);
    return () => observer.disconnect();
  });

  let actionFilter = $state('');
  let loadedQuery = $state('');
  let requestSerial = 0;

  function actorName(member: GuildMemberSummary): string {
    return member.nickname?.trim() || userDisplayName(member.user);
  }

  const actorOptions = $derived.by(() => {
    const available = new SvelteMap<string, { value: string; label: string }>();
    for (const member of members) {
      available.set(entityRef(member.user), {
        value: entityRef(member.user),
        label: actorName(member)
      });
    }
    for (const entry of entries) {
      const ref = auditActorRef(entry);
      if (!available.has(ref)) {
        available.set(ref, { value: ref, label: auditActorName(entry, members) });
      }
    }
    if (actorFilter && !available.has(actorFilter)) {
      available.set(actorFilter, { value: actorFilter, label: actorFilter });
    }
    return [...available.values()].sort((a, b) => a.label.localeCompare(b.label));
  });

  const actions = $derived.by(() => {
    const available = new SvelteMap<string, AuditActionOption>(
      AUDIT_ACTION_OPTIONS.map((option) => [auditActionFilterValue(option), option])
    );
    for (const entry of entries) {
      const key = auditActionFilterValue(entry);
      if (!available.has(key)) {
        available.set(key, {
          action_type: entry.action_type,
          target_type: entry.target_type,
          label: auditActionLabel(entry),
          verb: 'performed an action on'
        });
      }
    }
    return [...available.values()].sort((a, b) => a.label.localeCompare(b.label));
  });

  async function loadEntries(append: boolean): Promise<void> {
    if (append && (loading || loadingMore || !hasMore)) return;

    const existingEntries = entries;
    const selectedAction = parseAuditActionFilter(actionFilter);
    const query = auditLogQueryString({
      limit: 50,
      before: append && existingEntries.length ? existingEntries.at(-1)!.id : undefined,
      userId: actorFilter || undefined,
      actionType: selectedAction?.action_type,
      targetType: selectedAction?.target_type
    });
    const request = ++requestSerial;

    if (append) loadingMore = true;
    else loading = true;
    error = '';

    try {
      const page = await api<AuditLogEntry[]>(
        `/guilds/${encodeURIComponent(entityRef(guild))}/audit-logs?${query}`
      );
      if (request !== requestSerial) return;
      const merged = append ? [...existingEntries, ...page] : page;
      entries = [...new Map(merged.map((entry) => [entry.id, entry])).values()];
      hasMore = page.length === 50 && (!append || entries.length > existingEntries.length);
    } catch (caught) {
      if (request !== requestSerial) return;
      error = userErrorMessage(
        caught,
        $t('ui_could_not_load_the_guild_audit_log_try_again_8cb7433a')
      );
    } finally {
      if (request === requestSerial) {
        loading = false;
        loadingMore = false;
      }
    }
  }

  function refresh(): void {
    if (viewport) viewport.scrollTop = 0;
    entries = [];
    hasMore = true;
    void loadEntries(false);
  }

  $effect(() => {
    const currentGuild = entityRef(guild);
    const currentQuery = `${currentGuild}|${actorFilter}|${actionFilter}`;
    if (currentQuery === loadedQuery) return;

    loadedQuery = currentQuery;
    refresh();
  });
</script>

<div class="audit-toolbar">
  <div class="actor-picker">
    <span>{$t('ui_moderator_6748ec8b')}</span>
    <GuildMemberPicker
      guildRef={entityRef(guild)}
      staticOptions={actorOptions}
      value={actorFilter ? [actorFilter] : []}
      optional
      compact
      exactReference={canonicalAuditActorRef}
      searchPlaceholder={$t('ui_search_by_username_or_id_4f2f343e')}
      placeholder={$t('ui_everyone_da2e5dc5')}
      disabled={loading}
      onChange={(values) => (actorFilter = values[0] ?? '')}
    />
  </div>
  <label>
    <span>{$t('ui_action_64cff131')}</span>
    <select
      bind:value={actionFilter}
      disabled={loading}
      aria-label={$t('ui_filter_by_action_ef58fbae')}
    >
      <option value="">{$t('ui_all_actions_83140cf1')}</option>
      {#each actions as action (auditActionFilterValue(action))}
        <option value={auditActionFilterValue(action)}>{action.label}</option>
      {/each}
    </select>
  </label>
  <button class="audit-refresh" type="button" disabled={loading || loadingMore} onclick={refresh}>
    <svg
      width="16"
      height="16"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      stroke-width="2"
      stroke-linecap="round"
      stroke-linejoin="round"
      aria-hidden="true"
      ><path
        d="M21 4v6h-6M3 20v-6h6M4 9a8.5 8.5 0 0 1 14-3l3 4M20 15a8.5 8.5 0 0 1-14 3l-3-4"
      /></svg
    >{loading ? $t('ui_loading_ba3bbbe1') : $t('ui_refresh_0e916101')}
  </button>
</div>

<div class="audit-viewport" bind:this={viewport}>
  {#if loading && !entries.length}
    <p class="audit-state" role="status">{$t('ui_loading_audit_log_e3ee9c3d')}</p>
  {:else if error && !entries.length}
    <div class="audit-state">
      <Icon name="shield" size={24} />
      <strong>{$t('ui_audit_log_unavailable_7655b953')}</strong>
      <span role="alert">{error}</span>
      <button type="button" onclick={refresh}>{$t('ui_try_again_d8b8392e')}</button>
    </div>
  {:else if !entries.length}
    <div class="audit-state">
      <Icon name="shield" size={24} />
      <strong
        >{actorFilter || actionFilter
          ? $t('ui_no_matching_audit_entries_5458c341')
          : $t('ui_no_audit_entries_yet_093cd309')}</strong
      >
      <span
        >{actorFilter || actionFilter
          ? $t('ui_try_another_moderator_or_action_6f43cc2c')
          : $t('ui_administrative_actions_will_appear_here_77cb8226')}</span
      >
    </div>
  {:else}
    <div class="audit-list" aria-busy={loadingMore}>
      {#each entries as entry, index (entry.id)}
        {@const date = new Date(entry.created_at)}
        {@const joined = entry.action_type === 1000}
        {@const removed = [20, 21, 22].includes(entry.action_type)}
        {#if !index || date.toDateString() !== new Date(entries[index - 1].created_at).toDateString()}
          <h2>{day.format(date)}</h2>
        {/if}
        {@const actor = auditActorName(entry, members)}
        {@const target = auditTargetName(entry, guild, members)}
        <article class="audit-entry">
          <span class="audit-icon" class:joined class:removed aria-hidden="true">
            <Icon
              name={joined
                ? 'user-plus'
                : removed || entry.action_type === 1001
                  ? 'user-minus'
                  : entry.target_type === 'invite'
                    ? 'mail'
                    : entry.target_type?.startsWith('channel')
                      ? 'hash'
                      : entry.target_type === 'role'
                        ? 'key'
                        : 'shield'}
              size={17}
            />
          </span>
          <div class="audit-copy">
            <div class="audit-title">
              <strong>{auditActionLabel(entry)}</strong>
              <time datetime={entry.created_at} title={formatDateTime(entry.created_at)}
                >{time.format(date)}</time
              >
            </div>
            <p>{auditSummary(actor, entry, target)}</p>
            {#if entry.reason}<blockquote>
                {$t('ui_reason_value0_0e8a3391', { value0: String(entry.reason) })}
              </blockquote>{/if}
            {#if entry.changes.length}
              <details>
                <summary>{$t('reports_details')} ({entry.changes.length})</summary>
                <dl>
                  {#each auditChangeRows(entry, guild) as row, i (i)}
                    <div>
                      <dt>{row.label}</dt>
                      <dd>{row.description}</dd>
                    </div>
                  {/each}
                </dl>
              </details>
            {/if}
          </div>
        </article>
      {/each}
    </div>
    {#if error}
      <div class="audit-error" role="alert">
        <span>{error}</span>
        <button type="button" onclick={() => void loadEntries(true)}
          >{$t('ui_try_again_d8b8392e')}</button
        >
      </div>
    {:else if hasMore}
      <button
        bind:this={moreButton}
        class="load-more"
        type="button"
        disabled={loading || loadingMore}
        onclick={() => void loadEntries(true)}
        >{loadingMore
          ? $t('ui_loading_older_entries_b84f0b00')
          : $t('ui_load_older_entries_79069c83')}</button
      >
    {/if}
  {/if}
</div>

<style>
  .audit-toolbar {
    display: grid;
    grid-template-columns: minmax(0, 1.3fr) minmax(0, 1fr) auto;
    align-items: start;
    gap: 0.75rem;
    margin-bottom: 1rem;
    flex: none;
  }
  .actor-picker,
  label {
    display: grid;
    gap: 0.35rem;
    min-width: 0;
    grid-template-columns: minmax(0, 1fr);
    overflow-wrap: anywhere;
  }
  .actor-picker > span,
  label > span {
    color: var(--text-soft);
    font-size: 0.8rem;
    line-height: 1.25rem;
    font-weight: 600;
  }
  select,
  button,
  .actor-picker :global(input) {
    min-width: 0;
    min-height: 2.6rem;
    padding: 0.5rem 0.75rem;
    border: 1px solid var(--line);
    border-radius: 0.55rem;
    background: var(--surface-raised);
    color: var(--text);
    font: inherit;
    font-size: 0.875rem;
  }
  button,
  select,
  summary {
    cursor: pointer;
  }
  button:hover:enabled,
  select:hover:enabled {
    background: var(--surface-hover);
  }
  .audit-refresh {
    margin-top: 1.6rem;
    display: flex;
    align-items: center;
    gap: 0.5rem;
    justify-content: center;
    font-weight: 600;
  }
  .audit-viewport {
    flex: 1;
    overflow-y: auto;
    overscroll-behavior: contain;
    scrollbar-width: thin;
    border: 1px solid var(--line);
    border-radius: 0.85rem;
    background: var(--surface);
    font-size: 0.875rem;
    line-height: 1.45;
  }
  h2 {
    position: sticky;
    top: 0;
    z-index: 1;
    margin: 0;
    padding: 0.65rem 1.15rem;
    font-size: 0.8rem;
    font-weight: 600;
    color: var(--text-soft);
    background: var(--surface-raised);
    border-bottom: 1px solid var(--line-soft);
  }
  .audit-entry {
    content-visibility: auto;
    contain-intrinsic-block-size: auto 44px;
    display: grid;
    grid-template-columns: auto minmax(0, 1fr);
    gap: 0.8rem;
    padding: 0.95rem 1.15rem;
    overflow-wrap: anywhere;
  }
  .audit-entry + .audit-entry {
    border-top: 1px solid var(--line-soft);
  }
  .audit-icon {
    display: grid;
    place-items: center;
    width: 2.15rem;
    height: 2.15rem;
    border-radius: 50%;
    color: var(--accent-text);
    background: var(--accent-soft);
  }
  .joined,
  .removed {
    background: color-mix(in srgb, currentColor 12%, transparent);
  }
  .joined {
    color: var(--success, #26a269);
  }
  .removed {
    color: var(--danger);
  }
  .audit-title {
    display: flex;
    justify-content: space-between;
    gap: 0.65rem;
  }
  time {
    flex: none;
    font-size: 0.78rem;
    font-variant-numeric: tabular-nums;
    color: var(--text-muted);
  }
  .audit-copy p {
    color: var(--text-soft);
    margin: 0.15rem 0 0;
  }
  blockquote {
    margin: 0.5rem 0 0;
    padding-left: 0.7rem;
    border-left: 2px solid var(--accent);
    color: var(--text-soft);
  }
  summary {
    width: fit-content;
    padding: 0.4rem 0;
    font-size: 0.8rem;
    color: var(--accent-text);
    font-weight: 600;
  }
  summary:hover {
    text-decoration: underline;
  }
  dl {
    margin: 0.2rem 0 0;
    background: var(--surface-raised);
    border-radius: 0.6rem;
    padding: 0.35rem 0.8rem;
    font-size: 0.82rem;
  }
  dl div {
    display: grid;
    grid-template-columns: minmax(7rem, 0.35fr) minmax(0, 1fr);
    gap: 0.6rem;
    padding: 0.45rem 0;
  }
  dl div + div {
    border-top: 1px solid var(--line);
  }
  dt {
    font-weight: 600;
  }
  dd {
    margin: 0;
    color: var(--text-soft);
  }
  .audit-state,
  .audit-error {
    display: flex;
    gap: 0.6rem;
    align-items: center;
    justify-content: center;
    min-height: 7rem;
    color: var(--text-muted);
  }
  .audit-error {
    min-height: auto;
    justify-content: space-between;
    margin: 0.75rem;
    flex-wrap: wrap;
    padding: 0.75rem;
    border: 1px solid color-mix(in srgb, var(--danger) 35%, var(--line-soft));
    border-radius: 0.65rem;
    background: color-mix(in srgb, var(--danger) 8%, var(--surface-raised));
  }
  .audit-state {
    flex-direction: column;
    text-align: center;
    padding: 1.5rem;
  }
  .load-more {
    display: block;
    margin: 1rem auto;
    cursor: pointer;
  }
  button:disabled,
  select:disabled {
    cursor: not-allowed;
    opacity: 0.6;
  }
  @container (max-width: 580px) {
    .audit-toolbar {
      grid-template-columns: minmax(0, 1fr) auto;
      gap: 0.5rem;
      margin-bottom: 0.7rem;
    }
    .actor-picker {
      grid-column: 1 / -1;
    }
    .actor-picker > span,
    label > span {
      display: none;
    }
    .audit-refresh {
      margin: 0;
    }
    .audit-entry {
      padding: 0.85rem;
      gap: 0.6rem;
    }
    h2 {
      padding-inline: 0.85rem;
    }
    dl div {
      grid-template-columns: minmax(0, 1fr);
      gap: 0.15rem;
    }
  }
</style>
