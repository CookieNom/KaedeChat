<script lang="ts">
  import { dismissOnBackdrop } from '$lib/ui/dismiss-on-backdrop';
  import { guildLandingPath } from '$lib/navigation/guild-landing';
  import { statusText, statusClock } from '$lib/chat/status';
  import PresenceIndicator from '$lib/components/PresenceIndicator.svelte';
  import AccountPanel from '$lib/components/AccountPanel.svelte';
  import { chatEntities } from '$lib/stores/entities.svelte';
  import { t } from '$lib/ui/locale';

  import { goto } from '$app/navigation';
  import { resolve } from '$app/paths';
  import { page } from '$app/state';
  import { shouldAllowNativeContextMenu } from '$lib/ui/context-menu';
  import ContextMenu, { type ContextMenuItem } from '$lib/components/ContextMenu.svelte';
  import DirectMessageContextMenu from '$lib/components/DirectMessageContextMenu.svelte';
  import {
    contextMenuAnchorFromEvent,
    isRelationshipMutating,
    changeRelationship
  } from '$lib/chat/relationship-actions.svelte';
  import {
    canMarkUnread,
    markConversationUnread,
    markConversationsRead
  } from '$lib/notifications/read-actions';
  import { api, ApiError, userErrorMessage } from '$lib/api/client';
  import { apiErrorMessage } from '$lib/api/errors';
  import { firstNavigableChannel } from '$lib/chat/channels';
  import { invitedChannel, loadInvitePreview } from '$lib/chat/invite-preview';
  import { filterDmFriends, friendsWithoutVisibleDm } from '$lib/chat/dm-picker';
  import { dmTitle, isGroupDm, promoteDirectMessage } from '$lib/chat/direct-messages';
  import { leaveGroupDm } from '$lib/chat/group-dm';
  import { normalizeInviteReference } from '$lib/chat/invites';
  import { entityKey, entityRef, sameEntity } from '$lib/chat/refs';
  import type {
    Channel,
    Guild,
    Message,
    MessageSearchResult,
    ReadStateStatus,
    Relationship,
    UserSummary
  } from '$lib/chat/types';
  import {
    applyUserProfileToHomeProjections,
    isApplicationUser,
    isSystemUser,
    SYSTEM_AVATAR_URL,
    userDisplayName,
    userPublicHandle
  } from '$lib/chat/users';
  import { GATEWAY_SESSION_RESET_EVENT, type Dispatch } from '$lib/gateway/client';
  import { authenticatedGateway } from '$lib/gateway/runtime.svelte';
  import { DispatchReplayBuffer, type DispatchBatch } from '$lib/gateway/recovery';
  import { lastVisitedChannel } from '$lib/navigation/history';
  import { directMessagePath, guildChannelPath } from '$lib/navigation/routes';
  import { assetUrl } from '$lib/media/assets';
  import {
    directMessageUnreadCount,
    guildHasAnyUnreadOrMention,
    guildHasUnread,
    guildMentionCount
  } from '$lib/notifications/counts';
  import {
    browserNotifications,
    guildMentionOptionsForChannel
  } from '$lib/notifications/browser.svelte';
  import { applyIncomingMessage, applyReadStateDispatch } from '$lib/notifications/read-state';
  import UserProfileCard from '$lib/components/UserProfileCard.svelte';
  import { guildNavigation } from '$lib/stores/guild-navigation.svelte';
  import { reconcileGuildNavigation } from '$lib/guild-navigation';
  import GuildRail from '$lib/components/GuildRail.svelte';
  import Icon from '$lib/components/Icon.svelte';
  import MessageSearch from '$lib/components/MessageSearch.svelte';
  import NewMessageDialog from '$lib/components/NewMessageDialog.svelte';
  import { onMount, tick } from 'svelte';

  let guilds = $state<Guild[]>([]);
  let rail: GuildRail;
  const guildLayout = $derived(reconcileGuildNavigation(guildNavigation.navigation, guilds));
  const guildsByKey = $derived(new Map(guilds.map((guild) => [entityKey(guild), guild])));
  const canCreateGroup = $derived(
    guildLayout.items.filter((item) => item.kind === 'guild').length >= 2
  );
  let directMessages = $state<Channel[]>([]);
  let readStates = $state<ReadStateStatus[]>([]);
  let relationships = $state<Relationship[]>([]);
  let currentUser = $state<UserSummary | null>(null);
  let name = $state('');
  let handle = $state('');
  let friendHandle = $state('');
  let invite = $state('');
  let error = $state('');
  let notice = $state('');
  let busy = $state(false);
  type RowAction = 'accept' | 'dismiss-request' | 'remove' | 'unblock';
  let mutatingRelationshipActions = $state<Record<string, RowAction>>({});
  let failedAvatars = $state<Record<string, true>>({});
  let loading = $state(true);
  let navigationOpen = $state(false);
  let navigationDrawer: HTMLElement | null = null;
  let navigationToggle: HTMLButtonElement | null = null;
  let navigationClose: HTMLButtonElement | null = null;
  let messageDialog = $state<HTMLDialogElement | null>(null);
  let messageSearchOpen = $state(false);
  let newMessageOpen = $state(false);
  let messageDialogError = $state('');
  let messageMode = $state<'direct' | 'group'>('direct');
  let groupName = $state('');
  let groupMemberKeys = $state<string[]>([]);
  let profilePopover = $state<{ user: UserSummary; x: number; y: number } | null>(null);
  let profileLookupGeneration = 0;
  let loadGeneration = 0;
  let snapshotGeneration = 0;
  let guildRevision = 0;
  let relationshipRevision = 0;
  let lastVisited = $state<string | null>(null);
  const dispatches = new DispatchReplayBuffer<Dispatch>();
  const friendsView = $derived(page.url.pathname.replace(/\/+$/, '').endsWith('/home/friends'));
  const friends = $derived(relationships.filter((item) => item.type === 'friend'));
  const incomingRequests = $derived(relationships.filter((item) => item.type === 'pending_in'));
  const outgoingRequests = $derived(relationships.filter((item) => item.type === 'pending_out'));
  const blockedUsers = $derived(relationships.filter((item) => item.type === 'blocked'));
  type FriendsSection = 'friends' | 'pending' | 'blocked' | 'add';
  let selectedSection = $state<FriendsSection | null>(null);
  const pendingCount = $derived(incomingRequests.length + outgoingRequests.length);
  const friendsSection = $derived(
    selectedSection === 'pending' && !pendingCount
      ? 'friends'
      : (selectedSection ??
          (incomingRequests.length || (!friends.length && outgoingRequests.length)
            ? 'pending'
            : 'friends'))
  );
  const newDmFriends = $derived(friendsWithoutVisibleDm(relationships, directMessages));
  const filteredNewDmFriends = $derived(filterDmFriends(newDmFriends, handle));
  const groupFriends = $derived(friends.map((item) => item.user));
  const filteredGroupFriends = $derived(filterDmFriends(groupFriends, handle));
  const homeUnreadCount = $derived(directMessageUnreadCount(readStates));

  function openNavigation() {
    navigationOpen = true;
    void tick().then(() => navigationClose?.focus());
  }

  function closeNavigation(restoreFocus = true) {
    if (!navigationOpen) return;
    navigationOpen = false;
    if (restoreFocus) void tick().then(() => navigationToggle?.focus());
  }

  function navigationKeydown(event: KeyboardEvent) {
    if (!navigationOpen || !navigationDrawer) return;
    if (profilePopover || dmContextMenu || relationshipContextMenu) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      closeNavigation();
      return;
    }
    if (event.key !== 'Tab') return;
    const focusable = Array.from(
      navigationDrawer.querySelectorAll<HTMLElement>(
        'a[href], button:not(:disabled), input:not(:disabled), [tabindex]:not([tabindex="-1"])'
      )
    ).filter((element) => !element.hasAttribute('hidden'));
    if (!focusable.length) {
      event.preventDefault();
      return;
    }
    const first = focusable[0];
    const last = focusable.at(-1)!;
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }

  function openCommandSwitcher() {
    window.dispatchEvent(new Event('kaede:open-command-switcher'));
  }

  function jumpToSearchResult(result: MessageSearchResult) {
    window.location.assign(
      `${directMessagePath(result.channel)}?${new URLSearchParams({ around: entityRef(result.message) })}`
    );
  }

  function applyDispatch(dispatch: Dispatch) {
    if (dispatch.t === 'READ_STATE_UPDATE') {
      const update = dispatch.d as {
        channel_id: string;
        channel_domain: string;
        last_message_id: string | null;
        last_message_domain: string | null;
        mention_count: number;
      };
      readStates = applyReadStateDispatch(readStates, update);
    } else if (dispatch.t === 'MESSAGE_CREATE') {
      const message = dispatch.d as Message;
      const directMessage = directMessages.find(
        (item) => item.id === message.channel_id && item.origin_domain === message.channel_domain
      );
      const channel =
        directMessage ??
        guilds
          .flatMap((guild) => guild.channels ?? [])
          .find(
            (item) =>
              item.id === message.channel_id && item.origin_domain === message.channel_domain
          ) ??
        null;
      readStates = applyIncomingMessage(
        readStates,
        message,
        currentUser,
        channel,
        guildMentionOptionsForChannel(channel, currentUser)
      );
      if (directMessage) directMessages = promoteDirectMessage(directMessages, directMessage);
    } else if (dispatch.t === 'CHANNEL_CREATE') {
      const channel = dispatch.d as Channel;
      if (
        (channel.type === 1 || channel.type === 3) &&
        !directMessages.some((item) => sameEntity(item, channel))
      ) {
        directMessages = promoteDirectMessage(directMessages, channel);
        if (!channel.dm_previous_id && channel.type === 1)
          notice = $t('ui_your_direct_message_request_is_ready_6e7d0a8c');
      }
    } else if (dispatch.t === 'DM_CONSENT_UPDATE') {
      const update = dispatch.d as Channel;
      directMessages = directMessages.map((room) =>
        sameEntity(room, update)
          ? { ...room, continuation_requester: update.continuation_requester }
          : room
      );
    } else if (dispatch.t === 'CHANNEL_UPDATE') {
      const channel = dispatch.d as Channel;
      if (channel.type === 1 || channel.type === 3) {
        directMessages = promoteDirectMessage(directMessages, channel);
      }
    } else if (dispatch.t === 'CHANNEL_DELETE') {
      const channel = dispatch.d as Pick<Channel, 'id' | 'origin_domain'>;
      directMessages = directMessages.filter((item) => !sameEntity(item, channel));
    } else if (dispatch.t === 'DM_OPEN_REJECTED') {
      const rejected = dispatch.d as { code?: string };
      notice = '';
      error = apiErrorMessage(rejected.code ?? 'CANNOT_DM_USER', 403, {});
    } else if (dispatch.t === 'USER_UPDATE') {
      const update = dispatch.d as {
        relationship?: {
          type: Relationship['type'] | 'none';
          user: UserSummary;
          error_code?: string;
        };
      } & Partial<UserSummary>;
      if (update.relationship) {
        const key = entityKey(update.relationship.user);
        if (update.relationship.type === 'none') {
          relationships = relationships.filter((item) => entityKey(item.user) !== key);
        } else {
          const next: Relationship = {
            type: update.relationship.type,
            user: update.relationship.user,
            created_at: new Date().toISOString(),
            updated_at: new Date().toISOString()
          };
          const index = relationships.findIndex((item) => entityKey(item.user) === key);
          relationships =
            index === -1
              ? [next, ...relationships]
              : relationships.map((item, itemIndex) => (itemIndex === index ? next : item));
        }
        relationshipRevision += 1;
        if (update.relationship.error_code) {
          notice = '';
          error = apiErrorMessage(update.relationship.error_code, 507, {});
        }
      }
      const profileUser =
        update.relationship?.user ??
        (update.id && update.origin_domain ? (update as UserSummary) : null);
      if (profileUser) {
        const projected = applyUserProfileToHomeProjections(
          directMessages,
          relationships,
          profilePopover?.user ?? null,
          profileUser
        );
        directMessages = projected.directMessages;
        relationships = projected.relationships;
        if (profilePopover && projected.selectedUser) {
          profilePopover = { ...profilePopover, user: projected.selectedUser };
        }
        if (currentUser && entityKey(currentUser) === entityKey(profileUser)) {
          currentUser = { ...currentUser, ...profileUser };
        }
      }
    }
  }

  function unreadFor(channel: Channel): ReadStateStatus | undefined {
    return readStates.find(
      (state) => state.channel_id === channel.id && state.channel_domain === channel.origin_domain
    );
  }

  function guildUnread(guild: Guild): number {
    return guildMentionCount(readStates, guild);
  }

  onMount(() => {
    lastVisited = lastVisitedChannel(localStorage);
    const gateway = authenticatedGateway.client;
    const desktopViewport = window.matchMedia('(min-width: 741px)');
    const viewportChanged = () => {
      if (desktopViewport.matches) closeNavigation(false);
    };
    const routeGeneration = ++loadGeneration;
    const receive = (event: Event) => {
      const dispatch = (event as CustomEvent<Dispatch>).detail;
      if (!dispatches.push(dispatch)) applyDispatch(dispatch);
    };
    const sessionReset = () => refreshOverview(routeGeneration, true);
    gateway.addEventListener('dispatch', receive);
    gateway.addEventListener(GATEWAY_SESSION_RESET_EVENT, sessionReset);
    desktopViewport.addEventListener('change', viewportChanged);
    viewportChanged();
    refreshOverview(routeGeneration, false);
    return () => {
      loadGeneration += 1;
      snapshotGeneration += 1;
      dispatches.clear();
      gateway.removeEventListener('dispatch', receive);
      gateway.removeEventListener(GATEWAY_SESSION_RESET_EVENT, sessionReset);
      desktopViewport.removeEventListener('change', viewportChanged);
    };
  });

  function refreshOverview(routeGeneration: number, recovering: boolean) {
    const snapshot = ++snapshotGeneration;
    const batch = dispatches.begin();
    const startingGuildRevision = guildRevision;
    const startingRelationshipRevision = relationshipRevision;
    void load(
      routeGeneration,
      snapshot,
      batch,
      recovering,
      startingGuildRevision,
      startingRelationshipRevision
    );
  }

  function retryOverview() {
    error = '';
    loading = true;
    refreshOverview(loadGeneration, false);
  }

  function replay(batch: DispatchBatch<Dispatch>): boolean {
    const buffered = dispatches.finish(batch);
    if (buffered === null) return false;
    for (const dispatch of buffered) applyDispatch(dispatch);
    return true;
  }

  async function load(
    routeGeneration: number,
    snapshot: number,
    batch: DispatchBatch<Dispatch>,
    recovering: boolean,
    startingGuildRevision: number,
    startingRelationshipRevision: number
  ) {
    try {
      const [loadedGuilds, loadedDms, loadedReadStates, loadedRelationships, loadedUser] =
        await Promise.all([
          api<Guild[]>('/users/@me/guilds'),
          api<Channel[]>('/users/@me/channels'),
          api<ReadStateStatus[]>('/users/@me/read-states'),
          chatEntities.currentUser ? null : api<Relationship[]>('/users/@me/relationships'),
          api<UserSummary>('/users/@me')
        ]);
      if (routeGeneration !== loadGeneration || snapshot !== snapshotGeneration) return;
      if (guildRevision === startingGuildRevision) guilds = loadedGuilds;
      directMessages = loadedDms;
      readStates = loadedReadStates;
      if (relationshipRevision === startingRelationshipRevision) {
        if (loadedRelationships && !chatEntities.currentUser) {
          chatEntities.relationships.replace(loadedRelationships);
        }
        relationships = [...chatEntities.relationships.values];
      }
      currentUser = loadedUser;
      replay(batch);
      error = '';
      loading = false;
    } catch (caught) {
      if (routeGeneration !== loadGeneration || snapshot !== snapshotGeneration) return;
      replay(batch);
      if (caught instanceof ApiError && caught.status === 401) {
        window.location.replace(resolve('login'));
      } else if (!recovering || !error) {
        error = userErrorMessage(
          caught,
          $t('ui_could_not_load_your_conversations_try_again_72f219e2')
        );
      }
      loading = false;
    }
  }

  async function updateRelationship(user: Relationship['user'], action: RowAction) {
    const key = entityKey(user);
    if (mutatingRelationshipActions[key] || isRelationshipMutating(user)) return;
    const generation = loadGeneration;
    mutatingRelationshipActions = { ...mutatingRelationshipActions, [key]: action };
    error = '';
    notice = '';
    try {
      const prior = relationships.find((item) => sameEntity(item.user, user))?.type;
      const updated = await changeRelationship(user, action);
      if (!updated || generation !== loadGeneration) return;
      relationships = updated;
      relationshipRevision += 1;
      notice =
        action === 'accept'
          ? $t('friend_request_accepted')
          : action === 'unblock'
            ? $t('dm_user_unblocked')
            : prior === 'friend'
              ? $t('dm_friend_removed')
              : prior === 'pending_in'
                ? $t('friend_request_ignored')
                : $t('friend_request_cancelled');
    } catch (caught) {
      if (generation !== loadGeneration) return;
      error = userErrorMessage(
        caught,
        $t('ui_could_not_update_this_relationship_try_again_6b69ab67')
      );
    } finally {
      if (generation === loadGeneration) {
        const next = { ...mutatingRelationshipActions };
        delete next[key];
        mutatingRelationshipActions = next;
      }
    }
  }

  async function requestFriendship() {
    if (busy || !friendHandle.trim()) return;
    const generation = loadGeneration;
    busy = true;
    error = '';
    notice = '';
    try {
      const result = await api<Relationship>('/users/@me/relationships', {
        method: 'POST',
        body: JSON.stringify({ handle: friendHandle.trim() })
      });
      if (generation !== loadGeneration) return;
      if (chatEntities.isBlocked(result.user)) return;
      chatEntities.relationships.upsert(result);
      relationships = [...chatEntities.relationships.values];
      relationshipRevision += 1;
      friendHandle = '';
      selectedSection = result.type === 'friend' ? 'friends' : 'pending';
      notice =
        result.type === 'friend'
          ? $t('friend_request_accepted')
          : $t('ui_friend_request_sent_e05e1bac');
    } catch (caught) {
      if (generation !== loadGeneration) return;
      error = userErrorMessage(
        caught,
        $t('ui_could_not_send_the_friend_request_try_again_15d79fcb')
      );
    } finally {
      if (generation === loadGeneration) busy = false;
    }
  }

  async function createGuild() {
    if (busy) return;
    const generation = loadGeneration;
    busy = true;
    error = '';
    try {
      const guild = await api<Guild>('/guilds', {
        method: 'POST',
        body: JSON.stringify({ name })
      });
      if (generation !== loadGeneration) return;
      const channel = firstNavigableChannel(guild.channels);
      if (channel) {
        window.location.assign(guildChannelPath(guild, channel));
      }
    } catch (caught) {
      if (generation !== loadGeneration) return;
      error = userErrorMessage(
        caught,
        $t('ui_could_not_create_the_guild_check_its_details__bfed72cf')
      );
    } finally {
      if (generation === loadGeneration) busy = false;
    }
  }

  async function openDirectMessage(targetHandle = handle) {
    if (busy || !targetHandle.trim()) return;
    const generation = loadGeneration;
    busy = true;
    error = '';
    messageDialogError = '';
    notice = '';
    try {
      const result = await api<
        Channel | { status: 'queued'; operation_id: string; pair_key: string }
      >('/users/@me/channels', {
        method: 'POST',
        body: JSON.stringify({ handle: targetHandle.trim() })
      });
      if (generation !== loadGeneration) return;
      if ('status' in result) {
        notice = $t('ui_the_recipient_s_instance_is_unavailable_your__f9ccf77b');
        messageDialog?.close();
        return;
      }
      messageDialog?.close();
      window.location.assign(directMessagePath(result));
    } catch (caught) {
      if (generation !== loadGeneration) return;
      const message =
        caught instanceof ApiError &&
        (caught.code === 'CANNOT_DM_USER' || caught.code === 'DM_PRIVACY_REJECTED')
          ? 'This person’s privacy settings do not allow a direct message.'
          : userErrorMessage(caught, $t('ui_could_not_open_the_conversation_try_again_6fdfb40a'));
      if (messageDialog?.open) messageDialogError = message;
      else error = message;
    } finally {
      if (generation === loadGeneration) busy = false;
    }
  }

  async function createGroupMessage() {
    if (busy || groupMemberKeys.length < 2) return;
    const generation = loadGeneration;
    busy = true;
    error = '';
    messageDialogError = '';
    notice = '';
    try {
      const handles = groupFriends
        .filter((friend) => groupMemberKeys.includes(entityKey(friend)))
        .map(userPublicHandle)
        .filter((value): value is string => Boolean(value));
      const result = await api<Channel>('/users/@me/channels/group', {
        method: 'POST',
        body: JSON.stringify({ handles, name: groupName.trim() || null })
      });
      if (generation !== loadGeneration) return;
      messageDialog?.close();
      window.location.assign(directMessagePath(result));
    } catch (caught) {
      if (generation !== loadGeneration) return;
      messageDialogError = userErrorMessage(
        caught,
        $t('ui_could_not_create_the_group_conversation_check_86f631d0')
      );
    } finally {
      if (generation === loadGeneration) busy = false;
    }
  }

  function toggleGroupFriend(user: UserSummary) {
    const key = entityKey(user);
    groupMemberKeys = groupMemberKeys.includes(key)
      ? groupMemberKeys.filter((item) => item !== key)
      : [...groupMemberKeys, key];
    messageDialogError = '';
  }

  function selectMessageFriend(user: UserSummary) {
    const publicHandle = userPublicHandle(user);
    if (!publicHandle) return;
    handle = publicHandle;
    messageDialogError = '';
  }

  function openUserProfile(targetUser: UserSummary, anchor: { x: number; y: number }) {
    const key = entityKey(targetUser);
    const cachedUser = chatEntities.users.get(key);
    const relationshipUser = relationships.find((item) => sameEntity(item.user, targetUser))?.user;
    const mergedUser: UserSummary = {
      ...(cachedUser ?? targetUser),
      ...(relationshipUser ?? {}),
      ...targetUser
    };
    profilePopover = { user: mergedUser, x: anchor.x, y: anchor.y };
    const lookupGeneration = ++profileLookupGeneration;
    const routeGeneration = loadGeneration;
    const publicHandle = userPublicHandle(mergedUser);
    const isSelf = Boolean(currentUser && sameEntity(currentUser, mergedUser));
    if (!publicHandle || isSelf || isSystemUser(mergedUser)) return;
    void api<UserSummary>(`/users/lookup?handle=${encodeURIComponent(publicHandle)}`)
      .then((resolved) => {
        if (
          routeGeneration !== loadGeneration ||
          lookupGeneration !== profileLookupGeneration ||
          !resolved ||
          !sameEntity(resolved, mergedUser)
        ) {
          return;
        }
        chatEntities.applyUserProfile(resolved);
        const projected = applyUserProfileToHomeProjections(
          directMessages,
          relationships,
          profilePopover?.user ?? null,
          resolved
        );
        directMessages = projected.directMessages;
        relationships = projected.relationships;
        if (profilePopover && projected.selectedUser && sameEntity(profilePopover.user, resolved)) {
          profilePopover = { ...profilePopover, user: projected.selectedUser };
        }
      })
      .catch(() => {
        // Keep the cached profile snapshot visible when remote lookup is offline.
      });
  }

  function showIdentityProfile(user: UserSummary, event: MouseEvent) {
    const trigger = event.currentTarget as HTMLElement;
    const avatar = trigger.querySelector<HTMLElement>('.avatar') ?? trigger;
    const bounds = avatar.getBoundingClientRect();
    openUserProfile(user, { x: Math.round(bounds.right + 8), y: Math.round(bounds.top) });
  }

  function showProfile(user: UserSummary, event: MouseEvent) {
    const bounds = (event.currentTarget as HTMLElement).getBoundingClientRect();
    openUserProfile(user, { x: Math.round(bounds.left), y: Math.round(bounds.bottom + 6) });
  }

  async function joinGuild() {
    if (busy) return;
    const inviteReference = normalizeInviteReference(invite);
    if (!inviteReference) {
      error = $t('ui_enter_an_invite_code_or_a_complete_kaede_invi_7a08e98d');
      return;
    }
    const generation = loadGeneration;
    busy = true;
    error = '';
    try {
      const preview = await loadInvitePreview(inviteReference);
      if (generation !== loadGeneration) return;
      const guild = await api<Guild>(`/invites/${encodeURIComponent(inviteReference)}`, {
        method: 'POST'
      });
      if (generation !== loadGeneration) return;
      const loadedGuilds = await api<Guild[]>('/users/@me/guilds');
      if (generation !== loadGeneration) return;
      guilds = loadedGuilds;
      guildRevision += 1;
      const joined = guilds.find((item) => sameEntity(item, guild));
      const channel = joined ? invitedChannel(joined, preview.channel_id) : null;
      if (joined && channel) window.location.assign(guildChannelPath(joined, channel));
    } catch (caught) {
      if (generation !== loadGeneration) return;
      error = userErrorMessage(
        caught,
        $t('ui_could_not_join_this_guild_check_the_invite_an_bea468bc')
      );
    } finally {
      if (generation === loadGeneration) busy = false;
    }
  }
  let dmContextMenu = $state<{
    channel: Channel;
    x: number;
    y: number;
    trigger: HTMLElement | null;
  } | null>(null);
  let relationshipContextMenu = $state<{
    user: UserSummary;
    x: number;
    y: number;
    trigger: HTMLElement | null;
  } | null>(null);
  let markingDmReadKey = $state<string | null>(null);

  function closeDmContextMenu(restoreFocus = false) {
    const trigger = dmContextMenu?.trigger ?? null;
    dmContextMenu = null;
    if (restoreFocus && trigger) void tick().then(() => trigger.focus());
  }

  function closeRelationshipContextMenu(restoreFocus = false) {
    const trigger = relationshipContextMenu?.trigger ?? null;
    relationshipContextMenu = null;
    if (restoreFocus && trigger) void tick().then(() => trigger.focus());
  }

  function openDmContextMenu(event: MouseEvent, channel: Channel) {
    if (shouldAllowNativeContextMenu(event.target)) return;
    event.preventDefault();
    event.stopPropagation();
    relationshipContextMenu = null;
    const anchor = contextMenuAnchorFromEvent(event);
    dmContextMenu = { channel, x: anchor.x, y: anchor.y, trigger: anchor.trigger };
  }

  function openDmContextMenuFromKeyboard(event: KeyboardEvent, channel: Channel) {
    if (event.key !== 'ContextMenu' && !(event.shiftKey && event.key === 'F10')) return;
    if (event.target !== event.currentTarget || !(event.currentTarget instanceof HTMLElement))
      return;
    event.preventDefault();
    event.stopPropagation();
    relationshipContextMenu = null;
    const bounds = event.currentTarget.getBoundingClientRect();
    dmContextMenu = {
      channel,
      x: Math.round(bounds.left + Math.min(bounds.width, 32)),
      y: Math.round(bounds.top + Math.min(bounds.height, 24)),
      trigger: event.currentTarget
    };
  }

  function openRelationshipContextMenu(event: MouseEvent, targetRelationship: Relationship) {
    if (shouldAllowNativeContextMenu(event.target)) return;
    event.preventDefault();
    event.stopPropagation();
    dmContextMenu = null;
    const anchor = contextMenuAnchorFromEvent(event);
    relationshipContextMenu = {
      user: targetRelationship.user,
      x: anchor.x,
      y: anchor.y,
      trigger: anchor.trigger
    };
  }

  let groupBusy = $state(false);

  async function leaveGroup(target: Channel) {
    if (groupBusy) return;
    groupBusy = true;
    try {
      if (!(await leaveGroupDm(target))) return;
      directMessages = directMessages.filter((item) => !sameEntity(item, target));
    } catch (caught) {
      error = userErrorMessage(caught, $t('ui_could_not_leave_this_group_try_again_0845f089'));
    } finally {
      groupBusy = false;
    }
  }

  async function setDmUnread(target: Channel, unread: boolean) {
    const key = entityKey(target);
    if (markingDmReadKey) return;
    const generation = loadGeneration;
    markingDmReadKey = key;
    error = '';
    try {
      if (unread) await markConversationUnread(target, () => generation === loadGeneration);
      else await markConversationsRead({ channel: entityRef(target) });
      if (generation !== loadGeneration) return;
      readStates = [...chatEntities.readStates.values];
    } catch (caught) {
      if (generation !== loadGeneration) return;
      error = userErrorMessage(
        caught,
        unread
          ? $t('chat_mark_unread_error')
          : $t('ui_could_not_mark_the_channel_as_read_try_again_a173f51d')
      );
    } finally {
      if (markingDmReadKey === key) markingDmReadKey = null;
    }
  }

  async function toggleRelationshipBlock(target: UserSummary, blocked: boolean) {
    const generation = loadGeneration;
    error = '';
    notice = '';
    try {
      const updated = await changeRelationship(target, blocked ? 'block' : 'unblock');
      if (!updated || generation !== loadGeneration) return;
      relationships = updated;
      relationshipRevision += 1;
      notice = blocked ? $t('dm_user_blocked') : $t('dm_user_unblocked');
    } catch (caught) {
      if (generation !== loadGeneration) return;
      error = userErrorMessage(caught, $t('profile_block_failed'));
    }
  }

  const relationshipContextMenuItems = $derived.by((): ContextMenuItem[] => {
    if (!relationshipContextMenu) return [];
    const targetUser = relationshipContextMenu.user;
    const menuX = relationshipContextMenu.x;
    const menuY = relationshipContextMenu.y;
    const activeRelationship = relationships.find((item) => sameEntity(item.user, targetUser));
    const relationType = activeRelationship?.type ?? 'none';
    const publicHandle = userPublicHandle(targetUser);
    const mutating =
      Boolean(mutatingRelationshipActions[entityKey(targetUser)]) ||
      isRelationshipMutating(targetUser);
    const items: ContextMenuItem[] = [
      {
        id: 'view-profile',
        label: $t('ui_view_profile_d4788f25'),
        icon: 'user',
        onSelect: () => {
          openUserProfile(targetUser, { x: menuX, y: menuY });
        }
      }
    ];

    if (relationType !== 'blocked') {
      items.push({
        id: 'message-user',
        label: $t('ui_message_2f77668a'),
        icon: 'message',
        disabled: busy || mutating || !publicHandle,
        subtitle: !publicHandle ? $t('ui_profile_unavailable_158e5a22') : undefined,
        onSelect: () => {
          if (publicHandle) void openDirectMessage(publicHandle);
        }
      });
    }

    if (publicHandle) {
      items.push({
        id: 'copy-username',
        label: $t('ui_copy_username_7ba3cdab'),
        icon: 'copy',
        onSelect: async () => {
          try {
            if (!navigator.clipboard?.writeText) throw new Error('Clipboard unavailable');
            await navigator.clipboard.writeText(`@${publicHandle.replace(/^@/, '')}`);
            notice = $t('dm_username_copied');
          } catch {
            error = $t('dm_clipboard_denied');
          }
        }
      });
    }

    items.push({ kind: 'separator', id: 'sep-friend-actions' });

    if (relationType === 'pending_in') {
      items.push(
        {
          id: 'accept-request',
          label: $t('ui_accept_89713b9c'),
          icon: 'check',
          disabled: mutating,
          onSelect: () => updateRelationship(targetUser, 'accept')
        },
        {
          id: 'ignore-request',
          label: $t('ui_ignore_fce77c34'),
          icon: 'x',
          disabled: mutating,
          onSelect: () => updateRelationship(targetUser, 'dismiss-request')
        }
      );
    } else if (relationType === 'pending_out') {
      items.push({
        id: 'cancel-request',
        label: $t('ui_cancel_request_56196683'),
        icon: 'x',
        disabled: mutating,
        onSelect: () => updateRelationship(targetUser, 'dismiss-request')
      });
    } else if (relationType === 'friend') {
      items.push({
        id: 'remove-friend',
        label: $t('dm_remove_friend'),
        icon: 'x',
        danger: true,
        disabled: mutating,
        subtitle: mutating ? $t('ui_updating_dfe40efe') : undefined,
        onSelect: () => updateRelationship(targetUser, 'remove')
      });
    }

    const isBlocked = relationType === 'blocked';
    items.push({
      id: isBlocked ? 'unblock-user' : 'block-user',
      label: isBlocked ? $t('ui_unblock_712da631') : $t('profile_block'),
      icon: 'shield',
      danger: !isBlocked,
      disabled: mutating || targetUser.profile_resolved === false,
      subtitle:
        targetUser.profile_resolved === false
          ? $t('ui_profile_unavailable_158e5a22')
          : mutating
            ? $t('ui_updating_dfe40efe')
            : undefined,
      onSelect: () => toggleRelationshipBlock(targetUser, !isBlocked)
    });

    return items;
  });
