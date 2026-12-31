<script lang="ts">
  import { dismissOnBackdrop } from '$lib/ui/dismiss-on-backdrop';
  let saveNotice = $state('');
  import Toast from '$lib/components/Toast.svelte';
  import { chatEntities } from '$lib/stores/entities.svelte';
  import { guildAssetKey, mediaUploads } from '$lib/stores/media-uploads.svelte';
  import { activeLocale, t } from '$lib/ui/locale';

  import { resolve } from '$app/paths';
  import type { Guild } from '$lib/chat/types';
  import { canViewGuildAuditLog } from '$lib/chat/audit';
  import { entityKey } from '$lib/chat/refs';
  import {
    MAX_GROUP_GUILDS,
    placeGuild,
    placeGuildAtTopLevel,
    placeGuildInGroup,
    moveGuildGroup,
    reconcileGuildNavigation,
    saveGuildGroup,
    ungroupGuilds,
    updateGuildGroup,
    type GuildDropPosition,
    type GuildNavigationGroupItem
  } from '$lib/guild-navigation';
  import { assetUrl } from '$lib/media/assets';
  import {
    guildApplicationDirectoryPath,
    guildAuditLogPath,
    guildSettingsPath
  } from '$lib/navigation/routes';
  import {
    browserNotifications,
    GUILD_MUTE_DURATION_MINUTES,
    muteDurationExpiresAt,
    type GuildMuteDurationMinutes,
    type GuildNotificationLevel,
    type GuildNotificationSettingsUpdate
  } from '$lib/notifications/browser.svelte';
  import { guildHasAnyUnreadOrMention, guildHasUnread } from '$lib/notifications/counts';
  import { markConversationsRead } from '$lib/notifications/read-actions';
  import { guildNavigation } from '$lib/stores/guild-navigation.svelte';
  import { placeContextMenu, placeSubmenu } from '$lib/ui/context-menu';
  import { userErrorMessage } from '$lib/api/client';
  import { tick } from 'svelte';
  import CreateGuildDialog from './CreateGuildDialog.svelte';
  import AnimatedAssetImage from './AnimatedAssetImage.svelte';
  import GuildNotificationModal from './GuildNotificationModal.svelte';
  import GuildPrivacyModal from './GuildPrivacyModal.svelte';
  import Icon from './Icon.svelte';

  let {
    guilds,
    homeHref,
    guildHref,
    mentionCount,
    hasUnread,
    canMarkRead,
    onMarkedRead,
    homeActive = false,
    homeUnreadCount = 0,
    activeGuildKey = null
  }: {
    guilds: Guild[];
    homeHref: string;
    guildHref: (guild: Guild) => string;
    mentionCount: (guild: Guild) => number;
    hasUnread?: (guild: Guild) => boolean;
    canMarkRead?: (guild: Guild) => boolean;
    onMarkedRead?: (guild: Guild) => void;
    homeActive?: boolean;
    homeUnreadCount?: number;
    activeGuildKey?: string | null;
  } = $props();

  let readError = $state('');
  let contextMenuBusy = $state(false);
  let notificationModalGuild = $state<Guild | null>(null);
  let privacyModalGuild = $state<Guild | null>(null);

  function unreadForGuild(guild: Guild): boolean {
    if (browserNotifications.isGuildMuted(guild)) return false;
    if (hasUnread) return hasUnread(guild);
    return guildHasUnread(chatEntities.readStates.values, guild, false);
  }

  function guildCanMarkRead(guild: Guild): boolean {
    if (canMarkRead) return canMarkRead(guild);
    return (
      mentionCount(guild) > 0 || guildHasAnyUnreadOrMention(chatEntities.readStates.values, guild)
    );
  }

  async function markServerRead() {
    const guild = guildContextMenu?.guild;
    if (!guild || contextMenuBusy || !guildCanMarkRead(guild)) return;
    contextMenuBusy = true;
    readError = '';
    try {
      await markConversationsRead({ guild: entityKey(guild) });
      onMarkedRead?.(guild);
      closeGuildContextMenu();
    } catch (caught) {
      readError = userErrorMessage(caught, $t('guild_mark_read_failed'));
    } finally {
      contextMenuBusy = false;
    }
  }

  async function updateContextGuildNotifications(
    patch: GuildNotificationSettingsUpdate,
    closeAfter = false
  ): Promise<void> {
    const guild = guildContextMenu?.guild;
    if (!guild || contextMenuBusy) return;
    contextMenuBusy = true;
    readError = '';
    try {
      await browserNotifications.updateGuildSettings(guild, patch);
      if (closeAfter) closeGuildContextMenu();
    } catch (caught) {
      readError = userErrorMessage(caught, $t('guild_notification_save_failed'));
    } finally {
      contextMenuBusy = false;
    }
  }

  function muteContextGuildFor(duration: GuildMuteDurationMinutes): void {
    const expiresAt = muteDurationExpiresAt(duration);
    void updateContextGuildNotifications({ muted: true, mute_expires_at: expiresAt }, true);
  }

  function unmuteContextGuild(): void {
    void updateContextGuildNotifications({ muted: false, mute_expires_at: null }, true);
  }

  function selectQuickNotificationLevel(level: GuildNotificationLevel): void {
    void updateContextGuildNotifications({ level }, false);
  }

  function durationMenuLabel(minutes: GuildMuteDurationMinutes): string {
    switch (minutes) {
      case 15:
        return $t('guild_mute_for_15m');
      case 60:
        return $t('guild_mute_for_1h');
      case 180:
        return $t('guild_mute_for_3h');
      case 480:
        return $t('guild_mute_for_8h');
      case 1440:
        return $t('guild_mute_for_24h');
      case null:
        return $t('guild_mute_duration_indefinite');
    }
  }

  function formatMutedUntil(iso: string | null): string {
    if (!iso) return '';
    const date = new Date(iso);
    if (!Number.isFinite(date.getTime())) return '';
    return date.toLocaleString($activeLocale, {
      month: 'short',
      day: 'numeric',
      hour: 'numeric',
      minute: '2-digit'
    });
  }

  const pendingRequests = $derived(
    chatEntities.relationships.values.filter((item) => item.type === 'pending_in').length
  );
  const homeNotificationCount = $derived(homeUnreadCount + pendingRequests);

  const guildByRef = $derived(new Map(guilds.map((guild) => [entityKey(guild), guild])));
  const navigation = $derived(reconcileGuildNavigation(guildNavigation.navigation, guilds));
  let draggedGuild = $state<string | null>(null);
  let draggedGroup = $state<string | null>(null);
  let editingGroup = $state<GuildNavigationGroupItem | null>(null);
  const colors = {
    group_blue: '#3977de',
    group_purple: '#8956d8',
    group_pink: '#d34483',
    group_orange: '#dc721e',
    group_green: '#38934b',
    group_teal: '#078b93'
  };
  let editor: HTMLDialogElement;
  let editingName = $state('');
  let editingColor = $state('');
  let selected = $state<string[]>([]);
  let creating = $state(false);
  let editorError = $state('');
  const available = $derived(
    navigation.items.flatMap((item) =>
      item.kind === 'guild' ? [item.guild] : item.id === editingGroup?.id ? item.guilds : []
    )
  );
  const groupStale = $derived(
    !creating &&
      !guildNavigation.saving &&
      editingGroup &&
      !navigation.items.some(
        (item) =>
          item.kind === 'group' &&
          item.id === editingGroup?.id &&
          item.name === editingGroup.name &&
          item.color === editingGroup.color &&
          item.guilds.length === editingGroup.guilds.length &&
          item.guilds.every((ref, index) => ref === editingGroup?.guilds[index])
      )
  );
  const canSave = $derived(
    editingGroup &&
      !groupStale &&
      !guildNavigation.saving &&
      editingName.trim() &&
      selected.length >= 2 &&
      selected.length <= MAX_GROUP_GUILDS &&
      selected.every((ref) => available.includes(ref)) &&
      (creating ||
        editingName.trim() !== editingGroup.name ||
        editingColor !== (editingGroup.color ?? '') ||
        selected.length !== editingGroup.guilds.length ||
        selected.some((ref) => !editingGroup?.guilds.includes(ref)))
  );
  let railDropActive = $state(false);
  let createGuildOpen = $state(false);
  type GuildContextSubmenu = 'mute' | 'notifications' | 'settings' | null;
  let guildContextMenu = $state<{
    guild: Guild;
    x: number;
    y: number;
    trigger: HTMLElement;
  } | null>(null);
  let guildContextMenuElement = $state<HTMLElement>();
  let guildSubmenuElement = $state<HTMLElement>();
  let muteServerMenuItem = $state<HTMLButtonElement>();
  let notificationSettingsMenuItem = $state<HTMLButtonElement>();
  let serverSettingsMenuItem = $state<HTMLButtonElement>();
  let activeSubmenu = $state<GuildContextSubmenu>(null);
  let hoveredGuildRef = $state<string | null>(null);
  let hoveredFolderId = $state<string | null>(null);

  const contextGuildSettings = $derived(
    guildContextMenu ? browserNotifications.guildSettingsFor(guildContextMenu.guild) : null
  );
  const contextGuildMuted = $derived(
    guildContextMenu ? browserNotifications.isGuildMuted(guildContextMenu.guild) : false
  );
  const contextGuildCanMarkRead = $derived(
    guildContextMenu ? guildCanMarkRead(guildContextMenu.guild) : false
  );

  function guildDragStart(event: DragEvent, guild: string) {
    if (!guildNavigation.loaded || guildNavigation.saving) return;
    draggedGuild = guild;
    event.dataTransfer?.setData('text/plain', guild);
    if (event.dataTransfer) event.dataTransfer.effectAllowed = 'move';
  }

  function groupDragStart(event: DragEvent, groupId: string) {
    if (!guildNavigation.loaded || guildNavigation.saving) return;
    draggedGroup = groupId;
    event.dataTransfer?.setData('text/plain', `group:${groupId}`);
    if (event.dataTransfer) event.dataTransfer.effectAllowed = 'move';
  }

  function guildDragEnd() {
    draggedGuild = null;
    draggedGroup = null;
    railDropActive = false;
  }

  function allowDrop(event: DragEvent) {
    if ((!draggedGuild && !draggedGroup) || guildNavigation.saving) return;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = 'move';
  }

  function allowRailDrop(event: DragEvent) {
    if (event.target !== event.currentTarget || !draggedGuild || guildNavigation.saving) return;
    event.preventDefault();
    railDropActive = true;
    if (event.dataTransfer) event.dataTransfer.dropEffect = 'move';
  }

  function railDropIndex(event: DragEvent): number {
    const rail = event.currentTarget as HTMLElement;
    const items = rail.querySelectorAll<HTMLElement>(':scope > [data-navigation-index]');
    for (const item of items) {
      const bounds = item.getBoundingClientRect();
      if (event.clientY < bounds.top + bounds.height / 2) {
        return Number(item.dataset.navigationIndex ?? 0);
      }
    }
    return navigation.items.length;
  }

  function dropOnRail(event: DragEvent) {
    if (event.target !== event.currentTarget || !draggedGuild || guildNavigation.saving) return;
    event.preventDefault();
    const next = placeGuildAtTopLevel(navigation, draggedGuild, railDropIndex(event));
    guildDragEnd();
    void guildNavigation.save(next.items);
  }

  function dropPosition(event: DragEvent): GuildDropPosition {
    const bounds = (event.currentTarget as HTMLElement).getBoundingClientRect();
    const ratio = bounds.height ? (event.clientY - bounds.top) / bounds.height : 0.5;
    if (ratio < 0.27) return 'before';
    if (ratio > 0.73) return 'after';
    return 'inside';
  }

  function dropOnGuild(event: DragEvent, target: string) {
    event.stopPropagation();
    if (draggedGroup) {
      event.preventDefault();
      const next = moveGuildGroup(
        navigation,
        draggedGroup,
        target,
        dropPosition(event) !== 'before'
      );
      guildDragEnd();
      void guildNavigation.save(next.items);
      return;
    }
    if (!draggedGuild || draggedGuild === target || guildNavigation.saving) return;
    event.preventDefault();
    const id = crypto.randomUUID();
    const next = placeGuild(navigation, draggedGuild, target, dropPosition(event), id);
    guildDragEnd();
    if (next === navigation) return;
    const group = next.items.find((item) => item.kind === 'group' && item.id === id);
    if (
      group?.kind === 'group' &&
      group.guilds.every((ref) =>
        navigation.items.some((item) => item.kind === 'guild' && item.guild === ref)
      )
    ) {
      openGroupEditor(undefined, group.guilds);
      return;
    }
    void guildNavigation.save(next.items);
  }

  function dropOnGroup(event: DragEvent, groupId: string) {
    if (draggedGroup) {
      if (draggedGroup === groupId) return;
      event.preventDefault();
      const next = moveGuildGroup(navigation, draggedGroup, groupId, false);
      guildDragEnd();
      void guildNavigation.save(next.items);
      return;
    }
    if (!draggedGuild || guildNavigation.saving) return;
    event.preventDefault();
    const next = placeGuildInGroup(navigation, draggedGuild, groupId);
    guildDragEnd();
    if (next === navigation) return;
    void guildNavigation.save(next.items);
  }

  function toggleGroup(group: GuildNavigationGroupItem) {
    if (guildNavigation.saving) return;
    const next = updateGuildGroup(navigation, group.id, { collapsed: !group.collapsed });
    void guildNavigation.save(next.items);
  }

  export function openGroupEditor(group?: GuildNavigationGroupItem, initial: string[] = []) {
    if (guildNavigation.saving || !guildNavigation.loaded) return;
    creating = !group;
    editingGroup = group ?? {
      kind: 'group',
      id: crypto.randomUUID(),
      name: '',
      guilds: initial,
      collapsed: false
    };
    editingName = editingGroup.name;
    editingColor = group?.color ?? (creating ? colors.group_blue : '');
    selected = [...editingGroup.guilds];
    editorError = '';
    void tick().then(() => editor.showModal());
  }

  async function saveGroup(remove = false) {
    if (!editingGroup || groupStale || guildNavigation.saving || (remove ? creating : !canSave))
      return;
    const next = remove
      ? ungroupGuilds(navigation, editingGroup.id)
      : saveGuildGroup(navigation, {
          ...editingGroup,
          name: editingName.trim(),
          guilds: selected,
          color: editingColor || undefined
        });
    editorError = '';
    saveNotice = '';
    await guildNavigation.save(next.items);
    if (!editor?.isConnected) return;
    if (guildNavigation.error) editorError = guildNavigation.error;
    else {
      editor.close();
      saveNotice = $t('group_saved');
    }
  }

  function directoryHref(guild: Guild): string {
    return guildApplicationDirectoryPath(guild);
  }

  function contextMenuIsFor(guild: Guild): boolean {
    return Boolean(guildContextMenu && entityKey(guildContextMenu.guild) === entityKey(guild));
  }

  function closeGuildContextMenu(restoreFocus = false): void {
    const trigger = guildContextMenu?.trigger;
    guildContextMenu = null;
    activeSubmenu = null;
    readError = '';
    if (restoreFocus && trigger) void tick().then(() => trigger.focus());
  }

  function enabledMainMenuItems(): HTMLElement[] {
    if (!guildContextMenuElement) return [];
    return Array.from(
      guildContextMenuElement.querySelectorAll<HTMLElement>(
        ':scope > [role="menuitem"]:not(:disabled)'
      )
    );
  }

  async function positionAndFocusGuildContextMenu(): Promise<void> {
    await tick();
    if (!guildContextMenu || !guildContextMenuElement) return;
    placeContextMenu(guildContextMenuElement, guildContextMenu.x, guildContextMenu.y);
    enabledMainMenuItems()[0]?.focus();
  }

  function showGuildContextMenu(guild: Guild, trigger: HTMLElement, x: number, y: number): void {
    guildContextMenu = { guild, trigger, x, y };
    activeSubmenu = null;
    readError = '';
    void positionAndFocusGuildContextMenu();
  }

  function openGuildContextMenu(event: MouseEvent, guild: Guild): void {
    event.preventDefault();
    event.stopPropagation();
    showGuildContextMenu(guild, event.currentTarget as HTMLElement, event.clientX, event.clientY);
  }

  function guildContextKeydown(event: KeyboardEvent, guild: Guild): void {
    if (event.key !== 'ContextMenu' && !(event.shiftKey && event.key === 'F10')) return;
    event.preventDefault();
    event.stopPropagation();
    const trigger = event.currentTarget as HTMLElement;
    const bounds = trigger.getBoundingClientRect();
    showGuildContextMenu(guild, trigger, bounds.right + 6, bounds.top);
  }

  function submenuAnchorFor(kind: Exclude<GuildContextSubmenu, null>): HTMLElement | undefined {
    if (kind === 'mute') return muteServerMenuItem;
    if (kind === 'notifications') return notificationSettingsMenuItem;
    return serverSettingsMenuItem;
  }

  async function openSubmenu(
    kind: Exclude<GuildContextSubmenu, null>,
    focusFirst = false
  ): Promise<void> {
    activeSubmenu = kind;
    await tick();
    const anchor = submenuAnchorFor(kind);
    if (guildSubmenuElement && guildContextMenuElement && anchor) {
      placeSubmenu(guildSubmenuElement, guildContextMenuElement, anchor);
    }
    if (!focusFirst) return;
    guildSubmenuElement
      ?.querySelector<HTMLElement>(
        '[role="menuitem"]:not(:disabled), [role="menuitemradio"]:not(:disabled), [role="menuitemcheckbox"]:not(:disabled)'
      )
      ?.focus();
  }

  function mainMenuKeydown(event: KeyboardEvent): void {
    if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
    if (guildSubmenuElement?.contains(event.target as Node)) return;
    const items = enabledMainMenuItems();
    if (!items.length) return;
    event.preventDefault();
    const current = items.indexOf(document.activeElement as HTMLElement);
    const next =
      event.key === 'Home'
        ? 0
        : event.key === 'End'
          ? items.length - 1
          : event.key === 'ArrowUp'
            ? (current - 1 + items.length) % items.length
            : (current + 1) % items.length;
    activeSubmenu = null;
    items[next]?.focus();
  }

  function guildSubmenuKeydown(
    event: KeyboardEvent,
    kind: Exclude<GuildContextSubmenu, null>
  ): void {
    if (event.key === 'ArrowLeft') {
      event.preventDefault();
      const anchor = submenuAnchorFor(kind);
      activeSubmenu = null;
      void tick().then(() => anchor?.focus());
      return;
    }
    if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
    const items = Array.from(
      guildSubmenuElement?.querySelectorAll<HTMLElement>(
        '[role="menuitem"]:not(:disabled), [role="menuitemradio"]:not(:disabled), [role="menuitemcheckbox"]:not(:disabled)'
      ) ?? []
    );
    if (!items.length) return;
    event.preventDefault();
    const current = items.indexOf(document.activeElement as HTMLElement);
    const next =
      event.key === 'Home'
        ? 0
        : event.key === 'End'
          ? items.length - 1
          : event.key === 'ArrowUp'
            ? (current - 1 + items.length) % items.length
            : (current + 1) % items.length;
    items[next]?.focus();
  }

  function openNotificationModalFor(guild: Guild): void {
    notificationModalGuild = guild;
    closeGuildContextMenu();
  }

  function openPrivacyModalFor(guild: Guild): void {
    privacyModalGuild = guild;
    closeGuildContextMenu();
  }
