<script lang="ts">
  import { SvelteSet } from 'svelte/reactivity';
  import ConversationIcon from './ConversationIcon.svelte';
  import { t } from '$lib/ui/locale';

  import { api, userErrorMessage } from '$lib/api/client';
  import { guildMemberSearchPath, mergeGuildMemberPage } from '$lib/chat/members';
  import { entityRef } from '$lib/chat/refs';
  import type { Channel, GuildMemberSummary, UserSummary } from '$lib/chat/types';
  import { userDisplayName } from '$lib/chat/users';

  export interface StaticEntityOption {
    value: string;
    label: string;
    group?: string;
    channel?: Channel;
  }

  let {
    guildRef = null,
    fallbackUsers = [],
    staticOptions = [],
    value = [],
    multiple = false,
    maxValues = 1,
    optional = false,
    exactReference,
    compact = false,
    placeholder = $t('ui_choose_a_member_c6aaa720'),
    entityName = 'people',
    searchPlaceholder = 'Search by name or federated username',
    disabled = false,
    filterUser = () => true,
    onChange
  }: {
    guildRef?: string | null;
    fallbackUsers?: UserSummary[];
    staticOptions?: StaticEntityOption[];
    value?: string[];
    multiple?: boolean;
    maxValues?: number;
    optional?: boolean;
    exactReference?: (query: string) => string | null;
    compact?: boolean;
    placeholder?: string | null;
    entityName?: string;
    searchPlaceholder?: string;
    disabled?: boolean;
    filterUser?: (user: UserSummary) => boolean;
    onChange: (values: string[], users: UserSummary[]) => void;
  } = $props();

  let active = $state(false);
  let query = $state('');
  let results = $state<GuildMemberSummary[]>([]);
  let seen = $state<GuildMemberSummary[]>([]);
  let loading = $state(false);
  let loadingMore = $state(false);
  let hasMore = $state(false);
  let cursor = $state('');
  let error = $state('');
  let loadedGuildRef = '';
  let requestGeneration = 0;
  let pageController: AbortController | null = null;
  let picker = $state<HTMLDivElement | null>(null);
  let highlighted = $state(0);
  const memberResultsId = $props.id();
  const pageSize = 25;

  function userOption(user: UserSummary): StaticEntityOption {
    return {
      value: entityRef(user),
      label: `${userDisplayName(user)} · @${user.handle}`,
      group: 'Guild members'
    };
  }

  const options = $derived.by(() => {
    const needle = query.trim().toLowerCase();
    const users = (guildRef ? results.map((member) => member.user) : fallbackUsers).filter(
      (user) =>
        filterUser(user) &&
        (!needle ||
          `${userDisplayName(user)} ${user.handle} ${user.origin_domain}`
            .toLowerCase()
            .includes(needle))
    );
    const selected = new Set(value);
    const selectedFallbackUsers = fallbackUsers.filter(
      (user) => filterUser(user) && selected.has(entityRef(user))
    );
    const selectedUsers = seen.filter((member) => selected.has(entityRef(member.user)));
    const reference = exactReference?.(query);
    const candidates: StaticEntityOption[] = [
      ...(reference ? [{ value: reference, label: reference }] : []),
      ...staticOptions.filter(
        (option) => selected.has(option.value) || option.label.toLowerCase().includes(needle)
      ),
      ...selectedFallbackUsers.map(userOption),
      ...selectedUsers.map((item) => userOption(item.user)),
      ...users.map(userOption)
    ];
    for (const missing of value) {
      if (!candidates.some((option) => option.value === missing)) {
        candidates.push({
          value: missing,
          label: `Selected user · ${missing}`,
          group: 'Guild members'
        });
      }
    }
    const included = new SvelteSet<string>();
    return candidates.filter((option) => {
      if (included.has(option.value)) return false;
      included.add(option.value);
      return true;
    });
  });
  const availableOptions = $derived(options.filter((option) => !value.includes(option.value)));
  const selectedOptions = $derived(options.filter((option) => value.includes(option.value)));

  async function loadPage(
    targetGuild: string,
    search: string,
    after: string,
    append: boolean,
    generation: number,
    controller: AbortController
  ) {
    const page = await api<GuildMemberSummary[]>(
      guildMemberSearchPath(targetGuild, search, pageSize + 1, after),
      { signal: controller.signal }
    );
    if (
      controller.signal.aborted ||
      generation !== requestGeneration ||
      targetGuild !== (guildRef?.trim() ?? '') ||
      search !== query.trim()
    )
      return;
    const next = mergeGuildMemberPage(append ? results : [], page, pageSize);
    const known = mergeGuildMemberPage(seen, page, pageSize);
    results = next.members;
    seen = known.members;
    hasMore = next.hasMore;
    cursor = next.cursor;
  }

  $effect(() => {
    const targetGuild = guildRef?.trim() ?? '';
    const search = query.trim();
    const shouldLoad = active && Boolean(targetGuild) && !exactReference?.(search);
    if (loadedGuildRef !== targetGuild) {
      loadedGuildRef = targetGuild;
      results = [];
      seen = [];
      cursor = '';
      hasMore = false;
      error = '';
    }
    if (!shouldLoad) {
      loading = false;
      loadingMore = false;
      return;
    }
    const generation = ++requestGeneration;
    pageController?.abort();
    const controller = new AbortController();
    pageController = controller;
    loading = true;
    loadingMore = false;
    cursor = '';
    hasMore = false;
    error = '';
    const timer = window.setTimeout(() => {
      void loadPage(targetGuild, search, '', false, generation, controller)
        .catch((caught: unknown) => {
          if (controller.signal.aborted) return;
          results = [];
          error = userErrorMessage(
            caught,
            $t('ui_could_not_search_guild_members_try_again_0b092cee')
          );
        })
        .finally(() => {
          if (!controller.signal.aborted) loading = false;
        });
    }, 200);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
      if (pageController !== controller) pageController?.abort();
    };
  });

  async function loadMoreMembers() {
    const targetGuild = guildRef?.trim() ?? '';
    const search = query.trim();
    if (!targetGuild || !cursor || !hasMore || loading || loadingMore) return;
    const generation = requestGeneration;
    pageController?.abort();
    const controller = new AbortController();
    pageController = controller;
    loadingMore = true;
    error = '';
    try {
      await loadPage(targetGuild, search, cursor, true, generation, controller);
    } catch (caught) {
      if (!controller.signal.aborted && generation === requestGeneration) {
        error = userErrorMessage(
          caught,
          $t('ui_could_not_load_more_guild_members_try_again_ffbbda84')
        );
      }
    } finally {
      if (!controller.signal.aborted && generation === requestGeneration) loadingMore = false;
    }
  }

  function usersFor(values: string[]): UserSummary[] {
    return [...fallbackUsers, ...seen.map((member) => member.user)].filter((user) =>
      values.includes(entityRef(user))
    );
  }

  function choose(option: StaticEntityOption) {
    const next = multiple ? [...value, option.value].slice(0, maxValues) : [option.value];
    onChange(next, usersFor(next));
    query = '';
    highlighted = 0;
    if (!multiple) active = false;
  }

  function remove(option: StaticEntityOption) {
    const next = value.filter((item) => item !== option.value);
    onChange(next, usersFor(next));
  }

  function keydown(event: KeyboardEvent) {
    if (event.key === 'Escape') {
      if (active) event.stopPropagation();
      active = false;
      return;
    }
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      const direction = event.key === 'ArrowDown' ? 1 : -1;
      highlighted = active
        ? Math.max(0, Math.min(availableOptions.length - 1, highlighted + direction))
        : 0;
      active = true;
      return;
    }
    if (event.key === 'Enter' && active && availableOptions[highlighted]) {
      event.preventDefault();
      choose(availableOptions[highlighted]);
    }
  }

  function focusout(event: FocusEvent) {
    if (!picker?.contains(event.relatedTarget as Node | null)) active = false;
  }