</script>

<!-- eslint-disable svelte/no-navigation-without-resolve -- route helpers resolve the typed template before substituting encoded parameters -->

{#snippet relationshipRow(relationship: Relationship)}
  {@const user = relationship.user}
  {@const key = entityKey(user)}
  {@const avatarSrc = user.avatar_hash ? assetUrl(user.avatar_hash, 'thumbnail_128', user) : ''}
  {@const publicHandle = userPublicHandle(user)}
  {@const formattedHandle = publicHandle ? `@${publicHandle.replace(/^@/, '')}` : null}
  {@const customStatus = statusText(user, $statusClock)}
  {@const bioPreview = user.bio?.replace(/\s+/g, ' ').trim() || ''}
  {@const activeAction = mutatingRelationshipActions[key] ?? null}
  {@const rowBusy = Boolean(activeAction) || isRelationshipMutating(user)}
  <article
    class="relationship-row"
    class:relationship-row-friend={relationship.type === 'friend'}
    oncontextmenu={(event) => openRelationshipContextMenu(event, relationship)}
  >
    <button
      type="button"
      class="relationship-identity"
      aria-label={`${$t('ui_view_profile_d4788f25')}: ${userDisplayName(user)}`}
      onclick={(event) => showIdentityProfile(user, event)}
    >
      <span class="avatar avatar-medium" class:presence-avatar={relationship.type === 'friend'}>
        {#if avatarSrc && !failedAvatars[avatarSrc]}
          <img
            src={avatarSrc}
            alt=""
            referrerpolicy="no-referrer"
            onerror={() => (failedAvatars = { ...failedAvatars, [avatarSrc]: true })}
          />
        {:else}
          {user.profile_resolved === false ? '•' : user.username.slice(0, 1).toUpperCase()}
        {/if}
        {#if relationship.type === 'friend'}
          <PresenceIndicator {user} />
        {/if}
      </span>
      <span class="relationship-copy">
        <span class="relationship-name-line">
          <strong>{userDisplayName(user)}</strong>
          {#if isApplicationUser(user)}
            <small class="relationship-bot-badge">{$t('ui_bot_fb000ced')}</small>
          {/if}
        </span>
        <small class="relationship-meta">
          <span class="relationship-handle"
            >{formattedHandle ?? $t('ui_profile_unavailable_158e5a22')}</span
          >
          {#if relationship.type === 'friend' && customStatus}
            <span class="relationship-meta-sep" aria-hidden="true">·</span>
            <span class="relationship-status">{customStatus}</span>
          {/if}
        </small>
        {#if relationship.type === 'pending_in' && (bioPreview || customStatus)}
          <small class="relationship-preview">{bioPreview || customStatus}</small>
        {/if}
      </span>
    </button>
    <div class="relationship-actions">
      {#if relationship.type !== 'friend'}
        <button
          type="button"
          class="secondary-button small-button relationship-view"
          aria-label={$t('ui_view_profile_d4788f25')}
          title={$t('ui_view_profile_d4788f25')}
          onclick={(event) => showProfile(user, event)}
        >
          <Icon name="user" size={15} /><span>{$t('ui_view_profile_d4788f25')}</span>
        </button>
      {/if}
      {#if relationship.type === 'pending_in'}
        <button
          type="button"
          class="primary-button small-button"
          disabled={rowBusy}
          onclick={() => updateRelationship(user, 'accept')}
        >
          <Icon name="check" size={15} />
          <span
            >{activeAction === 'accept'
              ? $t('ui_updating_dfe40efe')
              : $t('ui_accept_89713b9c')}</span
          >
        </button>
        <button
          type="button"
          class="secondary-button small-button"
          disabled={rowBusy}
          onclick={() => updateRelationship(user, 'dismiss-request')}
        >
          <span
            >{activeAction === 'dismiss-request'
              ? $t('ui_updating_dfe40efe')
              : $t('ui_ignore_fce77c34')}</span
          >
        </button>
      {:else if relationship.type === 'friend'}
        <button
          type="button"
          class="secondary-button small-button"
          disabled={busy || rowBusy || !publicHandle}
          title={!publicHandle ? $t('ui_profile_unavailable_158e5a22') : undefined}
          onclick={() => {
            if (publicHandle) void openDirectMessage(publicHandle);
          }}
        >
          <Icon name="message" size={15} /><span>{$t('ui_message_2f77668a')}</span>
        </button>
        <button
          type="button"
          class="secondary-button small-button relationship-more"
          aria-label={$t('friend_context_menu_label', { name: userDisplayName(user) })}
          title={$t('profile_more_options')}
          aria-haspopup="menu"
          aria-expanded={relationshipContextMenu
            ? sameEntity(relationshipContextMenu.user, user)
            : false}
          onclick={(event) => openRelationshipContextMenu(event, relationship)}
        >
          <Icon name="more" size={18} />
        </button>
      {:else}
        <button
          type="button"
          class="secondary-button small-button"
          disabled={rowBusy}
          onclick={() =>
            updateRelationship(
              user,
              relationship.type === 'blocked' ? 'unblock' : 'dismiss-request'
            )}
        >
          <span>
            {rowBusy
              ? $t('ui_updating_dfe40efe')
              : relationship.type === 'blocked'
                ? $t('ui_unblock_712da631')
                : $t('ui_cancel_request_56196683')}
          </span>
        </button>
      {/if}
    </div>
  </article>
{/snippet}

<svelte:head
  ><title
    >{$t('ui_value0_kaede_chat_4bf52868', {
      value0: friendsView ? $t('ui_friends_bd104d1b') : $t('ui_home_3a786953')
    })}</title
  ></svelte:head
>
<svelte:window onkeydown={navigationKeydown} />

<main class="home-app">
  <GuildRail
    bind:this={rail}
    {guilds}
    homeHref={resolve('home')}
    homeActive
    {homeUnreadCount}
    guildHref={(target) => guildLandingPath(target, currentUser ? entityRef(currentUser) : null)}
    mentionCount={guildUnread}
    hasUnread={(target) =>
      guildHasUnread(readStates, target, browserNotifications.isGuildMuted(target))}
    canMarkRead={(target) => guildHasAnyUnreadOrMention(readStates, target)}
    onMarkedRead={() => {
      readStates = [...chatEntities.readStates.values];
    }}
  />

  {#if navigationOpen}
    <button
      class="mobile-drawer-backdrop"
      aria-label={$t('ui_close_navigation_99904db3')}
      onclick={() => closeNavigation()}
    ></button>
  {/if}
  <aside
    bind:this={navigationDrawer}
    class:open={navigationOpen}
    class="home-sidebar"
    role={navigationOpen ? 'dialog' : undefined}
    aria-modal={navigationOpen ? 'true' : undefined}
    aria-label={$t('ui_home_navigation_199e23a5')}
  >
    <header class="home-brand">
      <span class="brand-mark">K</span>
      <span
        ><strong>{$t('ui_kaede_7d8eeb35')}</strong><small
          >{currentUser?.origin_domain ?? $t('ui_your_instance_2400b87f')}</small
        ></span
      >
      <button
        bind:this={navigationClose}
        class="mobile-sidebar-close"
        type="button"
        aria-label={$t('ui_close_navigation_99904db3')}
        onclick={() => closeNavigation()}
      >
        ×
      </button>
    </header>
    <nav class="home-nav" aria-label={$t('ui_home_3a786953')}>
      <a
        class:active={!friendsView}
        href={resolve('home')}
        aria-current={!friendsView ? 'page' : undefined}
        ><Icon name="home" size={18} />{$t('ui_overview_d4b1ea57')}</a
      >
      <a
        class:active={friendsView}
        href={resolve('home/friends')}
        aria-current={friendsView ? 'page' : undefined}
        ><Icon name="users" size={18} />{$t('ui_friends_requests_2cb22f8b')}
        {#if incomingRequests.length > 0}
          <small class="unread-badge"
            >{incomingRequests.length > 99 ? '99+' : incomingRequests.length}</small
          >
        {/if}</a
      >
    </nav>
    <div class="home-sidebar-heading">
      <span>{$t('ui_direct_messages_95e66705')}</span>
      <button
        type="button"
        aria-label={$t('ui_new_message_78f5975a')}
        title={$t('ui_new_message_78f5975a')}
        onclick={() => (newMessageOpen = true)}><Icon name="plus" size={17} /></button
      >
    </div>
    <nav class="home-dm-list" aria-label={$t('ui_direct_messages_95e66705')}>
      {#each directMessages as channel (entityKey(channel))}
        {@const recipient = channel.recipients?.[0]}
        <a
          href={directMessagePath(channel)}
          onclick={() => closeNavigation(false)}
          oncontextmenu={(event) => openDmContextMenu(event, channel)}
          onkeydown={(event) => openDmContextMenuFromKeyboard(event, channel)}
        >
          <span class="avatar avatar-small presence-avatar">
            {#if isGroupDm(channel)}
              <Icon name="users" size={16} />
            {:else if isSystemUser(recipient)}
              <img src={SYSTEM_AVATAR_URL} alt="" />
            {:else if recipient?.avatar_hash}
              <img src={assetUrl(recipient.avatar_hash, 'thumbnail_128', recipient)} alt="" />
            {:else}
              {recipient?.profile_resolved === false
                ? '•'
                : (recipient?.username.slice(0, 1).toUpperCase() ?? '?')}
            {/if}
            {#if recipient && !isGroupDm(channel)}
              <PresenceIndicator user={recipient} />
            {/if}
          </span>
          <span class="dm-list-label"
            ><strong>{dmTitle(channel, currentUser)}</strong>
            {#if channel.continuation_requester}<small
                >{$t('dm_privacy_asked', { name: channel.continuation_requester })}</small
              >{/if}</span
          >
          {#if unreadFor(channel)?.unread}
            <small class="unread-badge">{Math.max(1, unreadFor(channel)?.mention_count ?? 0)}</small
            >
          {/if}
        </a>
      {:else}
        <p>{$t('ui_no_conversations_yet_52a87373')}</p>
      {/each}
    </nav>
    <div class="sidebar-user-dock">
      <AccountPanel user={currentUser} />
      <a
        class="icon-button"
        href={resolve('settings')}
        aria-label={$t('ui_user_settings_2b363e87')}
      >
        <Icon name="settings" size={18} />
      </a>
    </div>
  </aside>

  <section class="home-main">
    <header class="home-topbar">
      <button
        bind:this={navigationToggle}
        class="mobile-nav-button"
        type="button"
        aria-label={$t('ui_open_navigation_0ed77fd2')}
        aria-expanded={navigationOpen}
        onclick={openNavigation}
      >
        <span></span><span></span><span></span>
      </button>
      <div>
        <strong>{friendsView ? $t('ui_friends_bd104d1b') : $t('ui_home_3a786953')}</strong>
        <span
          >{friendsView
            ? $t('ui_friends_and_pending_requests_3962f04a')
            : $t('ui_your_conversations_and_communities_617b0ac5')}</span
        >
      </div>
      <div class="home-topbar-actions">
        <button
          class="icon-button"
          type="button"
          aria-label={$t('ui_search_direct_messages_e0cc8e00')}
          title={$t('ui_search_direct_messages_e0cc8e00')}
          onclick={() => (messageSearchOpen = true)}
        >
          <Icon name="message" size={19} />
        </button>
        <button
          class="icon-button"
          type="button"
          aria-label={$t('ui_jump_to_a_channel_56b8a4d6')}
          title={$t('ui_jump_to_a_channel_ctrl_k_1e57f483')}
          onclick={openCommandSwitcher}
        >
          <Icon name="search" size={19} />
        </button>
        <a class="icon-button" href={resolve('settings')} aria-label={$t('ui_settings_74a883a0')}>
          <Icon name="settings" size={19} />
        </a>
      </div>
    </header>
    <MessageSearch
      bind:open={messageSearchOpen}
      scope="dms"
      scopeRef={null}
      accountRef={currentUser ? entityRef(currentUser) : null}
      users={[
        ...(currentUser ? [currentUser] : []),
        ...directMessages.flatMap((channel) => channel.recipients ?? [])
      ]}
      onJump={jumpToSearchResult}
    />

    <div class="home-scroll" class:friends-view={friendsView} aria-busy={loading}>
      {#if friendsView}
        <nav class="friends-tabs" aria-label={$t('ui_friends_bd104d1b')}>
          <button
            type="button"
            aria-pressed={friendsSection === 'friends'}
            onclick={() => (selectedSection = 'friends')}
          >
            {$t('ui_all_friends_c0cb9e20')}
          </button>
          {#if pendingCount}
            <button
              type="button"
              aria-pressed={friendsSection === 'pending'}
              onclick={() => (selectedSection = 'pending')}
            >
              {$t('ui_pending_331551b0')}
              <span class="unread-badge">{pendingCount}</span>
            </button>
          {/if}
          <button
            type="button"
            aria-pressed={friendsSection === 'blocked'}
            onclick={() => (selectedSection = 'blocked')}
          >
            <Icon name="shield" size={16} />{$t('profile_blocked')}
          </button>
          <button
            class="primary-button"
            type="button"
            aria-pressed={friendsSection === 'add'}
            onclick={() => (selectedSection = 'add')}
          >
            <Icon name="user-plus" size={17} />{$t('profile_add_friend')}
          </button>
        </nav>
      {:else}
        <section class="home-hero">
          <div>
            <p class="eyebrow">{$t('ui_welcome_back_66212495')}</p>
            <h1>
              {$t('ui_value0_all_in_one_place_db7aee78', {
                value0: String(currentUser?.display_name ?? currentUser?.username ?? 'Your place')
              })}
            </h1>
            <p>{$t('ui_pick_up_a_conversation_return_to_a_guild_or_s_f46b9c51')}</p>
          </div>
          {#if lastVisited}
            <a class="primary-button" href={lastVisited}>
              {$t('ui_continue_where_you_left_off_dfbc51e0')}
              <Icon name="chevron-right" size={17} />
            </a>
          {/if}
        </section>
      {/if}

      {#if error}
        <div class="notice-banner error-banner home-error-banner" role="alert">
          <span>{error}</span>
          <button class="secondary-button small-button" type="button" onclick={retryOverview}>
            {$t('ui_try_again_d8b8392e')}
          </button>
        </div>
      {/if}
      {#if notice}
        <div class="notice-banner success-banner" aria-live="polite">
          <Icon name="check" size={17} />{notice}
        </div>
      {/if}

      {#if !friendsView}
        {#if incomingRequests.length}
          <a class="home-requests-callout" href={resolve('home/friends')}>
            <span class="home-requests-avatars" aria-hidden="true">
              {#each incomingRequests.slice(0, 3) as request (entityKey(request.user))}
                {@const reqAvatar = request.user.avatar_hash
                  ? assetUrl(request.user.avatar_hash, 'thumbnail_128', request.user)
                  : ''}
                <span class="avatar avatar-small">
                  {#if reqAvatar && !failedAvatars[reqAvatar]}
                    <img
                      src={reqAvatar}
                      alt=""
                      referrerpolicy="no-referrer"
                      onerror={() => (failedAvatars = { ...failedAvatars, [reqAvatar]: true })}
                    />
                  {:else}
                    {request.user.profile_resolved === false
                      ? '•'
                      : request.user.username.slice(0, 1).toUpperCase()}
                  {/if}
                </span>
              {/each}
            </span>
            <span class="home-requests-copy">
              <strong>{$t('ui_incoming_requests_b9bbd089')}</strong>
              <small>
                {incomingRequests
                  .slice(0, 2)
                  .map((item) => userDisplayName(item.user))
                  .join(', ')}{incomingRequests.length > 2
                  ? ` +${incomingRequests.length - 2}`
                  : ''}
              </small>
            </span>
            <span class="unread-badge"
              >{incomingRequests.length > 99 ? '99+' : incomingRequests.length}</span
            >
            <Icon name="chevron-right" size={18} />
          </a>
        {/if}

        <section class="home-section">
          <div class="home-section-heading">
            <div>
              <p>{$t('ui_guilds_25df5134')}</p>
              <h2>{$t('ui_your_communities_605352da')}</h2>
            </div>
            {#if canCreateGroup && guildNavigation.loaded}
              <button
                class="secondary-button"
                disabled={guildNavigation.saving}
                onclick={() => rail.openGroupEditor()}
              >
                <Icon name="plus" size={16} />{$t('group_create')}
              </button>
            {:else}
              <span>{guilds.length}</span>
            {/if}
          </div>
          {#if loading}
            <div class="guild-grid skeleton-grid" aria-hidden="true">
              <span></span><span></span><span></span>
            </div>
          {:else if guilds.length}
            {#snippet guildCard(ref: string)}
              {@const guild = guildsByKey.get(ref)}
              {#if guild}
                <a
                  class="guild-card"
                  href={guildLandingPath(guild, currentUser ? entityRef(currentUser) : null)}
                >
                  <span class="guild-card-icon">
                    {#if guild.icon_hash}
                      <img src={assetUrl(guild.icon_hash, 'thumbnail_128', guild)} alt="" />
                    {:else}
                      {guild.name.slice(0, 2).toUpperCase()}
                    {/if}
                  </span>
                  <span class="guild-card-copy">
                    <strong>{guild.name}</strong>
                    <small>{guild.origin_domain}</small>
                    {#if guild.description}<p>{guild.description}</p>{/if}
                  </span>
                  {#if guild.unavailable}
                    <small class="status-chip">{$t('ui_unavailable_ca184496')}</small>
                  {:else if guildUnread(guild)}
                    <small class="unread-badge">{guildUnread(guild)}</small>
                  {:else}
                    <Icon name="chevron-right" size={18} />
                  {/if}
                </a>
              {/if}
            {/snippet}
            <div class="guild-grid">
              {#each guildLayout.items as item (item.kind === 'group' ? item.id : item.guild)}
                {#if item.kind === 'guild'}
                  {@render guildCard(item.guild)}
                {:else}
                  <section
                    class="guild-grid community-group"
                    style:--group-color={item.color ?? 'var(--accent)'}
                  >
                    <header>
                      <h3>{item.name}</h3>
                      <button
                        class="secondary-button"
                        disabled={guildNavigation.saving}
                        aria-label={$t('group_edit', { name: item.name })}
                        onclick={() => rail.openGroupEditor(item)}
                      >
                        <Icon name="edit" size={16} />{$t('ui_edit_guild_group_8b3fd6c5')}
                      </button>
                    </header>
                    {#each item.guilds as ref (ref)}
                      {@render guildCard(ref)}
                    {/each}
                  </section>
                {/if}
              {/each}
            </div>
          {:else}
            <div class="empty-state">
              <span><Icon name="server" size={26} /></span>
              <h3>{$t('ui_no_guilds_yet_3fb1f0e5')}</h3>
              <p>{$t('ui_create_a_home_for_your_community_or_join_one__22148a75')}</p>
            </div>
          {/if}
        </section>

        <section class="home-section">
          <div class="home-section-heading">
            <div>
              <p>{$t('ui_quick_actions_1810407f')}</p>
              <h2>{$t('ui_start_something_0c4b50ca')}</h2>
            </div>
          </div>
          <div class="quick-action-grid">
            <details id="new-message" class="quick-action-card">
              <summary>
                <span class="quick-action-icon green"><Icon name="message" /></span>
                <span
                  ><strong>{$t('ui_new_message_78f5975a')}</strong><small
                    >{$t('ui_reach_someone_by_federated_handle_9a68d35b')}</small
                  ></span
                >
                <Icon name="chevron-down" size={17} />
              </summary>
              <form
                onsubmit={(event) => {
                  event.preventDefault();
                  void openDirectMessage();
                }}
              >
                <label class="form-field compact-field">
                  <span>{$t('ui_user_handle_bbedfb48')}</span>
                  <input bind:value={handle} placeholder="friend@example.net" required />
                </label>
                <button class="primary-button" disabled={busy}
                  >{$t('ui_start_conversation_b61625d0')}</button
                >
              </form>
            </details>

            <details class="quick-action-card">
              <summary>
                <span class="quick-action-icon orange"><Icon name="globe" /></span>
                <span
                  ><strong>{$t('ui_join_a_guild_5c9f5333')}</strong><small
                    >{$t('ui_use_a_local_or_federated_invite_b41d08b4')}</small
                  ></span
                >
                <Icon name="chevron-down" size={17} />
              </summary>
              <form
                onsubmit={(event) => {
                  event.preventDefault();
                  void joinGuild();
                }}
              >
                <label class="form-field compact-field">
                  <span>{$t('ui_invite_code_c6a8991e')}</span>
                  <input
                    bind:value={invite}
                    placeholder={$t('ui_ab12cd34_example_net_9982aaa1')}
                    required
                  />
                </label>
                <button class="primary-button" disabled={busy}
                  >{$t('ui_join_guild_6562aa44')}</button
                >
              </form>
            </details>

            <details class="quick-action-card">
              <summary>
                <span class="quick-action-icon purple"><Icon name="plus" /></span>
                <span
                  ><strong>{$t('ui_create_a_guild_be194799')}</strong><small
                    >{$t('ui_make_a_new_community_on_this_instance_597db0de')}</small
                  ></span
                >
                <Icon name="chevron-down" size={17} />
              </summary>
              <form
                onsubmit={(event) => {
                  event.preventDefault();
                  void createGuild();
                }}
              >
                <label class="form-field compact-field">
                  <span>{$t('ui_guild_name_4bffa81b')}</span>
                  <input bind:value={name} minlength="2" maxlength="100" required />
                </label>
                <button class="primary-button" disabled={busy}>
                  {busy ? $t('ui_creating_c79ed949') : $t('ui_create_guild_7e664b35')}
                </button>
              </form>
            </details>
          </div>
        </section>
      {/if}

      {#if friendsView}
        {#if friendsSection === 'pending' && incomingRequests.length}
          <section class="home-section relationship-section">
            <div class="home-section-heading">
              <div>
                <h2>{$t('ui_incoming_requests_b9bbd089')}</h2>
              </div>
              <span>{incomingRequests.length}</span>
            </div>
            <div class="relationship-list incoming-request-list">
              {#each incomingRequests as relationship (entityKey(relationship.user))}
                {@render relationshipRow(relationship)}
              {/each}
            </div>
          </section>
        {/if}

        {#if friendsSection === 'add'}
          <section class="friend-add-panel">
            <span class="friend-add-icon"><Icon name="users" size={22} /></span>
            <div>
              <p class="eyebrow">{$t('ui_add_a_friend_33275c37')}</p>
              <h2>{$t('friend_connect_by_username')}</h2>
              <p>{$t('friend_username_help')}</p>
            </div>
            <form
              class="friend-add-form"
              onsubmit={(event) => {
                event.preventDefault();
                void requestFriendship();
              }}
            >
              <label class="form-field compact-field">
                <span>{$t('friend_username_label')}</span>
                <input
                  bind:value={friendHandle}
                  placeholder={`friend@${currentUser?.origin_domain ?? 'example.net'}`}
                  autocomplete="off"
                  required
                />
              </label>
              <button class="primary-button" disabled={busy || !friendHandle.trim()}>
                {busy ? $t('ui_sending_b8ed5279') : $t('ui_send_request_3a69f897')}
              </button>
            </form>
          </section>
        {/if}
        {#if friendsSection === 'pending' && outgoingRequests.length}
          <section class="home-section relationship-section">
            <div class="home-section-heading">
              <div>
                <h2>{$t('ui_sent_requests_874d69d6')}</h2>
              </div>
              <span>{outgoingRequests.length}</span>
            </div>
            <div class="relationship-list">
              {#each outgoingRequests as relationship (entityKey(relationship.user))}
                {@render relationshipRow(relationship)}
              {/each}
            </div>
          </section>
        {/if}

        {#if friendsSection === 'friends' && !loading}
          <section class="home-section relationship-section">
            <div class="home-section-heading">
              <div>
                <h2>{$t('ui_all_friends_c0cb9e20')}</h2>
              </div>
              <span>{friends.length}</span>
            </div>
            <div class="relationship-list">
              {#each friends as relationship (entityKey(relationship.user))}
                {@render relationshipRow(relationship)}
              {:else}
                <div class="empty-state compact-empty">
                  <span><Icon name="users" /></span>
                  <h3>{$t('ui_no_friends_yet_ebf0ef17')}</h3>
                  <p>{$t('ui_send_a_request_using_someone_s_full_federated_1b7089ee')}</p>
                </div>
              {/each}
            </div>
          </section>
        {:else if friendsSection === 'blocked' && !loading && (!error || blockedUsers.length)}
          <section class="home-section relationship-section">
            <div class="home-section-heading">
              <h2>{$t('ui_blocked_users_f8173cd6')}</h2>
              <span>{blockedUsers.length}</span>
            </div>
            {#if blockedUsers.length}
              <div class="relationship-list">
                {#each blockedUsers as relationship (entityKey(relationship.user))}
                  {@render relationshipRow(relationship)}
                {/each}
              </div>
            {:else}
              <div class="empty-state compact-empty">
                <span><Icon name="shield" /></span>
                <h3>{$t('friends_no_blocked')}</h3>
                <p>{$t('friends_blocked_hint')}</p>
              </div>
            {/if}
          </section>
        {/if}
      {/if}
    </div>
  </section>
</main>

{#if dmContextMenu}
  <DirectMessageContextMenu
    channel={dmContextMenu.channel}
    x={dmContextMenu.x}
    y={dmContextMenu.y}
    {currentUser}
    {relationships}
    isUnread={Boolean(unreadFor(dmContextMenu.channel)?.unread)}
    markingRead={Boolean(markingDmReadKey)}
    {groupBusy}
    onLeaveGroup={leaveGroup}
    onClose={closeDmContextMenu}
    onOpenConversation={(target) => {
      closeNavigation(false);
      void goto(directMessagePath(target));
    }}
    onViewProfile={(user, position) => {
      openUserProfile(user, position);
    }}
    onMarkRead={(target) => setDmUnread(target, false)}
    onMarkUnread={canMarkUnread(unreadFor(dmContextMenu.channel))
      ? (target) => setDmUnread(target, true)
      : undefined}
    onRelationshipsChanged={(updated) => {
      relationships = updated;
      relationshipRevision += 1;
    }}
    onNotice={(message) => {
      error = '';
      notice = message;
    }}
    onError={(message) => {
      notice = '';
      error = message;
    }}
  />
{/if}

{#if relationshipContextMenu}
  <ContextMenu
    x={relationshipContextMenu.x}
    y={relationshipContextMenu.y}
    label={$t('friend_context_menu_label', { name: userDisplayName(relationshipContextMenu.user) })}
    items={relationshipContextMenuItems}
    onClose={closeRelationshipContextMenu}
  />
{/if}

<NewMessageDialog bind:open={newMessageOpen} />

<dialog
  {@attach dismissOnBackdrop}
  bind:this={messageDialog}
  class="action-dialog dm-picker-dialog"
  onclose={() => {
    handle = '';
    groupName = '';
    groupMemberKeys = [];
    messageMode = 'direct';
    messageDialogError = '';
  }}
>
  <form
    method="dialog"
    onsubmit={(event) => {
      event.preventDefault();
      if (messageMode === 'group') void createGroupMessage();
      else void openDirectMessage();
    }}
  >
    <header>
      <div>
        <p class="eyebrow">{$t('ui_new_conversation_396c946f')}</p>
        <h2>
          {messageMode === 'group'
            ? $t('ui_create_a_group_dm_acda28ac')
            : $t('ui_start_a_conversation_258150cb')}
        </h2>
      </div>
      <button
        class="icon-button"
        type="button"
        aria-label={$t('ui_close_7d9eb7ac')}
        onclick={() => messageDialog?.close()}>×</button
      >
    </header>
    <div class="dm-mode-tabs" role="tablist" aria-label={$t('ui_conversation_type_9ca49801')}>
      <button
        type="button"
        role="tab"
        aria-selected={messageMode === 'direct'}
        class:active={messageMode === 'direct'}
        onclick={() => {
          messageMode = 'direct';
          groupMemberKeys = [];
          messageDialogError = '';
        }}>{$t('ui_direct_message_cd3e1605')}</button
      >
      <button
        type="button"
        role="tab"
        aria-selected={messageMode === 'group'}
        class:active={messageMode === 'group'}
        onclick={() => {
          messageMode = 'group';
          handle = '';
          messageDialogError = '';
        }}>{$t('ui_group_dm_cbe7c5d4')}</button
      >
    </div>
    {#if messageMode === 'group'}
      <label class="form-field">
        <span>{$t('ui_group_name_762ebb70')} <small>{$t('ui_optional_59be7133')}</small></span>
        <input
          bind:value={groupName}
          maxlength="100"
          placeholder={$t('ui_weekend_plans_7285cd64')}
        />
      </label>
    {/if}
    <label class="form-field">
      <span
        >{messageMode === 'group'
          ? $t('ui_find_friends_feb7bfd1')
          : $t('ui_username_or_friend_fa66c0a7')}</span
      >
      <input
        bind:value={handle}
        placeholder="@friend@example.net"
        autocomplete="off"
        aria-controls="new-dm-friends"
        oninput={() => (messageDialogError = '')}
        required={messageMode === 'direct'}
      />
      <small>
        {messageMode === 'group'
          ? `Select 2–9 friends. ${groupMemberKeys.length} selected.`
          : $t('ui_enter_a_complete_federated_username_or_select_c604fb23')}
      </small>
    </label>
    <section class="dm-friend-picker" aria-labelledby="dm-friend-picker-heading">
      <div class="dm-friend-picker-heading">
        <strong id="dm-friend-picker-heading">
          {messageMode === 'group'
            ? $t('ui_friends_bd104d1b')
            : $t('ui_friends_without_a_visible_conversation_701b04f1')}
        </strong>
        <small
          >{messageMode === 'group'
            ? filteredGroupFriends.length
            : filteredNewDmFriends.length}</small
        >
      </div>
      <div id="new-dm-friends" class="dm-friend-results">
        {#each messageMode === 'group' ? filteredGroupFriends : filteredNewDmFriends as friend (entityKey(friend))}
          <button
            type="button"
            class:selected={messageMode === 'group'
              ? groupMemberKeys.includes(entityKey(friend))
              : handle.trim().replace(/^@/, '').toLocaleLowerCase() ===
                userPublicHandle(friend)?.replace(/^@/, '').toLocaleLowerCase()}
            aria-pressed={messageMode === 'group'
              ? groupMemberKeys.includes(entityKey(friend))
              : handle.trim().replace(/^@/, '').toLocaleLowerCase() ===
                userPublicHandle(friend)?.replace(/^@/, '').toLocaleLowerCase()}
            disabled={!userPublicHandle(friend) ||
              (messageMode === 'group' &&
                groupMemberKeys.length >= 9 &&
                !groupMemberKeys.includes(entityKey(friend)))}
            onclick={() =>
              messageMode === 'group' ? toggleGroupFriend(friend) : selectMessageFriend(friend)}
          >
            <span class="avatar avatar-small">
              {#if friend.avatar_hash}
                <img
                  src={assetUrl(friend.avatar_hash, 'thumbnail_128', friend)}
                  alt=""
                  referrerpolicy="no-referrer"
                />
              {:else}
                {friend.profile_resolved === false
                  ? '•'
                  : friend.username.slice(0, 1).toUpperCase()}
              {/if}
            </span>
            <span>
              <strong>{userDisplayName(friend)}</strong>
              <small
                >{userPublicHandle(friend)
                  ? `@${userPublicHandle(friend)?.replace(/^@/, '')}`
                  : $t('ui_profile_unavailable_158e5a22')}</small
              >
            </span>
            <Icon
              name={messageMode === 'group' && groupMemberKeys.includes(entityKey(friend))
                ? 'check'
                : 'message'}
              size={17}
            />
          </button>
        {:else}
          <div class="dm-friend-empty">
            {#if messageMode === 'group'}
              <strong>{$t('ui_no_friends_match_that_search_c359d5b1')}</strong>
              <small>{$t('ui_only_existing_friends_can_be_added_automatica_86c917ba')}</small>
            {:else if handle.trim()}
              <strong>{$t('ui_no_friends_match_that_search_c359d5b1')}</strong>
              <small>{$t('ui_you_can_still_message_the_complete_federated__9bfcac7d')}</small>
            {:else if newDmFriends.length === 0}
              <strong>{$t('ui_every_friend_already_has_a_visible_conversati_f23a59c9')}</strong>
              <small>{$t('ui_you_can_still_enter_any_federated_username_ab_32086c17')}</small>
            {:else}
              <strong>{$t('ui_no_friends_available_7af4e539')}</strong>
            {/if}
          </div>
        {/each}
      </div>
    </section>
    {#if messageDialogError}<p class="form-error" role="alert">{messageDialogError}</p>{/if}
    <footer>
      <button class="secondary-button" type="button" onclick={() => messageDialog?.close()}
        >{$t('ui_cancel_19766ed6')}</button
      >
      <button
        class="primary-button"
        disabled={busy || (messageMode === 'group' && groupMemberKeys.length < 2)}
      >
        {busy
          ? $t('ui_opening_c926c2c5')
          : messageMode === 'group'
            ? $t('ui_create_group_35be9c54')
            : $t('ui_message_2f77668a')}
      </button>
    </footer>
  </form>
</dialog>

{#if profilePopover}
  <UserProfileCard
    user={profilePopover.user}
    presence={chatEntities.presenceFor(profilePopover.user)}
    x={profilePopover.x}
    y={profilePopover.y}
    isSelf={Boolean(currentUser && entityKey(currentUser) === entityKey(profilePopover.user))}
    onClose={() => (profilePopover = null)}
    onRelationshipChange={(updated) => {
      relationships = updated;
      relationshipRevision += 1;
    }}
    onMessage={(user) => {
      profilePopover = null;
      const existing = directMessages.find(
        (item) => !isGroupDm(item) && item.recipients?.[0] && sameEntity(item.recipients[0], user)
      );
      if (existing) {
        closeNavigation(false);
        void goto(directMessagePath(existing));
        return;
      }
      const publicHandle = userPublicHandle(user);
      if (publicHandle) void openDirectMessage(publicHandle);
    }}
  />
{/if}

<style>
  .community-group {
    grid-column: 1 / -1;
    border-inline-start: 4px solid var(--group-color);
    background: color-mix(in srgb, var(--group-color) 9%, transparent);
    border-radius: 14px;
    padding: 0.75rem;
  }
  .community-group header {
    grid-column: 1 / -1;
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 0.5rem;
  }
  .community-group h3 {
    overflow-wrap: anywhere;
  }
  .home-section-heading {
    flex-wrap: wrap;
  }
</style>