</script>

{#snippet unreadBadge(count: number)}
  {#if count}
    {@const label = count > 99 ? '99+' : String(count)}
    <span class="rail-unread" data-length={label.length}>{label}</span>
  {/if}
{/snippet}

<Toast message={saveNotice} onDismiss={() => (saveNotice = '')} />

<!-- eslint-disable svelte/no-navigation-without-resolve -- guild and directory helpers resolve the configured base path. -->

<svelte:window
  onclick={(event) => {
    if (guildContextMenu && !guildContextMenuElement?.contains(event.target as Node)) {
      closeGuildContextMenu();
    }
  }}
  oncontextmenu={(event) => {
    if (guildContextMenu && !guildContextMenuElement?.contains(event.target as Node)) {
      closeGuildContextMenu();
    }
  }}
  onkeydown={(event) => {
    if (guildContextMenu && event.key === 'Escape') {
      event.preventDefault();
      closeGuildContextMenu(true);
    }
  }}
/>

<nav
  class:rail-drop-active={railDropActive}
  class="guild-spine"
  aria-label={$t('ui_guilds_25df5134')}
  ondragover={allowRailDrop}
  ondragleave={(event) => {
    if (!event.currentTarget.contains(event.relatedTarget as Node | null)) railDropActive = false;
  }}
  ondrop={dropOnRail}
>
  <a
    class:active={homeActive}
    class="spine-home"
    href={resolve(homeHref.slice(1) as 'home')}
    aria-label={homeNotificationCount
      ? `Home, ${homeUnreadCount} unread direct messages, ${pendingRequests} friend requests`
      : $t('ui_home_3a786953')}
    aria-current={homeActive ? 'page' : undefined}
    title={$t('ui_home_3a786953')}
  >
    <svg viewBox="0 0 24 24" aria-hidden="true">
      <path d="M4 10.5 12 4l8 6.5v8a1.5 1.5 0 0 1-1.5 1.5h-4v-6h-5v6h-4A1.5 1.5 0 0 1 4 18.5z" />
    </svg>
    {@render unreadBadge(homeNotificationCount)}
  </a>
  <div class="spine-separator" aria-hidden="true"></div>

  {#each navigation.items as item, itemIndex (item.kind === 'guild' ? item.guild : item.id)}
    {#if item.kind === 'guild'}
      {@const guild = guildByRef.get(item.guild)}
      {#if guild}
        {@const mentions = mentionCount(guild)}
        {@const guildUnread = mentions === 0 && unreadForGuild(guild)}
        <a
          data-navigation-index={itemIndex}
          class:active={activeGuildKey === item.guild}
          class:rail-has-unread={guildUnread}
          class:dragging={draggedGuild === item.guild}
          href={resolve(guildHref(guild).slice(1) as `g/${string}/${string}`)}
          draggable={guildNavigation.loaded && !guildNavigation.saving}
          aria-haspopup="menu"
          aria-expanded={contextMenuIsFor(guild) ? 'true' : undefined}
          aria-label={mentions ? `${guild.name}, ${mentions} mentions` : guild.name}
          aria-current={activeGuildKey === item.guild ? 'page' : undefined}
          title={`${guild.name} · right-click for server settings · drag to reorder or group`}
          oncontextmenu={(event) => openGuildContextMenu(event, guild)}
          onkeydown={(event) => guildContextKeydown(event, guild)}
          ondragstart={(event) => guildDragStart(event, item.guild)}
          ondragend={guildDragEnd}
          ondragover={allowDrop}
          ondrop={(event) => dropOnGuild(event, item.guild)}
          onpointerenter={(event) => {
            if (event.pointerType !== 'touch') hoveredGuildRef = item.guild;
          }}
          onpointerleave={() => {
            if (hoveredGuildRef === item.guild) hoveredGuildRef = null;
          }}
        >
          {#if mediaUploads.previewFor(guildAssetKey(guild, 'icon'))}
            <img
              src={mediaUploads.previewFor(guildAssetKey(guild, 'icon'))}
              alt=""
              class="guild-icon-preview"
            />
          {:else if guild.icon_hash}
            <AnimatedAssetImage
              src={assetUrl(guild.icon_hash, 'thumbnail_128', guild)}
              kind="guild-icon"
              hovered={hoveredGuildRef === item.guild}
            />
          {:else}
            {guild.name.slice(0, 2).toUpperCase()}
          {/if}
          {@render unreadBadge(mentions)}
        </a>
      {/if}
    {:else}
      {@const groupGuilds = item.guilds.flatMap((ref) => {
        const guild = guildByRef.get(ref);
        return guild ? [{ ref, guild }] : [];
      })}
      {@const folderMentions = groupGuilds.reduce(
        (total, member) => total + mentionCount(member.guild),
        0
      )}
      {@const folderHasUnread =
        item.collapsed &&
        folderMentions === 0 &&
        groupGuilds.some((member) => unreadForGuild(member.guild))}
      <section
        data-navigation-index={itemIndex}
        class:active={item.guilds.includes(activeGuildKey ?? '')}
        class:collapsed={item.collapsed}
        class:rail-has-unread={folderHasUnread}
        class="guild-folder"
        role="group"
        draggable={guildNavigation.loaded && !guildNavigation.saving}
        aria-label={item.name}
        ondragover={allowDrop}
        ondrop={(event) => dropOnGroup(event, item.id)}
        style:--folder-color={item.color ?? 'var(--accent)'}
        oncontextmenu={(event) => {
          event.preventDefault();
          openGroupEditor(item);
        }}
        ondragstart={(event) => groupDragStart(event, item.id)}
        ondragend={guildDragEnd}
      >
        <button
          class="guild-folder-toggle"
          type="button"
          aria-expanded={!item.collapsed}
          aria-label={`${item.collapsed ? $t('ui_open_ed077f3d') : $t('ui_close_7d9eb7ac')} ${item.name}`}
          title={item.name}
          disabled={guildNavigation.saving}
          onclick={() => toggleGroup(item)}
          onpointerenter={(event) => {
            if (event.pointerType !== 'touch') hoveredFolderId = item.id;
          }}
          onpointerleave={() => {
            if (hoveredFolderId === item.id) hoveredFolderId = null;
          }}
        >
          <span class="folder-preview" aria-hidden="true">
            {#each groupGuilds.slice(0, 4) as member (member.ref)}
              {@const previewIcon = mediaUploads.previewFor(guildAssetKey(member.guild, 'icon'))}
              {#if previewIcon}
                <img src={previewIcon} alt="" class="guild-icon-preview" />
              {:else if member.guild.icon_hash}
                <AnimatedAssetImage
                  src={assetUrl(member.guild.icon_hash, 'thumbnail_128', member.guild)}
                  kind="guild-icon"
                  hovered={hoveredFolderId === item.id}
                />
              {:else}
                <i>{member.guild.name.slice(0, 1).toUpperCase()}</i>
              {/if}
            {/each}
          </span>
          {#if item.collapsed}
            {@render unreadBadge(folderMentions)}
          {/if}
        </button>
        <button
          class="folder-edit"
          type="button"
          disabled={guildNavigation.saving}
          title={$t('group_edit', { name: item.name })}
          aria-label={$t('group_edit', { name: item.name })}
          onclick={() => openGroupEditor(item)}
        >
          <Icon name="edit" size={16} />
        </button>
        {#if !item.collapsed}
          <div class="folder-members">
            {#each groupGuilds as member (member.ref)}
              {@const mentions = mentionCount(member.guild)}
              {@const memberUnread = mentions === 0 && unreadForGuild(member.guild)}
              {@const previewIcon = mediaUploads.previewFor(guildAssetKey(member.guild, 'icon'))}
              <a
                class:active={activeGuildKey === member.ref}
                class:rail-has-unread={memberUnread}
                class:dragging={draggedGuild === member.ref}
                href={resolve(guildHref(member.guild).slice(1) as `g/${string}/${string}`)}
                draggable={guildNavigation.loaded && !guildNavigation.saving}
                aria-haspopup="menu"
                aria-expanded={contextMenuIsFor(member.guild) ? 'true' : undefined}
                aria-label={mentions
                  ? `${member.guild.name}, ${mentions} mentions`
                  : member.guild.name}
                aria-current={activeGuildKey === member.ref ? 'page' : undefined}
                title={`${member.guild.name} · right-click for server settings · drag into a rail gap to remove from folder`}
                oncontextmenu={(event) => openGuildContextMenu(event, member.guild)}
                onkeydown={(event) => guildContextKeydown(event, member.guild)}
                ondragstart={(event) => {
                  event.stopPropagation();
                  guildDragStart(event, member.ref);
                }}
                ondragend={guildDragEnd}
                ondragover={allowDrop}
                ondrop={(event) => dropOnGuild(event, member.ref)}
                onpointerenter={(event) => {
                  if (event.pointerType !== 'touch') hoveredGuildRef = member.ref;
                }}
                onpointerleave={() => {
                  if (hoveredGuildRef === member.ref) hoveredGuildRef = null;
                }}
              >
                {#if previewIcon}
                  <img src={previewIcon} alt="" class="guild-icon-preview" />
                {:else if member.guild.icon_hash}
                  <AnimatedAssetImage
                    src={assetUrl(member.guild.icon_hash, 'thumbnail_128', member.guild)}
                    kind="guild-icon"
                    hovered={hoveredGuildRef === member.ref}
                  />
                {:else}
                  {member.guild.name.slice(0, 2).toUpperCase()}
                {/if}
                {@render unreadBadge(mentions)}
              </a>
            {/each}
          </div>
        {/if}
      </section>
    {/if}
  {/each}

  <button
    class="spine-create"
    type="button"
    aria-label={$t('ui_create_a_guild_be194799')}
    title={$t('ui_create_a_guild_be194799')}
    onclick={() => (createGuildOpen = true)}
  >
    <Icon name="plus" size={23} strokeWidth={2.2} />
  </button>

  {#if guildNavigation.error}
    <button
      class="guild-navigation-error"
      type="button"
      title={guildNavigation.error}
      aria-label={`${guildNavigation.error} Retry loading guild organization.`}
      onclick={() => void guildNavigation.load(true)}>!</button
    >
  {/if}
</nav>

{#if guildContextMenu && contextGuildSettings}
  {@const mutedUntilText = formatMutedUntil(contextGuildSettings.mute_expires_at)}
  {@const quickMobilePushDisabled =
    contextMenuBusy || contextGuildMuted || contextGuildSettings.level === 'none'}
  <div
    bind:this={guildContextMenuElement}
    class="guild-context-menu"
    role="menu"
    tabindex="-1"
    aria-label={`${guildContextMenu.guild.name} server menu`}
    oncontextmenu={(event) => event.preventDefault()}
    onkeydown={mainMenuKeydown}
  >
    <button
      type="button"
      role="menuitem"
      disabled={contextMenuBusy || !contextGuildCanMarkRead}
      onmouseenter={() => (activeSubmenu = null)}
      onclick={() => void markServerRead()}
    >
      <Icon name="check" size={17} />
      <span>{$t('chat_mark_server_read')}</span>
    </button>

    <div class="guild-menu-separator" role="separator"></div>

    {#if contextGuildMuted}
      <button
        type="button"
        role="menuitem"
        disabled={contextMenuBusy}
        onmouseenter={() => (activeSubmenu = null)}
        onclick={() => unmuteContextGuild()}
      >
        <Icon name="bell-ring" size={17} />
        <span class="guild-menu-item-copy">
          <span>{$t('guild_unmute_server')}</span>
          {#if mutedUntilText}
            <small>{$t('guild_muted_until', { time: mutedUntilText })}</small>
          {/if}
        </span>
      </button>
    {:else}
      <button
        bind:this={muteServerMenuItem}
        type="button"
        role="menuitem"
        disabled={contextMenuBusy}
        aria-haspopup="menu"
        aria-expanded={activeSubmenu === 'mute'}
        aria-controls="guild-mute-context-submenu"
        onmouseenter={() => void openSubmenu('mute')}
        onclick={() => muteContextGuildFor(null)}
        onkeydown={(event) => {
          if (event.key === 'ArrowRight') {
            event.preventDefault();
            void openSubmenu('mute', true);
          }
        }}
      >
        <Icon name="bell" size={17} />
        <span>{$t('guild_mute_server')}</span>
        <Icon name="chevron-right" size={15} />
      </button>
    {/if}

    <button
      bind:this={notificationSettingsMenuItem}
      type="button"
      role="menuitem"
      disabled={contextMenuBusy}
      aria-haspopup="menu"
      aria-expanded={activeSubmenu === 'notifications'}
      aria-controls="guild-notifications-context-submenu"
      onmouseenter={() => void openSubmenu('notifications')}
      onclick={() => openNotificationModalFor(guildContextMenu!.guild)}
      onkeydown={(event) => {
        if (event.key === 'ArrowRight') {
          event.preventDefault();
          void openSubmenu('notifications', true);
        }
      }}
    >
      <Icon name="bell" size={17} />
      <span>{$t('guild_notification_settings_action')}</span>
      <Icon name="chevron-right" size={15} />
    </button>

    <button
      type="button"
      role="menuitem"
      disabled={contextMenuBusy}
      onmouseenter={() => (activeSubmenu = null)}
      onclick={() => openPrivacyModalFor(guildContextMenu!.guild)}
    >
      <Icon name="lock" size={17} />
      <span>{$t('guild_privacy_settings_action')}</span>
    </button>

    <div class="guild-menu-separator" role="separator"></div>

    <button
      bind:this={serverSettingsMenuItem}
      type="button"
      role="menuitem"
      aria-haspopup="menu"
      aria-expanded={activeSubmenu === 'settings'}
      aria-controls="guild-settings-context-submenu"
      onmouseenter={() => void openSubmenu('settings')}
      onclick={() => {
        if (activeSubmenu === 'settings') activeSubmenu = null;
        else void openSubmenu('settings', true);
      }}
      onkeydown={(event) => {
        if (event.key === 'ArrowRight') {
          event.preventDefault();
          void openSubmenu('settings', true);
        }
      }}
    >
      <Icon name="settings" size={17} />
      <span>{$t('ui_server_settings_f2c21feb')}</span>
      <Icon name="chevron-right" size={15} />
    </button>

    {#if readError}<p class="guild-menu-error" role="alert">{readError}</p>{/if}

    {#if activeSubmenu === 'mute'}
      <div
        bind:this={guildSubmenuElement}
        id="guild-mute-context-submenu"
        class="guild-settings-submenu"
        role="menu"
        tabindex="-1"
        aria-label={$t('guild_mute_server')}
        onkeydown={(event) => guildSubmenuKeydown(event, 'mute')}
      >
        {#each GUILD_MUTE_DURATION_MINUTES as duration (duration ?? 'indefinite')}
          <button
            type="button"
            role="menuitem"
            tabindex="-1"
            disabled={contextMenuBusy}
            onclick={() => muteContextGuildFor(duration)}
          >
            <span>{durationMenuLabel(duration)}</span>
          </button>
        {/each}
      </div>
    {:else if activeSubmenu === 'notifications'}
      <div
        bind:this={guildSubmenuElement}
        id="guild-notifications-context-submenu"
        class="guild-settings-submenu guild-notifications-submenu"
        role="menu"
        tabindex="-1"
        aria-label={$t('guild_notification_settings_action')}
        onkeydown={(event) => guildSubmenuKeydown(event, 'notifications')}
      >
        <button
          type="button"
          role="menuitemradio"
          aria-checked={contextGuildSettings.level === 'all'}
          tabindex="-1"
          disabled={contextMenuBusy}
          onclick={() => selectQuickNotificationLevel('all')}
        >
          <span>{$t('ui_all_messages_5eb8f655')}</span>
          <span
            class:checked={contextGuildSettings.level === 'all'}
            class="submenu-radio-indicator"
            aria-hidden="true"
          ></span>
        </button>
        <button
          type="button"
          role="menuitemradio"
          aria-checked={contextGuildSettings.level === 'mentions'}
          tabindex="-1"
          disabled={contextMenuBusy}
          onclick={() => selectQuickNotificationLevel('mentions')}
        >
          <span>{$t('guild_only_mentions_label')}</span>
          <span
            class:checked={contextGuildSettings.level === 'mentions'}
            class="submenu-radio-indicator"
            aria-hidden="true"
          ></span>
        </button>
        <button
          type="button"
          role="menuitemradio"
          aria-checked={contextGuildSettings.level === 'none'}
          tabindex="-1"
          disabled={contextMenuBusy}
          onclick={() => selectQuickNotificationLevel('none')}
        >
          <span>{$t('ui_nothing_67e1bca0')}</span>
          <span
            class:checked={contextGuildSettings.level === 'none'}
            class="submenu-radio-indicator"
            aria-hidden="true"
          ></span>
        </button>

        <div class="guild-menu-separator" role="separator"></div>

        <button
          type="button"
          role="menuitemcheckbox"
          aria-checked={contextGuildSettings.suppress_everyone}
          tabindex="-1"
          disabled={contextMenuBusy}
          onclick={() =>
            void updateContextGuildNotifications({
              suppress_everyone: !contextGuildSettings.suppress_everyone
            })}
        >
          <span>{$t('guild_suppress_everyone_label')}</span>
          <span
            class:checked={contextGuildSettings.suppress_everyone}
            class="submenu-check-indicator"
            aria-hidden="true"
          >
            {#if contextGuildSettings.suppress_everyone}<Icon name="check" size={13} />{/if}
          </span>
        </button>
        <button
          type="button"
          role="menuitemcheckbox"
          aria-checked={contextGuildSettings.suppress_roles}
          tabindex="-1"
          disabled={contextMenuBusy}
          onclick={() =>
            void updateContextGuildNotifications({
              suppress_roles: !contextGuildSettings.suppress_roles
            })}
        >
          <span>{$t('guild_suppress_roles_label')}</span>
          <span
            class:checked={contextGuildSettings.suppress_roles}
            class="submenu-check-indicator"
            aria-hidden="true"
          >
            {#if contextGuildSettings.suppress_roles}<Icon name="check" size={13} />{/if}
          </span>
        </button>
        <button
          type="button"
          role="menuitemcheckbox"
          aria-checked={contextGuildSettings.mobile_push}
          tabindex="-1"
          disabled={quickMobilePushDisabled}
          title={contextGuildMuted || contextGuildSettings.level === 'none'
            ? $t('guild_mobile_push_unavailable_reason')
            : undefined}
          onclick={() =>
            void updateContextGuildNotifications({
              mobile_push: !contextGuildSettings.mobile_push
            })}
        >
          <span class="guild-menu-item-copy">
            <span>{$t('guild_mobile_push_label')}</span>
            {#if contextGuildMuted || contextGuildSettings.level === 'none'}
              <small>{$t('guild_mobile_push_unavailable_reason')}</small>
            {/if}
          </span>
          <span
            class:checked={contextGuildSettings.mobile_push}
            class="submenu-check-indicator"
            aria-hidden="true"
          >
            {#if contextGuildSettings.mobile_push}<Icon name="check" size={13} />{/if}
          </span>
        </button>
      </div>
    {:else if activeSubmenu === 'settings'}
      <div
        bind:this={guildSubmenuElement}
        id="guild-settings-context-submenu"
        class="guild-settings-submenu"
        role="menu"
        tabindex="-1"
        aria-label={$t('ui_server_settings_f2c21feb')}
        onkeydown={(event) => guildSubmenuKeydown(event, 'settings')}
      >
        <a
          role="menuitem"
          tabindex="-1"
          href={guildSettingsPath(guildContextMenu.guild)}
          onclick={() => closeGuildContextMenu()}
        >
          <Icon name="settings" size={17} />
          <span>{$t('ui_overview_d4b1ea57')}</span>
        </a>
        {#if canViewGuildAuditLog(guildContextMenu.guild, chatEntities.currentUser)}
          <a
            role="menuitem"
            tabindex="-1"
            href={guildAuditLogPath(guildContextMenu.guild)}
            onclick={() => closeGuildContextMenu()}
          >
            <Icon name="shield" size={17} />
            <span>{$t('ui_audit_log_e4d36f9a')}</span>
          </a>
        {/if}
        <a
          role="menuitem"
          tabindex="-1"
          href={directoryHref(guildContextMenu.guild)}
          onclick={() => closeGuildContextMenu()}
        >
          <Icon name="sparkles" size={17} />
          <span>{$t('ui_app_directory_a9c3e633')}</span>
        </a>
      </div>
    {/if}
  </div>
{/if}

<GuildNotificationModal
  guild={notificationModalGuild}
  onClose={() => (notificationModalGuild = null)}
/>
<GuildPrivacyModal guild={privacyModalGuild} onClose={() => (privacyModalGuild = null)} />
<CreateGuildDialog bind:open={createGuildOpen} />

<dialog
  {@attach dismissOnBackdrop}
  bind:this={editor}
  class="guild-group-dialog"
  aria-labelledby="guild-group-title"
  onclose={() => (editingGroup = null)}
  oncancel={(event) => {
    if (guildNavigation.saving) event.preventDefault();
  }}
>
  {#if editingGroup}
    <form
      onsubmit={(event) => {
        event.preventDefault();
        void saveGroup();
      }}
    >
      <h2 id="guild-group-title">
        {creating ? $t('group_create') : $t('ui_edit_guild_group_8b3fd6c5')}
      </h2>
      <label
        >{$t('ui_group_name_762ebb70')}
        <input required maxlength="32" bind:value={editingName} disabled={guildNavigation.saving} />
      </label>
      <fieldset disabled={guildNavigation.saving}>
        <legend>{$t('group_color')}</legend>
        <div class="palette">
          {#each Object.entries(colors) as [label, color] (color)}
            <button
              type="button"
              title={$t(label)}
              aria-label={$t(label)}
              aria-pressed={editingColor === color}
              style:background={color}
              onclick={() => (editingColor = color)}
            >
              {#if editingColor === color}<Icon name="check" size={20} />{/if}
            </button>
          {/each}
        </div>
      </fieldset>
      <fieldset disabled={guildNavigation.saving}>
        <legend>{$t('group_select')} ({selected.length})</legend>
        {#if available.length < guilds.length}<small>{$t('group_select_hint')}</small>{/if}
        <div class="choices">
          {#each available as ref (ref)}
            {@const guild = guildByRef.get(ref)}
            {#if guild}
              <label>
                <input
                  type="checkbox"
                  value={ref}
                  bind:group={selected}
                  disabled={selected.length >= MAX_GROUP_GUILDS && !selected.includes(ref)}
                />
                <span>{guild.name}<small>{guild.origin_domain}</small></span>
              </label>
            {/if}
          {/each}
        </div>
      </fieldset>
      {#if groupStale}<p role="alert">{$t('group_changed')}</p>
      {:else if editorError}<p role="alert">{editorError}</p>{/if}
      <div class="actions">
        {#if !creating}
          <button
            type="button"
            class="danger-text-button"
            disabled={guildNavigation.saving || Boolean(groupStale)}
            onclick={() => saveGroup(true)}>{$t('ui_ungroup_guilds_1e0b00b8')}</button
          >
        {/if}
        <button
          type="button"
          class="secondary-button"
          disabled={guildNavigation.saving}
          onclick={() => editor.close()}>{$t('ui_cancel_19766ed6')}</button
        >
        <button type="submit" class="primary-button" disabled={!canSave}
          >{guildNavigation.saving ? '…' : $t('ui_save_1509f561')}</button
        >
      </div>
    </form>
  {/if}
</dialog>

<style>
  .guild-context-menu,
  .guild-settings-submenu {
    z-index: 300;
    min-width: 224px;
    width: max-content;
    max-width: min(300px, calc(100vw - 16px));
    max-height: calc(100dvh - 16px);
    overflow-y: auto;
    box-sizing: border-box;
    border: 1px solid var(--line);
    border-radius: 10px;
    padding: 6px;
    color: var(--text);
    background: var(--surface-raised);
    box-shadow: var(--shadow-lg);
  }

  .guild-context-menu,
  .guild-settings-submenu {
    position: fixed;
  }

  .guild-notifications-submenu {
    min-width: 256px;
    max-width: min(312px, calc(100vw - 16px));
  }

  .guild-menu-separator {
    height: 1px;
    margin: 5px 4px;
    background: var(--line-soft);
  }

  .guild-menu-error {
    margin: 4px 6px 2px;
    padding: 6px 8px;
    border-radius: 6px;
    color: var(--danger);
    background: var(--danger-soft);
    font-size: var(--text-xs);
    white-space: normal;
  }

  .guild-context-menu button,
  .guild-context-menu a {
    display: flex;
    width: 100%;
    min-height: 38px;
    box-sizing: border-box;
    gap: var(--space-xs);
    align-items: center;
    border: 0;
    border-radius: 6px;
    padding: 8px 10px;
    color: inherit;
    background: transparent;
    font: inherit;
    font-size: var(--text-label);
    font-weight: var(--weight-semibold);
    text-align: left;
    text-decoration: none;
    white-space: nowrap;
    cursor: pointer;
  }

  .guild-context-menu button:disabled {
    opacity: 0.48;
    cursor: not-allowed;
  }

  .guild-context-menu button > span,
  .guild-context-menu a > span {
    flex: 1 1 auto;
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .guild-context-menu button > .submenu-radio-indicator,
  .guild-context-menu button > .submenu-check-indicator {
    flex: 0 0 auto;
  }

  .guild-menu-item-copy {
    display: grid;
    gap: 2px;
    white-space: normal;
  }

  .guild-menu-item-copy > small {
    color: var(--text-muted);
    font-size: 0.72rem;
    font-weight: var(--weight-regular);
    line-height: 1.3;
  }

  .guild-context-menu button:hover:not(:disabled) .guild-menu-item-copy > small,
  .guild-context-menu button:focus-visible:not(:disabled) .guild-menu-item-copy > small {
    color: color-mix(in srgb, var(--text-inverse) 84%, transparent);
  }

  .submenu-radio-indicator {
    display: grid;
    place-items: center;
    width: 16px;
    height: 16px;
    border: 2px solid var(--text-muted);
    border-radius: 50%;
    box-sizing: border-box;
  }

  .submenu-radio-indicator.checked {
    border-color: var(--accent);
  }

  .submenu-radio-indicator.checked::after {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: var(--accent);
    content: '';
  }

  .submenu-check-indicator {
    display: grid;
    place-items: center;
    width: 17px;
    height: 17px;
    border: 1.5px solid var(--text-muted);
    border-radius: 5px;
    box-sizing: border-box;
  }

  .submenu-check-indicator.checked {
    border-color: var(--accent);
    background: var(--accent);
    color: var(--on-accent);
  }

  .guild-context-menu button:hover:not(:disabled) .submenu-radio-indicator,
  .guild-context-menu button:focus-visible:not(:disabled) .submenu-radio-indicator {
    border-color: var(--text-inverse);
  }

  .guild-context-menu button:hover:not(:disabled) .submenu-radio-indicator.checked::after,
  .guild-context-menu button:focus-visible:not(:disabled) .submenu-radio-indicator.checked::after {
    background: var(--text-inverse);
  }

  .guild-context-menu button:hover:not(:disabled) .submenu-check-indicator,
  .guild-context-menu button:focus-visible:not(:disabled) .submenu-check-indicator {
    border-color: var(--text-inverse);
  }

  .guild-context-menu button :global(svg),
  .guild-context-menu a :global(svg) {
    flex: 0 0 auto;
  }

  .guild-context-menu button:hover:not(:disabled),
  .guild-context-menu button:focus-visible:not(:disabled),
  .guild-context-menu a:hover,
  .guild-context-menu a:focus-visible {
    outline: 0;
    color: var(--text-inverse);
    background: var(--accent);
  }

  .guild-folder {
    position: relative;
    display: grid;
    flex: 0 0 auto;
    justify-items: center;
    gap: 0.55rem;
    width: 58px;
    border-radius: 20px;
    padding: 5px;
    background: color-mix(in srgb, var(--folder-color) 23%, var(--rail));
  }

  .guild-folder.collapsed.rail-has-unread:not(.active)::before {
    position: absolute;
    top: 29px;
    left: -7px;
    width: 4px;
    height: 10px;
    border-radius: 0 6px 6px 0;
    background: var(--rail-text);
    transform: translateY(-50%);
    content: '';
  }

  .guild-spine.rail-drop-active {
    box-shadow: inset 0 0 0 2px color-mix(in srgb, var(--accent) 70%, transparent);
  }

  .spine-create {
    display: grid;
    width: 48px;
    height: 48px;
    min-width: 48px;
    min-height: 48px;
    flex: 0 0 auto;
    place-items: center;
    padding: 0;
    color: var(--accent-text);
    border: 0;
    border-radius: 17px;
    background: var(--rail-hover);
    cursor: pointer;
    transition:
      border-radius 150ms ease,
      color 150ms ease,
      background-color 150ms ease,
      transform 150ms ease;
  }

  .spine-create:hover {
    color: var(--on-accent);
    border-radius: 13px;
    background: var(--accent);
    transform: translateY(-1px);
  }

  .spine-create:focus-visible {
    outline: 2px solid var(--rail-text);
    outline-offset: 2px;
  }

  .spine-create :global(svg) {
    fill: none;
  }

  .guild-folder.active {
    box-shadow: inset 3px 0 var(--rail-text);
  }

  .guild-folder.collapsed {
    padding: 5px;
  }

  .guild-folder-toggle {
    position: relative;
    display: grid;
    width: 48px;
    height: 48px;
    place-items: center;
    border: 0;
    border-radius: 15px;
    padding: 6px;
    color: var(--rail-text);
    background: color-mix(in srgb, var(--folder-color) 32%, var(--rail-hover));
    cursor: pointer;
    box-shadow: inset 0 0 0 3px var(--folder-color);
  }
  .folder-edit {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 2px;
    width: 50px;
    min-height: 32px;
    padding: 2px;
    border: 0;
    border-radius: 9px;
    background: var(--rail-hover);
    color: var(--rail-text);
    font-size: 11px;
    cursor: pointer;
  }
  .folder-edit:hover {
    box-shadow: inset 0 0 0 1px var(--folder-color);
  }
  .folder-preview {
    display: grid;
    width: 36px;
    height: 36px;
    grid-template-columns: repeat(2, 1fr);
    grid-template-rows: repeat(2, 1fr);
    gap: 2px;
    overflow: hidden;
  }

  .folder-preview :global(img),
  .folder-preview :global(canvas),
  .folder-preview i {
    position: static;
    display: grid;
    width: 17px;
    height: 17px;
    min-width: 17px;
    min-height: 17px;
    border-radius: 5px;
    place-items: center;
    object-fit: cover;
    font-size: 0.55rem;
    font-style: normal;
    background: var(--rail);
  }

  .folder-members {
    display: grid;
    gap: 0.55rem;
  }

  .folder-members a {
    position: relative;
    display: grid;
    width: 48px;
    height: 48px;
    place-items: center;
    overflow: visible;
    border-radius: 17px;
    color: var(--rail-text);
    background: var(--rail-hover);
    font-family: var(--font-display);
    font-size: 0.76rem;
    font-weight: 820;
    text-decoration: none;
  }

  .folder-members a.rail-has-unread:not(.active)::before {
    position: absolute;
    top: 50%;
    left: -12px;
    width: 4px;
    height: 10px;
    border-radius: 0 6px 6px 0;
    background: var(--rail-text);
    transform: translateY(-50%);
    transition: height 150ms ease;
    content: '';
  }

  .folder-members a.rail-has-unread:not(.active):hover::before {
    height: 20px;
  }

  .folder-members a.active {
    border-radius: 13px;
    outline: 2px solid var(--accent);
  }

  .folder-members a :global(img),
  .folder-members a :global(canvas) {
    position: absolute;
    inset: 0;
    display: block;
    width: 100%;
    height: 100%;
    min-width: 100%;
    min-height: 100%;
    max-width: 100%;
    max-height: 100%;
    border-radius: inherit;
    object-fit: cover;
    object-position: center;
  }

  .dragging {
    opacity: 0.42;
  }

  .guild-navigation-error {
    width: 34px;
    height: 34px;
    flex: 0 0 auto;
    border: 1px solid var(--danger);
    border-radius: 999px;
    color: var(--danger);
    background: transparent;
    font-weight: 900;
    cursor: pointer;
  }

  .guild-group-dialog {
    width: min(440px, calc(100% - 24px));
    max-height: calc(100dvh - 32px);
    margin: auto;
    padding: clamp(16px, 4vw, 24px);
    border: 1px solid var(--line);
    border-radius: 20px;
    background: var(--surface);
    color: var(--text);
    box-shadow: var(--shadow-lg);
  }
  .guild-group-dialog::backdrop {
    background: rgb(0 0 0 / 62%);
  }
  form {
    display: grid;
    gap: 16px;
    grid-template-columns: minmax(0, 1fr);
  }
  h2,
  fieldset,
  legend {
    margin: 0;
    padding: 0;
    border: 0;
    min-width: 0;
  }
  legend,
  form > label {
    font-weight: var(--weight-bold);
  }
  form > label {
    display: grid;
    gap: 6px;
  }
  form > label input {
    width: 100%;
    min-width: 0;
  }
  .palette,
  .actions {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 8px;
    margin-top: 8px;
  }
  .actions {
    justify-content: flex-end;
  }
  .danger-text-button {
    margin-right: auto;
    padding-inline: 4px;
  }
  .palette button {
    display: grid;
    place-items: center;
    border: 0;
    padding: 0;
    width: clamp(32px, 10vw, 40px);
    aspect-ratio: 1;
    border-radius: 50%;
    color: white;
    cursor: pointer;
  }
  .palette button[aria-pressed='true'] {
    outline: 2px solid var(--text);
    outline-offset: 2px;
  }
  .choices {
    margin-top: 8px;
    max-height: min(32dvh, 240px);
    overflow: auto;
    border: 1px solid var(--line);
    border-radius: 12px;
  }
  .choices label {
    display: flex;
    align-items: center;
    gap: 12px;
    padding: 9px 12px;
    cursor: pointer;
    overflow-wrap: anywhere;
  }
  .choices label:hover,
  .choices label:has(:checked) {
    background: var(--surface-hover);
  }
  .choices input {
    width: 18px;
    height: 18px;
    flex: none;
    accent-color: var(--accent);
  }
  .guild-group-dialog small {
    display: block;
    color: var(--text-muted);
  }
  @media (max-width: 420px) {
    .danger-text-button {
      width: 100%;
    }
  }
</style>