</script>

<div class="guild-member-picker" class:compact bind:this={picker} onfocusout={focusout}>
  <div class="member-search">
    <input
      bind:value={query}
      {disabled}
      aria-label={compact ? searchPlaceholder : `Search ${entityName}`}
      placeholder={searchPlaceholder}
      aria-busy={loading}
      role="combobox"
      aria-expanded={active}
      aria-controls={memberResultsId}
      aria-autocomplete="list"
      aria-activedescendant={active && availableOptions[highlighted]
        ? `${memberResultsId}-${highlighted}`
        : undefined}
      onfocus={() => {
        active = true;
        highlighted = 0;
      }}
      onkeydown={keydown}
      oninput={() => {
        active = true;
        highlighted = 0;
      }}
      onclick={() => (active = true)}
      autocomplete="off"
    />
  </div>
  {#if selectedOptions.length}
    <div class="selected-options" aria-label={`Selected ${entityName}`}>
      {#each selectedOptions as option (option.value)}
        <span
          >{option.label}<button
            type="button"
            {disabled}
            aria-label={`Remove ${option.label}`}
            onclick={() => remove(option)}>×</button
          ></span
        >
      {/each}
    </div>
  {:else if !active && !compact}
    <small>{placeholder ?? $t('ui_choose_a_member_c6aaa720')}</small>
  {/if}
  <div class="picker-feedback" class:dropdown={compact && active}>
    {#if active}
      {#if exactReference && query.includes('@') && !exactReference(query)}
        <small>{$t('ui_enter_a_complete_user_reference_such_as_123_i_0f3a57fd')}</small>
      {/if}
      <div
        id={memberResultsId}
        class="member-results"
        role="listbox"
        aria-multiselectable={multiple}
      >
        {#if optional && !multiple && value.length}
          <button type="button" role="option" aria-selected="false" onclick={() => onChange([], [])}
            >{placeholder ?? $t('ui_clear_selection_cea4d2e0')}</button
          >
        {/if}
        {#each availableOptions as option, index (option.value)}
          <button
            id={`${memberResultsId}-${index}`}
            type="button"
            role="option"
            aria-selected="false"
            class:highlighted={index === highlighted}
            class:channel-option={Boolean(option.channel)}
            disabled={disabled || (multiple && value.length >= maxValues)}
            onmouseenter={() => (highlighted = index)}
            onclick={() => choose(option)}
            >{#if option.channel}<ConversationIcon channel={option.channel} compact />{/if}<span
              class="option-label">{option.label}</span
            ></button
          >
        {:else}
          {#if !loading}<small
              >{$t('ui_no_matching_value0_f4e214bf', { value0: String(entityName) })}</small
            >{/if}
        {/each}
      </div>
    {/if}
    {#if guildRef && !active && !compact}<small
        >{$t('ui_search_to_choose_any_member_of_this_guild_89420641')}</small
      >{/if}
    {#if loading}<small role="status">{$t('ui_searching_members_4fbc9742')}</small>{/if}
    {#if hasMore && (!compact || active)}
      <button
        type="button"
        disabled={disabled || loadingMore}
        onclick={() => void loadMoreMembers()}
        >{loadingMore
          ? $t('ui_loading_more_members_3ce0436c')
          : $t('ui_load_more_matching_members_16d39b4a')}</button
      >
    {/if}
    {#if error}<small class="error" role="alert">{error}</small>{/if}
  </div>
  {#if multiple}<small
      >{$t('ui_value0_of_value1_selected_86733e5e', {
        value0: String(value.length),
        value1: String(maxValues)
      })}</small
    >{/if}
</div>

<style>
  .guild-member-picker {
    display: grid;
    gap: 4px;
  }
  .picker-feedback {
    display: contents;
  }
  .compact {
    position: relative;
    grid-template-columns: minmax(0, 1fr);
  }
  .dropdown {
    position: absolute;
    inset: calc(100% + 0.35rem) 0 auto;
    z-index: 3;
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 0.25rem;
    max-height: min(42dvh, 20rem);
    overflow-y: auto;
    overscroll-behavior: contain;
    background: var(--surface-raised);
    border: 1px solid var(--line);
    border-radius: 0.65rem;
    padding: 0.35rem;
    box-shadow: 0 0.5rem 1.5rem rgb(0 0 0 / 18%);
  }
  .dropdown .member-results {
    border: 0;
    padding: 0;
    max-height: none;
    overflow: visible;
  }
  .dropdown button {
    min-height: 2.35rem;
    font-size: 0.85rem;
    border-radius: 0.4rem;
  }
  .compact .selected-options button {
    min-width: 1.65rem;
    min-height: 1.65rem;
    font-size: 1rem;
    border-radius: 50%;
  }
  .compact .selected-options button:hover {
    background: var(--surface-hover);
  }
  input {
    min-height: 36px;
    width: 100%;
    border: 1px solid var(--line);
    border-radius: 6px;
    padding: 6px 9px;
    color: var(--text);
    background: var(--surface-raised);
  }
  small {
    color: var(--text-muted);
    font-size: 0.72rem;
  }
  small.error {
    color: var(--danger);
  }
  .selected-options {
    display: flex;
    flex-wrap: wrap;
    gap: 4px;
  }
  .selected-options span {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    border: 1px solid var(--line);
    border-radius: 999px;
    padding: 4px 7px;
    background: var(--surface-raised);
  }
  .selected-options button {
    min-height: 0;
    border: 0;
    padding: 0;
    background: transparent;
  }
  .member-results {
    display: grid;
    max-height: 240px;
    overflow: auto;
    border: 1px solid var(--line);
    border-radius: 6px;
    padding: 4px;
    background: var(--surface-raised);
  }
  .member-results button {
    border: 0;
    text-align: left;
    background: transparent;
  }
  .member-results button.channel-option {
    display: flex;
    align-items: center;
    gap: 10px;
    min-height: 48px;
  }
  .option-label {
    min-width: 0;
    overflow-wrap: anywhere;
  }
  .member-results button:hover,
  .member-results button.highlighted {
    background: var(--surface-hover);
  }
  button {
    min-height: 30px;
    border: 1px solid var(--line);
    border-radius: 6px;
    padding: 5px 9px;
    color: var(--text);
    background: var(--surface-raised);
    font: inherit;
    font-size: 0.72rem;
    font-weight: var(--weight-bold);
    cursor: pointer;
  }
  button:disabled {
    cursor: not-allowed;
    opacity: 0.55;
  }
</style>
