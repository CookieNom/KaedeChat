<script lang="ts">
  import AnimatedAssetImage from '$lib/components/AnimatedAssetImage.svelte';
  let hoveredVoiceMember = $state<string | null>(null);
  import ContentReportDialog from '$lib/components/ContentReportDialog.svelte';
  let reportTarget = $state<{ ref: string; name: string } | null>(null);
  let reportedRef = $state('');
  let postMenu = $state<ReportMenu>();
  import ReportMenu from '$lib/components/ReportMenu.svelte';
  let saveNotice = $state('');
  import { guildLandingPath, rememberGuildChannel } from '$lib/navigation/guild-landing';
  import { alertDialog, confirmDialog } from '$lib/ui/dialogs';
  import { presenceControl } from '$lib/stores/presence.svelte';
  import Toast from '$lib/components/Toast.svelte';
  import GuildOnboarding from '$lib/components/GuildOnboarding.svelte';
  import { draftKey, readDraft, writeDraft } from '$lib/chat/local-drafts';
  import { preparePrivateLinks } from '$lib/chat/link-privacy';
  import AccountPanel from '$lib/components/AccountPanel.svelte';
  import { t } from '$lib/ui/locale';

  import { createUploadQueue } from '$lib/media/upload-queue';
  import { trapDialogFocus } from '$lib/ui/focus';
  import { page } from '$app/state';
  import { goto } from '$app/navigation';
  import { resolve } from '$app/paths';
  import { api, ApiError, userErrorMessage } from '$lib/api/client';
  import { apiErrorMessage } from '$lib/api/errors';
  import EphemeralInteractionTray from '$lib/components/EphemeralInteractionTray.svelte';
  import GuildScheduledEvents from '$lib/components/GuildScheduledEvents.svelte';
  import AnnouncementFollowers from '$lib/components/AnnouncementFollowers.svelte';
  import { loadAuthConfiguration } from '$lib/auth/config';
  import { canViewGuildAuditLog } from '$lib/chat/audit';
  import { isQualifiedGuildOwner } from '$lib/chat/guild-admin';
  import { uploadedGifs } from '$lib/chat/uploaded-gifs.svelte';
  import type { GifResult } from '$lib/chat/gifs';
  import {
    customEmojiToken,
    loadUnicodeEmojis,
    unicodeEmojiCompletions,
    type CustomEmojiOption,
    type EmojiOption
  } from '$lib/chat/emojis';
  import { stickerItem, stickerOptions, type StickerOption } from '$lib/chat/stickers';
  import { messageActions, type MessageActions } from '$lib/chat/messageActions';
  import { expandSpoilerCommand } from '$lib/chat/chatSyntax';
  import { draftFormatting } from '$lib/chat/draft';
  import FormattingMenu from '$lib/components/FormattingMenu.svelte';
  import { autosizeTextarea } from '$lib/ui/autosize';
  import {
    channelCompletions,
    completionAt,
    memberCompletions,
    roleCompletions,
    replaceCompletion
  } from '$lib/chat/completion';
  import { expandedEncryptedGuildMentionRecipients, mentionsUser } from '$lib/chat/mentions';
  import {
    commandAttachmentOptionIds,
    applicationCommandAllowedByChannelPermissions,
    applicationCommandAllowedByUsePermission,
    applicationIntegrationAllowedByUsePermission,
    applicationCommandRequestIdentity,
    applicationCommandByIdentity,
    commandCompletions,
    resolveCommandInvocation,
    localizedCommandName,
    commandOptionPayload,
    commandOptionsComplete,
    parseApplicationCommands,
    type ApplicationCommand,
    type ApplicationCommandOption,
    type CommandComposerValues
  } from '$lib/chat/application-commands';
  import { directoryEntryPath } from '$lib/chat/application-directory';
  import { rememberAppContextCommand } from '$lib/chat/context-commands';
  import {
    commandInteractionRequestContext,
    createInteraction,
    interactionFileEncryptionIntent,
    requestCommandAutocomplete
  } from '$lib/chat/interactions';
  import { forwardingDestinations, forwardUnavailableReason } from '$lib/chat/forwarding';
  import { executePreparedForward } from '$lib/chat/prepared-forwarding';
  import {
    channelSupportsMessagePins,
    loadPinnedMessages,
    messagePinPath,
    reconcileChannelPinsUpdate,
    type ChannelPinsUpdate
  } from '$lib/chat/pins';
  import {
    applyBulkMessageDelete,
    bulkDeletedMessageKeys,
    tombstoneMessage,
    type MessageBulkDeleteUpdate
  } from '$lib/chat/message-deletions';
  import {
    applyPollVoteDispatch,
    pollVoteUpdateFromDispatch,
    type PollVoteDispatchName
  } from '$lib/chat/poll-state';
  import { listScheduledEvents, type ScheduledEvent } from '$lib/chat/scheduled-events';
  import {
    canReadAnnouncementChannel,
    canPublishAnnouncementMessage,
    publishAnnouncementMessage
  } from '$lib/chat/announcements';
  import { fileUploadMatches, type PollCreatePayload } from '$lib/chat/rich-content';
  import { messageSearchUserCandidates } from '$lib/chat/message-search';
  import { canonicalReactionEmoji, messageReactionCount } from '$lib/chat/reactions';
  import {
    applyReactionClear,
    applyReactionDispatch,
    messageReactionsPath,
    ownReactionPath,
    reactionClearEmoji,
    reactionClearPath,
    reactionUpdateFromDispatch,
    type ReactionClearUpdate,
    type ReactionDispatchName
  } from '$lib/chat/reaction-state';
  import { guildMemberOutranks, guildModerationActions } from '$lib/chat/moderation';
  import {
    canReadChannelHistory,
    hasAllPermissions,
    reconcileChannelPermissionProjection
  } from '$lib/chat/permissions';
  import { contentSafety } from '$lib/chat/content-safety.svelte';
  import { currentTtsPreferences, speakTtsMessage, ttsCommand } from '$lib/chat/tts';
  import { canCreateScheduledEventInChannel } from '$lib/voice/stage-permissions';
  import { voiceStartTimeFromDispatch } from '$lib/voice/elapsed';
  import { guildHistorySyncGuidance, guildReplicaSyncGuidance } from '$lib/chat/guild-sync';
  import {
    selfModerationExpiryDelay,
    selfModerationGuidance,
    selfModerationRetryDelay,
    selfModerationTimerDelay,
    type SelfModerationStatus
  } from '$lib/chat/self-moderation';
  import {
    discardAttachments,
    messageCount,
    pendingMessageSend,
    type PendingMessageSend,
    withoutSubmittedUploads
  } from '$lib/chat/outbox';
  import {
    channelOrderPermissionTargets,
    channelPositionRequest,
    firstNavigableChannel,
    groupChannels,
    moveChannel,
    type ChannelDropPlacement
  } from '$lib/chat/channels';
  import {
    activeThreadsForParent,
    createThread,
    createThreadFromMessage,
    deferThreadStarterUntilE2EEActive,
    fetchActiveGuildThreads,
    fetchChannel,
    fetchThreadMembers,
    fetchThreads,
    FORUM_POST_CONTENT_MAX_LENGTH,
    forumDefaultSort,
    isForumChannel,
    isThreadChannel,
    isThreadParentChannel,
    mergeThreadsIntoChannels,
    ordinaryGuildChannels,
    parseNativeThreadCommand,
    parseCreatedThread,
    setThreadMember,
    setThreadMembership,
    threadParentAllowsChildCreation,
    threadMembersUpdateRemovesUser,
    threadRequiresE2EEActivation,
    updateThread
  } from '$lib/chat/threads';
  import {
    compareMessages,
    failPendingMessage,
    mergeMessageSnapshot,
    messageDeliveryFailure,
    messageSendFailure,
    messageReferenceTarget,
    reconcileMessage,
    mergeMessageUpdate,
    mergeThreadSummary,
    resolvedReferencedMessage
  } from '$lib/chat/reconcile';
  import { compareEntityRefs, entityKey, entityRef, matchesEntityRef } from '$lib/chat/refs';
  import { interactionResponses } from '$lib/chat/interaction-responses.svelte';
  import { buildTimeline, hasSentSince, withInteractionResponses } from '$lib/chat/timeline';
  import {
    guildHistoryBoundary,
    initialGuildHistory,
    loadMessageHistory,
    newerMessagePath,
    watchHistoryCounts
  } from '$lib/chat/message-history';
  import { createTypingState } from '$lib/chat/typing';
  import type {
    Attachment,
    Channel,
    CustomEmoji,
    Guild,
    GuildSticker,
    GuildMemberSummary,
    Message,
    ReadStateStatus,
    Role,
    ThreadMember,
    UserSummary
  } from '$lib/chat/types';
  import { userDisplayName } from '$lib/chat/users';
  import GuildRail from '$lib/components/GuildRail.svelte';
  import GuildNotificationModal from '$lib/components/GuildNotificationModal.svelte';
  import GuildPrivacyModal from '$lib/components/GuildPrivacyModal.svelte';
  import {
    GATEWAY_SESSION_RESET_EVENT,
    type Dispatch,
    type GatewayClient
  } from '$lib/gateway/client';
  import {
    authenticatedGateway,
    clearDetachedHistoryChannel,
    evictDeletedMessages,
    setDetachedHistoryChannel
  } from '$lib/gateway/runtime.svelte';
  import { Permission } from '$lib/generated/permissions';
  import ComposerAutocomplete, {
    type Completion
  } from '$lib/components/ComposerAutocomplete.svelte';
  import CommandOptionComposer from '$lib/components/CommandOptionComposer.svelte';
  import ComposerActionMenu from '$lib/components/ComposerActionMenu.svelte';
  import CreatePollDialog from '$lib/components/CreatePollDialog.svelte';
  import CreateThreadDialog from '$lib/components/CreateThreadDialog.svelte';
  import GuildInviteDialog from '$lib/components/GuildInviteDialog.svelte';
  import ForwardMessageDialog from '$lib/components/ForwardMessageDialog.svelte';
  import ForumTagEmoji from '$lib/components/ForumTagEmoji.svelte';
  import ForumView from '$lib/components/ForumView.svelte';
  import PublicForumConfirmation from '$lib/components/PublicForumConfirmation.svelte';
  import PublicForumNotice from '$lib/components/PublicForumNotice.svelte';
  import { PublicPostCancelled, PublicPosting } from '$lib/chat/public-forums.svelte';
  import { createMemberMenu } from '$lib/chat/member-menu.svelte';
  import DirectMessageContextMenu from '$lib/components/DirectMessageContextMenu.svelte';
  import GuildMemberRoster from '$lib/components/GuildMemberRoster.svelte';
  import { highestIconRole, memberRoleColor } from '$lib/chat/members';
  import EmojiPicker from '$lib/components/EmojiPicker.svelte';
  import GifPicker from '$lib/components/GifPicker.svelte';
  import Icon from '$lib/components/Icon.svelte';
  import {
    canMarkUnread,
    markConversationUnread,
    markConversationsRead
  } from '$lib/notifications/read-actions';
  import MessageRow from '$lib/components/MessageRow.svelte';
  import MessageSearch from '$lib/components/MessageSearch.svelte';
  import PinnedMessagesPanel from '$lib/components/PinnedMessagesPanel.svelte';
  import UploadPreviewTray from '$lib/components/UploadPreviewTray.svelte';
  import ThreadHeader from '$lib/components/ThreadHeader.svelte';
  import ThreadsPanel from '$lib/components/ThreadsPanel.svelte';
  import TaskTrackerView from '$lib/components/TaskTrackerView.svelte';
  import UserProfileCard from '$lib/components/UserProfileCard.svelte';
  import VirtualMessageList from '$lib/components/VirtualMessageList.svelte';
  import {
    bottomReadingPosition,
    readReadingPosition,
    readingPositionKey,
    saveReadingPosition,
    type SavedReadingPosition
  } from '$lib/chat/reading-position';
  import {
    decryptConversationMessages,
    encryptedMessageEditBindings,
    initializeE2EE,
    richMessageMentionIntent,
    type EncryptedAllowedMentions,
    type KaedeE2EEClient
  } from '$lib/e2ee/client';
  import { acknowledgeEncryptedRoom, confirmEncryptedRoomJoin } from '$lib/e2ee/disclosures';
  import { uploadEncryptedChannelFile } from '$lib/e2ee/media';
  import { uploadChannelFile, type PendingUpload } from '$lib/media/uploads';
  import { assetUrl } from '$lib/media/assets';
  import {
    channelUnreadPresentation,
    compactBadgeCount,
    directMessageUnreadCount,
    guildHasAnyUnreadOrMention,
    guildHasUnread,
    guildMentionCount
  } from '$lib/notifications/counts';
  import {
    browserNotifications,
    guildMentionOptionsForChannel
  } from '$lib/notifications/browser.svelte';
  import {
    applyIncomingMessage,
    applyReadStateDispatch,
    type ReadStateDispatch
  } from '$lib/notifications/read-state';
  import { ReadAcknowledgementQueue } from '$lib/notifications/read-ack';
  import {
    channelSettingsPath,
    directMessagePath,
    guildChannelPath,
    guildAuditLogPath,
    guildSettingsPath,
    resolveApplicationDirectoryPath
  } from '$lib/navigation/routes';
  import { chatEntities as entities } from '$lib/stores/entities.svelte';
  import { placeContextMenu } from '$lib/ui/context-menu';
  import { DISMISS_FLOATING_LAYERS_EVENT, dismissFloatingLayers } from '$lib/ui/floating-layers';
  import { portal } from '$lib/ui/portal';
  import { developerMode } from '$lib/ui/developer-mode.svelte';
  import VoiceDock from '$lib/voice/VoiceDock.svelte';
  import InCallSettings from '../../../settings/InCallSettings.svelte';
  import { TRACKER_CHANNEL_TYPE } from '$lib/task-tracker/types';
  import {
    applyVoiceStateUpdate,
    type VoiceOccupant,
    type VoiceStateUpdate
  } from '$lib/voice/occupancy';
  import { getAbortSignal, onMount, setContext, tick, untrack } from 'svelte';
  import { SvelteMap, SvelteSet } from 'svelte/reactivity';

  let nativeThreadOptions = $derived([
    {
      type: 'string' as const,
      name: 'name',
      description: $t('ui_the_thread_name_a80bd5e6'),
      required: true,
      max_length: 100
    },
    {
      type: 'string' as const,
      name: 'message',
      description: $t('ui_type_the_first_message_in_your_thread_dc3d4661'),
      required: true,
      max_length: 3000
    }
  ]);

  const guildId = $derived(page.params.guildId ?? '');
  const channelId = $derived(page.params.channelId ?? '');
  const localDomain = typeof window === 'undefined' ? '' : window.location.hostname;
  let guild = $state<Guild | null>(null);
  const guildBannerUrl = $derived(
    guild?.banner_hash ? assetUrl(guild.banner_hash, 'thumbnail_512', guild) : ''
  );
  let observedGuildProjectionRef = '';
  let revokedGuildAccessRef = '';
  let selfModeration = $state<SelfModerationStatus | null>(null);
  let selfModerationWarning = $state('');
  let selfModerationRequest = 0;
  let selfModerationExpiryTimer: number | null = null;
  let selfModerationRetryTimer: number | null = null;
  const guilds = $derived(entities.guilds.values);
  let loadedRouteChannel = $state<Channel | null>(null);
  const messages = $derived(
    entities.messages.values.filter((message) =>
      matchesEntityRef(
        channelId,
        { id: message.channel_id, origin_domain: message.channel_domain },
        localDomain
      )
    )
  );
  const readStates = $derived(entities.readStates.values);
  const members = $derived(
    entities.members.values.filter((member) =>
      matchesEntityRef(
        guildId,
        { id: member.guild_id, origin_domain: member.guild_domain },
        localDomain
      )
    )
  );
  const currentUser = $derived(entities.currentUser);
  const draftAccount = $derived(currentUser ? entityRef(currentUser) : null);
  const messageSearchUsers = $derived.by(() => {
    const guildChannelKeys = new Set((guild?.channels ?? []).map((item) => entityKey(item)));
    const loadedGuildAuthors = entities.messages.values.flatMap((message) =>
      message.author &&
      guildChannelKeys.has(
        entityKey({ id: message.channel_id, origin_domain: message.channel_domain })
      )
        ? [message.author]
        : []
    );
    return messageSearchUserCandidates([
      currentUser,
      ...members.map((member) => member.user),
      ...loadedGuildAuthors
    ]);
  });
  const homeUnreadCount = $derived(directMessageUnreadCount(readStates));
  let content = $state('');
  let activeDraftKey = $state<string | null>(null);
  $effect(() => {
    if (!proxyOnly && activeDraftKey && !editingMessage) writeDraft(activeDraftKey, content);
  });
  let applicationCommands = $state<ApplicationCommand[]>([]);
  let selectedApplicationCommand = $state<ApplicationCommand | null>(null);
  let nativeThreadComposer = $state(false);
  const count = $derived(messageCount(content));
  let commandOptionValues = $state<CommandComposerValues>({});
  let commandNotice = $state('');
  const seenStageNotifications = new SvelteSet<string>();
  let pollDialogOpen = $state(false);
  let forwardingMessage = $state<Message | null>(null);
  let publishingMessageRef = $state<string | null>(null);
  let gifPickerEnabled = $state(false);
  const gifPickerAvailable = $derived(gifPickerEnabled || uploadedGifs.items.length > 0);
  let gifTrigger = $state<HTMLButtonElement>();
  let gifPickerOpen = $state(false);
  let messageSearchOpen = $state(false);
  let gifConfigurationError = $state('');
  let gifConfigurationLoading = $state(false);
  let e2eeActivationEnabled = $state(false);
  let featureController: AbortController | null = null;
  let emojiTrigger = $state<HTMLButtonElement>();
  let emojiPickerOpen = $state(false);
  let availableEmojis = $state<CustomEmoji[]>([]);
  let availableStickers = $state<GuildSticker[]>([]);
  let unicodeEmojis = $state<EmojiOption[]>([]);
  let emojiCatalogLoading = false;
  let slowmodeRemaining = $state(0);
  let slowmodeTimer: number | null = null;
  let error = $state('');
  let busy = $state(false);
  let channelReady = $state(false);
  let forumPosts = $state<Channel[]>([]);
  let forumLoading = $state(false);
  let forumLoadingMore = $state(false);
  let forumError = $state('');
  let forumHasMore = $state(false);
  let forumCursor = $state('');
  let forumFilterState = $state<{
    query: string;
    selectedTagIds: string[];
    sort: 'recent_activity' | 'creation_date';
  }>({ query: '', selectedTagIds: [], sort: 'recent_activity' });
  let forumRequestSequence = 0;
  let forumAtTop = $state(true);
  let pendingForumRefresh = $state(0);
  let forumPostBusy = $state(false);
  let threadMembers = $state<ThreadMember[]>([]);
  let threadActionBusy = $state(false);
  let threadEncryptionBusy = $state(false);
  let threadEncryptionStatus = $state('');
  let threadCreateSource = $state<Message | null>(null);
  let threadCreateBusy = $state(false);
  let threadCreateError = $state('');
  let threadDirectoryActive = $state<Channel[]>([]);
  let threadDirectoryArchived = $state<Channel[]>([]);
  let threadDirectoryOpen = $state(false);
  let threadDirectoryLoading = $state(false);
  let threadDirectoryLoadingMore = $state(false);
  let threadDirectoryActiveHasMore = $state(false);
  let threadDirectoryArchivedHasMore = $state(false);
  let threadDirectoryActiveCursor = $state('');
  let threadDirectoryArchivedCursor = $state('');
  let threadDirectoryBusy = $state(false);
  let typing = $state('');
  const typingState = createTypingState((label) => {
    typing = label;
  });
  let replyingMessage = $state<Message | null>(null);
  let replyNotify = $state(true);
  let pinnedMessages = $state<Message[]>([]);
  let pinsOpen = $state(false);
  let pinsLoading = $state(false);
  let pinsError = $state('');
  let hasEarlier = $state(true);
  let historyGap = $state(false);
  let laterHistoryGap = $state(false);
  const historyUnavailable = apiErrorMessage('FEDERATED_GUILD_HISTORY_UNAVAILABLE', 503, {});
  let loadingEarlier = $state(false);
  let hasLater = $state(false);
  let loadingLater = $state(false);
  let lastTypingAt = 0;
  let loadGeneration = 0;
  let snapshotGeneration = 0;
  let gateway: GatewayClient | null = null;
  let subscribedGuildRef = '';
  let lastMemberRefreshAt = 0;
  let dispatchBuffer: Dispatch[] | null = null;
  let uploads = $state<PendingUpload[]>([]);
  let forumUploads = $state<PendingUpload[]>([]);
  type PendingEncryptedForumStarter = {
    forumKey: string;
    draftKey: string;
    nonce: string;
    channel: Channel | null;
    claimBody: Record<string, unknown> | null;
  };
  let pendingEncryptedForumStarter = $state<PendingEncryptedForumStarter | null>(null);
  let e2eeClient = $state<KaedeE2EEClient | null>(null);
  let e2eeSafetyNumber = $state('');
  let fileInput = $state<HTMLInputElement | null>(null);
  let composerInput = $state<HTMLTextAreaElement | null>(null);
  let autocomplete = $state<{ handleKeydown(event: KeyboardEvent): boolean } | null>(null);
  let editingMessage = $state<Message | null>(null);
  let composerDraftBeforeEdit = $state<{ content: string; cursor: number } | null>(null);
  let composerCursor = $state(0);
  let completionActive = $state(0);
  let completionOpen = $state(false);
  let timelineAtBottom = $state(false);
  let activeReadingKey = $state<string | null>(null);
  let initialSavedPosition = $state<SavedReadingPosition | null>(null);
  // Keep the visit's starting point even as acknowledgements advance on other devices.
  let visitUnreadCount = $state<number | null>(0);
  let visitUnreadSince = $state<string | null>(null);
  let visitReadVersion = 0;
  let markingRead = $state(false);
  let visitReadInclusive = $state(false);
  let visitReadRef = $state<{ id: string; origin_domain: string } | null>(null);
  let historyTarget = $state<string | null>(null);
  let historyRevision = $state(0);
  let jumpingHistory = $state(false);
  let channelMenu = $state<{ channel: Channel | null; x: number; y: number } | null>(null);
  let channelMenuElement = $state<HTMLElement | null>(null);
  let channelMenuReturnFocus: HTMLElement | null = null;
  let channelDialogOpen = $state(false);
  let eventsOpen = $state(false);
  let createEventOnOpen = $state(false);
  let announcementFollowOpen = $state(false);
  let scheduledEvents = $state<ScheduledEvent[]>([]);
  let scheduledEventsLoading = $state(false);
  let scheduledEventsError = $state('');
  let channelDialogTarget = $state<Channel | null>(null);
  let channelDialogName = $state('');
  let channelDialogType = $state(0);
  let channelDialogTrackerPrefix = $state('');
  let channelDialogParent = $state('');
  let channelDialogBusy = $state(false);
  let channelDialogError = $state('');
  let channelDialogInput = $state<HTMLInputElement | null>(null);
  let channelDialogElement = $state<HTMLElement | null>(null);
  let channelDialogReturnFocus: HTMLElement | null = null;
  let channelDeleteTarget = $state<Channel | null>(null);
  let channelDeleteBusy = $state(false);
  let channelDeleteDialog = $state<HTMLElement | null>(null);
  let channelDeleteCancel = $state<HTMLButtonElement | null>(null);
  let channelDeleteReturnFocus: HTMLElement | null = null;
  let channelDeleteGeneration = 0;
  let inviteDialogOpen = $state(false);
  let inviteDialogReturnFocus: HTMLElement | null = null;
  let draggedChannelKey = $state<string | null>(null);
  let dragOverChannelKey = $state<string | null>(null);
  let dragOverChannelPlacement = $state<ChannelDropPlacement | null>(null);
  let reorderingChannels = $state(false);
  const draggingRegularChannel = $derived(
    Boolean(
      draggedChannelKey &&
      guild?.channels?.some((item) => entityKey(item) === draggedChannelKey && item.type !== 4)
    )
  );
  let channelOrderStatus = $state('');
  let channelReorderGeneration = 0;
  let mobileNavigationOpen = $state(false);
  let mobileNavigationToggle = $state<HTMLButtonElement | null>(null);
  let mobileNavigationDrawer = $state<HTMLElement | null>(null);
  let mobileNavigationClose = $state<HTMLButtonElement | null>(null);
  let leavingGuild = $state(false);
  const canLeaveGuild = $derived(
    guild && currentUser && !isQualifiedGuildOwner(guild, entityRef(currentUser))
  );
  let guildNameMenu = $state<HTMLDetailsElement | null>(null);
  const memberMenu = createMemberMenu();
  let memberRosterOpen = $state(true);
  let profile = $state<{ user: UserSummary; x: number; y: number } | null>(null);
  let moderationDialog = $state<{
    user: UserSummary;
    action: 'kick' | 'timeout' | 'ban';
  } | null>(null);
  let moderationReason = $state('');
  let moderationDuration = $state('86400');
  let moderationBusy = $state(false);
  let moderationError = $state('');
  let moderationController: AbortController | null = null;
  let moderationGeneration = 0;
  let presencePreference = $state<'online' | 'idle' | 'dnd' | 'invisible'>('online');
  let readStateWarning = $state('');
  let voiceOccupancy = $state<Record<string, VoiceOccupant[]>>({});
  let voiceOccupancyErrors = $state<Record<string, string>>({});
  let voiceOccupancyLoading = $state<Record<string, boolean>>({});
  let voiceOccupancyVersion = 0;
  let voiceRefreshSequence = 0;
  let draggedVoiceMember = $state<{
    occupant: VoiceOccupant;
    user: UserSummary;
    source: Channel;
  } | null>(null);
  let voiceDropChannelKey = $state<string | null>(null);
  let voiceMemberMenu = $state<{
    occupant: VoiceOccupant;
    user: UserSummary;
    source: Channel;
    x: number;
    y: number;
  } | null>(null);
  let voiceMemberMenuElement = $state<HTMLElement | null>(null);
  let voiceModerationBusy = $state(false);
  let voiceChannelKey = '';
  let voiceStartedAt = $state<number | null>(null);
  const uploadQueue = createUploadQueue(
    () => uploads,
    (next) => {
      uploads = next;
    }
  );
  const forumUploadQueue = createUploadQueue(
    () => forumUploads,
    (next) => {
      forumUploads = next;
    }
  );
  const pendingSends = new SvelteMap<string, PendingMessageSend>();
  const publicPosting = new PublicPosting();
  const collapsedCategories = new SvelteSet<string>();
  let manualUnreadPaused = $state(false);
  const readAcknowledgements = new ReadAcknowledgementQueue<Message & { read_version?: number }>({
    send: async (message) => {
      try {
        await api(
          `/channels/${encodeURIComponent(`${message.channel_id}@${message.channel_domain}`)}/ack`,
          {
            method: 'POST',
            body: JSON.stringify({
              message_id: entityRef(message),
              read_version: message.read_version ?? 0
            })
          }
        );
      } catch (caught) {
        if (caught instanceof ApiError && caught.status === 409) {
          readAcknowledgements.reset();
          manualUnreadPaused = true;
          visitUnreadCount = null;
          visitUnreadSince = null;
          setReadStates(await api<ReadStateStatus[]>('/users/@me/read-states'));
          return;
        }
        throw caught;
      }
    },
    acknowledged: markMessageAcknowledged,
    warningChanged: (message) => (readStateWarning = message)
  });

  const channel = $derived(
    guild?.channels?.find((item) => matchesEntityRef(channelId, item, localDomain)) ??
      loadedRouteChannel
  );
  const normalizedGuildPermissionProjection = $derived(
    guild ? (entities.guilds.get(entityKey(guild)) ?? null) : null
  );

  $effect(() => {
    const current = guild;
    const projection = normalizedGuildPermissionProjection;
    if (!current) return;
    const currentRef = entityKey(current);
    if (!projection) {
      if (observedGuildProjectionRef === currentRef) {
        untrack(() => revokeActiveGuildAccess(current));
      }
      return;
    }
    observedGuildProjectionRef = currentRef;
    if (revokedGuildAccessRef === currentRef) revokedGuildAccessRef = '';
    const projectionChannels = projection.channels;
    const channels = projectionChannels
      ? reconcileChannelPermissionProjection(current.channels, projectionChannels, isThreadChannel)
      : (current.channels ?? []);
    const changed =
      current.permissions !== projection.permissions ||
      current.actor_highest_role_id !== projection.actor_highest_role_id ||
      current.permission_generation !== projection.permission_generation ||
      channels.length !== (current.channels?.length ?? 0) ||
      channels.some((item, index) => item !== current.channels?.[index]);
    if (!changed) return;
    untrack(() => {
      guild = {
        ...current,
        permissions: projection.permissions,
        actor_highest_role_id: projection.actor_highest_role_id,
        permission_generation: projection.permission_generation,
        channels
      };
    });
  });
  const parentChannel = $derived(
    channel?.parent_id && guild
      ? (guild.channels?.find(
          (item) => item.id === channel.parent_id && item.origin_domain === channel.parent_domain
        ) ?? null)
      : null
  );
  $effect(() => {
    if (!draftAccount || !guild || !channel) return;
    if (
      !matchesEntityRef(guildId, guild, localDomain) ||
      !matchesEntityRef(channelId, channel, localDomain)
    )
      return;
    const target = isThreadChannel(channel) ? parentChannel : channel;
    if (target) rememberGuildChannel(draftAccount, guild, target);
  });

  const forumParent = $derived(isForumChannel(parentChannel) ? parentChannel : null);
  // Only unencrypted forums on this instance can be public.
  const publicForumRef = $derived.by(() => {
    const forum = isForumChannel(channel) ? channel : forumParent;
    return forum &&
      forum.encryption_mode !== 'e2ee' &&
      currentUser &&
      forum.origin_domain === currentUser.origin_domain
      ? entityRef(forum)
      : '';
  });
  const publicTopicRef = $derived(
    publicForumRef && channel && isThreadChannel(channel) && channel.encryption_mode !== 'e2ee'
      ? entityRef(channel)
      : ''
  );
  const publicForumStatus = $derived(publicForumRef ? publicPosting.status(publicForumRef) : null);
  const publicTopicStatus = $derived(publicTopicRef ? publicPosting.status(publicTopicRef) : null);
  $effect(() => {
    for (const ref of [publicForumRef, publicTopicRef]) {
      // Posting checks again, so a failed lookup only delays the notice.
      if (ref) untrack(() => void publicPosting.load(ref, true).catch(() => undefined));
    }
  });

  /** Runs a write to the open conversation, asking for consent first if it would be public. */
  function postInConversation<T>(post: (acknowledgement: object) => Promise<T>): Promise<T> {
    if (!publicTopicRef) return post({});
    return publicPosting.run(publicTopicRef, 'reply', (acknowledged) =>
      post(acknowledged ? { public_acknowledged: true } : {})
    );
  }
  const headerChannel = $derived(forumParent ?? channel);
  const threadDirectoryParent = $derived(
    channel && (channel.type === 0 || channel.type === 5)
      ? channel
      : parentChannel && (parentChannel.type === 0 || parentChannel.type === 5)
        ? parentChannel
        : null
  );
  const forumStarterMessage = $derived(
    channel && isThreadChannel(channel)
      ? (channel.starter_message ?? messages.find((message) => message.message_type === 0) ?? null)
      : null
  );
  const forumAppliedTags = $derived(
    forumParent?.available_tags?.filter((tag) => channel?.applied_tag_ids?.includes(tag.id)) ?? []
  );
  const threadTimelineStarter = $derived.by(() => {
    if (!canReadMessageHistory || !channel || !isThreadChannel(channel) || !channel.starter_message)
      return null;
    const starter = channel.starter_message;
    return messages.some((message) => entityKey(message) === entityKey(starter)) ? null : starter;
  });
  function isOwnThreadMember(member: ThreadMember) {
    if (!currentUser) return false;
    if (member.user) return entityKey(member.user) === entityKey(currentUser);
    return member.user_id === currentUser.id && member.user_domain === currentUser.origin_domain;
  }
  const currentThreadMember = $derived.by(() => {
    if (!channel || !isThreadChannel(channel) || !currentUser) return null;
    return channel.member ?? threadMembers.find(isOwnThreadMember) ?? null;
  });
  const currentThreadJoined = $derived(Boolean(currentThreadMember));
  const currentThreadNotificationLevel = $derived(
    currentThreadMember?.notification_level ?? 'inherit'
  );
  const pickerEmojis = $derived.by((): CustomEmojiOption[] => {
    if (!guild || !channel) return [];
    const activeGuild = guild;
    const mayUseExternal = channelHasPermission(channel, Permission.USE_EXTERNAL_EMOJIS);
    return availableEmojis
      .filter(
        (emoji) =>
          emoji.media_hash &&
          ((emoji.guild_id === activeGuild.id &&
            emoji.guild_domain === activeGuild.origin_domain) ||
            mayUseExternal)
      )
      .map((emoji) => ({
        ...emoji,
        url: assetUrl(emoji.media_hash ?? '', 'thumbnail_128', emoji.origin_domain),
        value: customEmojiToken(emoji)
      }))
      .filter((emoji) => Boolean(emoji.url && emoji.value));
  });
  const pickerStickers = $derived.by((): StickerOption[] => {
    if (!guild || !channel) return [];
    const mayUseExternal = channelHasPermission(channel, Permission.USE_EXTERNAL_STICKERS);
    return stickerOptions(
      availableStickers.filter(
        (sticker) =>
          (sticker.guild_id === guild?.id && sticker.guild_domain === guild?.origin_domain) ||
          mayUseExternal
      ),
      guild
    );
  });
  const currentReadState = $derived(channel ? unreadFor(channel) : undefined);

  async function markVisibleConversationRead() {
    if (!channel || markingRead) return;
    markingRead = true;
    readStateWarning = '';
    try {
      await markConversationsRead({ channel: entityRef(channel) });
      manualUnreadPaused = false;
    } catch (caught) {
      readStateWarning = userErrorMessage(
        caught,
        $t('ui_could_not_mark_the_channel_as_read_try_again_a173f51d')
      );
    } finally {
      markingRead = false;
    }
  }

  let onboardingPanel = $state<GuildOnboarding>();
  let onboardingChannels = $state<string[] | null>(null);
  let showAllOnboardingChannels = $state(false);
  const channelGroups = $derived(
    groupChannels(
      (guild?.channels ?? []).filter(
        (item) =>
          showAllOnboardingChannels ||
          !onboardingChannels?.length ||
          item.type === 4 ||
          onboardingChannels.includes(entityRef(item)) ||
          item.id === channel?.id
      )
    )
  );
  const dynamicPermission = (name: string, fallback: bigint): bigint =>
    (Permission as Record<string, bigint>)[name] ?? fallback;
  const CREATE_PUBLIC_THREADS = dynamicPermission('CREATE_PUBLIC_THREADS', 1n << 35n);
  const CREATE_PRIVATE_THREADS = dynamicPermission('CREATE_PRIVATE_THREADS', 1n << 36n);
  const MANAGE_THREADS = dynamicPermission('MANAGE_THREADS', 1n << 34n);
  const SEND_MESSAGES_IN_THREADS = dynamicPermission('SEND_MESSAGES_IN_THREADS', 1n << 38n);
  const USE_APPLICATION_COMMANDS = dynamicPermission('USE_APPLICATION_COMMANDS', 1n << 32n);
  const PIN_MESSAGES = dynamicPermission('PIN_MESSAGES', Permission.MANAGE_MESSAGES);
  const BYPASS_SLOWMODE = dynamicPermission('BYPASS_SLOWMODE', 1n << 52n);
  const CHANNEL_MOVE_PERMISSIONS = Permission.VIEW_CHANNEL | Permission.MANAGE_CHANNELS;
  const canManageChannels = $derived.by(() => {
    if (!guild) return false;
    if (
      currentUser &&
      guild.owner_id === currentUser.id &&
      (guild.owner_domain ?? guild.origin_domain) === currentUser.origin_domain
    )
      return true;
    try {
      const permissions = BigInt(guild.permissions ?? '0');
      return Boolean(permissions & (Permission.ADMINISTRATOR | Permission.MANAGE_CHANNELS));
    } catch {
      return false;
    }
  });
  const canManageRoles = $derived.by(() => {
    if (!guild) return false;
    if (
      currentUser &&
      guild.owner_id === currentUser.id &&
      (guild.owner_domain ?? guild.origin_domain) === currentUser.origin_domain
    )
      return true;
    try {
      const permissions = BigInt(guild.permissions ?? '0');
      return Boolean(permissions & (Permission.ADMINISTRATOR | Permission.MANAGE_ROLES));
    } catch {
      return false;
    }
  });
  function channelHasPermission(target: Channel, permission: bigint): boolean {
    if (!guild) return false;
    if (
      currentUser &&
      guild.owner_id === currentUser.id &&
      (guild.owner_domain ?? guild.origin_domain) === currentUser.origin_domain
    )
      return true;
    try {
      const effective = BigInt(target.permissions ?? guild.permissions ?? '0');
      return hasAllPermissions(effective, permission);
    } catch {
      return false;
    }
  }

  function currentGuildChannel(target: Channel): Channel | null {
    return guild?.channels?.find((item) => entityKey(item) === entityKey(target)) ?? null;
  }

  function channelParentOptions(target: Channel | null): Channel[] {
    const currentParent =
      target?.parent_id && target.parent_domain
        ? `${target.parent_id}@${target.parent_domain}`
        : '';
    return (guild?.channels ?? []).filter(
      (item) =>
        item.type === 4 &&
        (!target ||
          entityKey(item) === currentParent ||
          channelHasPermission(item, CHANNEL_MOVE_PERMISSIONS))
    );
  }

  const canReadMessageHistory = $derived(
    Boolean(
      channel &&
      channelHasPermission(channel, Permission.VIEW_CHANNEL) &&
      channelHasPermission(channel, Permission.READ_MESSAGE_HISTORY)
    )
  );
  let previouslyCouldReadMessageHistory = false;

  $effect(() => {
    const allowed = canReadMessageHistory;
    const lostAccess = previouslyCouldReadMessageHistory && !allowed;
    const gainedAccess = !previouslyCouldReadMessageHistory && allowed && channelReady;
    previouslyCouldReadMessageHistory = allowed;
    if (lostAccess) {
      untrack(() => {
        setMessages([]);
        pinnedMessages = [];
        pinsOpen = false;
        messageSearchOpen = false;
        hasEarlier = false;
        hasLater = false;
        readAcknowledgements.reset();
        readStateWarning = '';
      });
    } else if (gainedAccess) {
      untrack(recoverCurrentRoute);
    }
  });

  function isVoiceLikeChannel(
    target: Channel | null | undefined
  ): target is Channel & { type: 2 | 13 } {
    return target?.type === 2 || target?.type === 13;
  }

  $effect(() => {
    const key = channel ? entityKey(channel) : '';
    if (key !== voiceChannelKey) {
      voiceChannelKey = key;
      voiceStartedAt = null;
      if (guild && isVoiceLikeChannel(channel)) {
        authenticatedGateway.client.requestChannelInfo(entityRef(guild));
      }
    }
  });

  function guildHasPermission(permission: bigint): boolean {
    if (!guild) return false;
    if (
      currentUser &&
      guild.owner_id === currentUser.id &&
      (guild.owner_domain ?? guild.origin_domain) === currentUser.origin_domain
    )
      return true;
    try {
      return Boolean(BigInt(guild.permissions ?? '0') & (Permission.ADMINISTRATOR | permission));
    } catch {
      return false;
    }
  }

  const canCreateExternalEvents = $derived(guildHasPermission(Permission.CREATE_EVENTS));
  const canManageExternalEvents = $derived(guildHasPermission(Permission.MANAGE_EVENTS));
  const canCreateScheduledEvents = $derived(
    canCreateExternalEvents ||
      (guild?.channels ?? []).some((item) => canCreateScheduledEventInChannel(item))
  );

  async function openScheduledEvents(startCreating = false) {
    if (!guild || scheduledEventsLoading) return;
    eventsOpen = true;
    createEventOnOpen = startCreating;
    closeMobileNavigation(false);
    scheduledEventsLoading = true;
    scheduledEventsError = '';
    try {
      scheduledEvents = await listScheduledEvents(entityRef(guild));
    } catch (caught) {
      scheduledEventsError = userErrorMessage(
        caught,
        $t('ui_could_not_load_this_guild_s_events_cb057baa')
      );
    } finally {
      scheduledEventsLoading = false;
    }
  }

  const replicaSyncWarning = $derived(guild ? guildReplicaSyncGuidance(guild) : null);
  const historySyncWarning = $derived(guild ? guildHistorySyncGuidance(guild) : null);
  const timeoutGuidance = $derived(selfModerationGuidance(selfModeration));

  const canCreateCurrentChannelInvite = $derived(
    Boolean(
      channel && channel.type !== 4 && channelHasPermission(channel, Permission.CREATE_INVITE)
    )
  );
  const proxyOnly = $derived(
    channel?.federation_delivery === 'proxy' || loadedRouteChannel?.federation_delivery === 'proxy'
  );
  let proxyText = $state('');
  // A lost response can follow a committed send. Keep the idempotency key
  // for retries in this composer only, without persisting a pending message.
  let proxyNonce: string | undefined;
  const canSendMessages = $derived(
    Boolean(
      channel &&
      (isThreadChannel(channel)
        ? (!channel.locked || channelHasPermission(channel, MANAGE_THREADS)) &&
          channelHasPermission(channel, SEND_MESSAGES_IN_THREADS)
        : channelHasPermission(channel, Permission.SEND_MESSAGES)) &&
      !threadEncryptionBusy &&
      (channel.encryption_mode !== 'e2ee' || channel.encryption_state === 'active') &&
      !threadRequiresE2EEActivation(channel)
    )
  );
  const canManageThreads = $derived(
    Boolean(channel && channelHasPermission(channel, MANAGE_THREADS))
  );
  const canEditCurrentThread = $derived(
    Boolean(
      channel &&
      isThreadChannel(channel) &&
      (canManageThreads ||
        (!channel.locked &&
          currentUser &&
          channel.owner_id === currentUser.id &&
          channel.owner_domain === currentUser.origin_domain))
    )
  );
  const canInviteThreadMembers = $derived(
    Boolean(
      channel &&
      isThreadChannel(channel) &&
      !channel.archived &&
      channelHasPermission(channel, SEND_MESSAGES_IN_THREADS) &&
      (channel.type !== 12 || canManageThreads || (channel.invitable && currentThreadJoined))
    )
  );
  const canRemoveThreadMembers = $derived(
    Boolean(
      channel &&
      !channel.archived &&
      (canManageThreads ||
        (channel.type === 12 &&
          currentUser &&
          channel.owner_id === currentUser.id &&
          channel.owner_domain === currentUser.origin_domain))
    )
  );
  const canEnableThreadEncryption = $derived(
    Boolean(
      channel &&
      isThreadChannel(channel) &&
      !channel.archived &&
      canEditCurrentThread &&
      e2eeActivationEnabled &&
      channel.encryption_mode !== 'e2ee'
    )
  );
  const canRekeyThreadEncryption = $derived(
    Boolean(
      channel &&
      isThreadChannel(channel) &&
      !channel.archived &&
      canEditCurrentThread &&
      channel.encryption_mode === 'e2ee' &&
      channel.encryption_state === 'rekeying'
    )
  );
  const canCreatePublicThreads = $derived(
    Boolean(
      channel &&
      threadParentAllowsChildCreation(channel) &&
      channelHasPermission(channel, CREATE_PUBLIC_THREADS)
    )
  );
  const canCreateNativeThread = $derived(
    Boolean(
      channel &&
      (channel.type === 0 || channel.type === 5) &&
      canCreatePublicThreads &&
      channelHasPermission(channel, SEND_MESSAGES_IN_THREADS)
    )
  );
  const canCreateDirectoryPublicThread = $derived(
    Boolean(
      threadDirectoryParent &&
      threadParentAllowsChildCreation(threadDirectoryParent) &&
      channelHasPermission(threadDirectoryParent, CREATE_PUBLIC_THREADS)
    )
  );
  const canCreateDirectoryPrivateThread = $derived(
    Boolean(
      threadDirectoryParent?.type === 0 &&
      threadParentAllowsChildCreation(threadDirectoryParent) &&
      channelHasPermission(threadDirectoryParent, CREATE_PRIVATE_THREADS)
    )
  );
  const canSendDirectoryStarter = $derived(
    Boolean(
      threadDirectoryParent &&
      threadDirectoryParent.encryption_mode !== 'e2ee' &&
      channelHasPermission(threadDirectoryParent, SEND_MESSAGES_IN_THREADS)
    )
  );
  const canCreateForumPost = $derived(
    Boolean(
      channel && isForumChannel(channel) && channelHasPermission(channel, Permission.SEND_MESSAGES)
    )
  );
  const canAddReactions = $derived(
    Boolean(channel && !channel.archived && channelHasPermission(channel, Permission.ADD_REACTIONS))
  );
  const canAttachFiles = $derived(
    Boolean(
      !proxyOnly &&
      canSendMessages &&
      channel &&
      channelHasPermission(channel, Permission.ATTACH_FILES)
    )
  );
  const canCreatePoll = $derived(
    Boolean(
      !proxyOnly &&
      canSendMessages &&
      channel &&
      channelHasPermission(channel, Permission.SEND_POLLS)
    )
  );
  const forwardDestinations = $derived(
    channel ? forwardingDestinations(channel, entities.channels.values) : []
  );
  const forumUploadTarget = $derived(channel && isForumChannel(channel) ? channel : forumParent);
  const canAttachForumFiles = $derived(
    Boolean(
      forumUploadTarget &&
      channelHasPermission(forumUploadTarget, Permission.SEND_MESSAGES) &&
      channelHasPermission(forumUploadTarget, Permission.ATTACH_FILES)
    )
  );
  const canPinMessages = $derived(
    Boolean(
      channel &&
      canReadMessageHistory &&
      channelSupportsMessagePins(channel) &&
      !channel.archived &&
      channelHasPermission(channel, PIN_MESSAGES)
    )
  );
  const canUseApplicationCommands = $derived(
    Boolean(channel && channelHasPermission(channel, USE_APPLICATION_COMMANDS))
  );
  const canSendUserContextCommands = $derived(
    Boolean(
      channel &&
      (isThreadChannel(channel)
        ? channelHasPermission(channel, SEND_MESSAGES_IN_THREADS)
        : channelHasPermission(channel, Permission.SEND_MESSAGES))
    )
  );
  const installationEligibleApplicationCommands = $derived(
    applicationCommands.filter((command) =>
      applicationCommandAllowedByUsePermission(command, canUseApplicationCommands)
    )
  );
  const usableApplicationCommands = $derived(
    installationEligibleApplicationCommands.filter((command) =>
      applicationCommandAllowedByChannelPermissions(
        command,
        canUseApplicationCommands,
        canSendUserContextCommands
      )
    )
  );
  const canFollowAnnouncements = $derived(
    Boolean(guild && channel && canReadAnnouncementChannel(channel, guild))
  );
  const canBypassSlowmode = $derived(
    Boolean(channel && channelHasPermission(channel, BYPASS_SLOWMODE))
  );
  function canPublishMessage(message: Message): boolean {
    return Boolean(
      channel &&
      canPublishAnnouncementMessage(
        channel,
        message,
        currentUser,
        canSendMessages,
        channelHasPermission(channel, Permission.MANAGE_MESSAGES)
      )
    );
  }
  // Sending and catching up can complete in either order.
  $effect(() => {
    if (
      visitReadRef &&
      currentUser &&
      !manualUnreadPaused &&
      !currentReadState?.unread &&
      hasSentSince(messages, visitReadRef, currentUser)
    ) {
      visitReadRef = null;
      visitReadInclusive = false;
    }
  });

  const timeline = $derived(
    withInteractionResponses(
      buildTimeline(
        messages.filter((message) => !entities.isMessageBlocked(message)),
        visitReadRef,
        visitReadInclusive
      ),
      Object.values(interactionResponses.byResponse),
      channel ? entityRef(channel) : ''
    )
  );
  const aroundMessage = $derived(page.url.searchParams.get('around'));
  const targetTimelineKey = $derived.by(() => {
    const reference = historyTarget;
    if (!reference) return null;
    const target = messages.find((message) => matchesEntityRef(reference, message, localDomain));
    // Deleted/expired anchors still have a valid ordered history window.
    return target && timeline.some((item) => item.key === `message:${entityKey(target)}`)
      ? `message:${entityKey(target)}`
      : (timeline.find((item) => item.kind === 'new')?.key ??
          timeline.find((item) => item.kind === 'message')?.key ??
          null);
  });

  function referencedMessage(message: Message): Message | null {
    return resolvedReferencedMessage(message, messages);
  }

  function resetTyping() {
    typingState.reset();
  }

  function registerTyping(userId: string, userDomain?: string) {
    const domain = userDomain ?? localDomain;
    if (currentUser?.id === userId && currentUser.origin_domain === domain) return;
    const user =
      members.find((member) => member.user.id === userId && member.user.origin_domain === domain)
        ?.user ??
      entities.users.values.find(
        (candidate) => candidate.id === userId && candidate.origin_domain === domain
      );
    typingState.register({
      ref: `${userId}@${domain}`,
      name: userDisplayName(user)
    });
  }
  const completionQuery = $derived(completionAt(content, composerCursor));
  const completionOptions = $derived.by((): Completion[] => {
    if (!completionQuery) return [];
    if (completionQuery.marker === '@')
      return [
        ...memberCompletions(members, completionQuery.query),
        ...roleCompletions(guild?.roles ?? [], completionQuery.query, {
          canMentionUnmentionable: Boolean(
            channel && channelHasPermission(channel, Permission.MENTION_EVERYONE)
          )
        })
      ];
    if (completionQuery.marker === '#')
      return channelCompletions(guild?.channels ?? [], completionQuery.query);
    if (completionQuery.marker === '/') {
      if (channel?.archived) return [];
      const commands = commandCompletions(usableApplicationCommands, completionQuery.query);
      const needle = completionQuery.query.toLocaleLowerCase();
      return canCreateNativeThread && 'thread'.includes(needle)
        ? [
            {
              value: '/thread',
              label: '/thread',
              detail: 'Create a thread · name, message',
              kind: 'application-command' as const
            },
            ...commands
          ]
        : commands;
    }
    const needle = completionQuery.query.toLocaleLowerCase();
    const custom = pickerEmojis
      .filter((emoji) => emoji.name.toLocaleLowerCase().includes(needle))
      .map((emoji) => ({
        value: emoji.value,
        label: `:${emoji.name}:`,
        detail: emoji.guild_name ?? 'Custom emoji',
        imageUrl: emoji.url,
        kind: 'custom-emoji' as const
      }));
    return [...custom, ...unicodeEmojiCompletions(unicodeEmojis, needle)];
  });

  $effect(() => {
    if (completionQuery?.marker !== ':' || unicodeEmojis.length || emojiCatalogLoading) return;
    emojiCatalogLoading = true;
    void loadUnicodeEmojis()
      .then((items) => (unicodeEmojis = items))
      .finally(() => (emojiCatalogLoading = false));
  });

  const setMessages = (items: Message[]) => {
    const target = channel;
    if (!target) {
      entities.messages.upsertMany(items);
      return;
    }
    entities.messages.replaceWhere(
      items,
      (message) =>
        message.channel_id === target.id && message.channel_domain === target.origin_domain
    );
  };
  const setReadStates = (items: ReadStateStatus[]) => entities.readStates.replace(items);
  const setMembers = (items: GuildMemberSummary[]) => {
    entities.members.replaceWhere(items, (member) =>
      matchesEntityRef(
        guildId,
        { id: member.guild_id, origin_domain: member.guild_domain },
        localDomain
      )
    );
    for (const member of items) {
      entities.users.upsert(member.user);
      if (member.presence) entities.setPresence(member.user, member.presence);
    }
  };
  const preserveHistorySync = (item: Guild): Guild => {
    const current = entities.guilds.get(entityKey(item));
    if (!current?.history_sync_status || item.history_sync_status) return item;
    return {
      ...item,
      history_sync_status: current.history_sync_status,
      history_sync_error_code: current.history_sync_error_code,
      history_sync_retry_after_ms: current.history_sync_retry_after_ms,
      history_sync_resource: current.history_sync_resource
    };
  };
  const setGuilds = (items: Guild[]) => {
    entities.ingestGuilds(items.map(preserveHistorySync));
  };

  function setCurrentChannels(channels: Channel[]) {
    if (!guild) return;
    const reconciled = [
      ...new Map(channels.map((channel) => [entityKey(channel), channel])).values()
    ];
    guild = { ...guild, channels: reconciled };
    entities.guilds.upsert(guild);
    entities.channels.upsertMany(reconciled);
  }

  function revokeActiveGuildAccess(removed: Pick<Guild, 'id' | 'origin_domain'>) {
    const removedRef = entityKey(removed);
    if (revokedGuildAccessRef === removedRef) return;
    revokedGuildAccessRef = removedRef;
    loadGeneration += 1;
    snapshotGeneration += 1;
    voiceRefreshSequence += 1;
    forumRequestSequence += 1;
    selfModerationRequest += 1;
    dispatchBuffer = null;
    moderationGeneration += 1;
    moderationController?.abort();
    moderationController = null;
    if (selfModerationExpiryTimer !== null) window.clearTimeout(selfModerationExpiryTimer);
    selfModerationExpiryTimer = null;
    if (selfModerationRetryTimer !== null) window.clearTimeout(selfModerationRetryTimer);
    selfModerationRetryTimer = null;
    if (slowmodeTimer !== null) window.clearInterval(slowmodeTimer);
    slowmodeTimer = null;
    pendingForumRefresh = 0;
    readAcknowledgements.reset();
    resetTyping();
    resetUploads();
    resetForumUploads();
    pendingSends.clear();
    setMessages([]);
    setMembers([]);
    entities.removeGuild(removed);

    guild = null;
    loadedRouteChannel = null;
    selfModeration = null;
    selfModerationWarning = '';
    content = '';
    applicationCommands = [];
    selectedApplicationCommand = null;
    messageSearchOpen = false;
    gifPickerOpen = false;
    emojiPickerOpen = false;
    commandOptionValues = {};
    commandNotice = '';
    availableEmojis = [];
    availableStickers = [];
    forwardingMessage = null;
    replyingMessage = null;
    editingMessage = null;
    composerDraftBeforeEdit = null;
    pinnedMessages = [];
    pinsOpen = false;
    readStateWarning = '';
    timelineAtBottom = false;
    hasEarlier = false;
    loadingEarlier = false;
    hasLater = false;
    loadingLater = false;
    forumPosts = [];
    forumHasMore = false;
    forumCursor = '';
    threadMembers = [];
    threadCreateSource = null;
    threadDirectoryActive = [];
    threadDirectoryArchived = [];
    pendingEncryptedForumStarter = null;
    scheduledEvents = [];
    channelMenu = null;
    channelDialogOpen = false;
    channelDialogTarget = null;
    channelDeleteTarget = null;
    inviteDialogOpen = false;
    profile = null;
    moderationDialog = null;
    moderationBusy = false;
    voiceOccupancy = {};
    voiceOccupancyErrors = {};
    voiceOccupancyLoading = {};
    e2eeClient = null;
    e2eeSafetyNumber = '';
    channelReady = false;
    busy = false;
    error = $t('ui_this_guild_is_unavailable_or_you_no_longer_ha_70ba0e65');
    window.location.assign(resolve('home'));
  }

  function withCurrentThreads(channels: Channel[]): Channel[] {
    const threads = (guild?.channels ?? []).filter(isThreadChannel);
    return [
      ...channels,
      ...threads.filter((thread) => !channels.some((item) => entityKey(item) === entityKey(thread)))
    ];
  }

  function closeChannelMenu(restoreFocus = false) {
    const returnFocus = channelMenuReturnFocus;
    channelMenu = null;
    channelMenuReturnFocus = null;
    if (restoreFocus && returnFocus?.isConnected) {
      void tick().then(() => returnFocus.focus());
    }
  }

  function openChannelMenu(
    target: Channel | null,
    anchor: HTMLElement,
    pointer?: { x: number; y: number }
  ) {
    if (channelDialogOpen || (!target && !canManageChannels)) return;
    dismissFloatingLayers();
    closeChannelMenu(false);
    const bounds = anchor.getBoundingClientRect();
    const x = pointer?.x ?? Math.min(bounds.right, bounds.left + 28);
    const y = pointer?.y ?? Math.min(bounds.bottom, bounds.top + 28);
    channelMenuReturnFocus =
      anchor.tabIndex >= 0
        ? anchor
        : (anchor.querySelector<HTMLElement>(':scope > button:not([disabled]), :scope > a[href]') ??
          activeElement());
    channelMenu = { channel: target, x, y };
    void tick().then(() => {
      if (channelMenu && channelMenuElement) {
        placeContextMenu(channelMenuElement, channelMenu.x, channelMenu.y);
        channelMenuItems()[0]?.focus();
      }
    });
  }

  function showChannelMenu(event: MouseEvent, target: Channel | null) {
    event.preventDefault();
    event.stopPropagation();
    const anchor = event.currentTarget;
    if (!(anchor instanceof HTMLElement)) return;
    const pointer =
      event.clientX === 0 && event.clientY === 0
        ? undefined
        : { x: event.clientX, y: event.clientY };
    openChannelMenu(target, anchor, pointer);
  }

  function showChannelMenuFromKeyboard(event: KeyboardEvent, target: Channel | null) {
    if (event.key !== 'ContextMenu' && !(event.shiftKey && event.key === 'F10')) return;
    if (event.target !== event.currentTarget) return;
    event.preventDefault();
    event.stopPropagation();
    const anchor = event.currentTarget;
    if (anchor instanceof HTMLElement) openChannelMenu(target, anchor);
  }

  function activeElement(): HTMLElement | null {
    return document.activeElement instanceof HTMLElement ? document.activeElement : null;
  }

  function channelMenuItems(): HTMLElement[] {
    if (!channelMenuElement) return [];
    return Array.from(
      channelMenuElement.querySelectorAll<HTMLElement>('[role="menuitem"]:not([disabled])')
    );
  }

  function channelMenuKeydown(event: KeyboardEvent) {
    if (!channelMenu) return;
    if (event.key === 'Escape' || event.key === 'Tab') {
      event.preventDefault();
      closeChannelMenu(true);
      return;
    }
    const items = channelMenuItems();
    if (!items.length) return;
    const focused = activeElement();
    const currentIndex = focused ? items.indexOf(focused) : -1;
    let nextIndex: number | null = null;
    if (event.key === 'ArrowDown') {
      nextIndex = currentIndex < 0 ? 0 : (currentIndex + 1) % items.length;
    } else if (event.key === 'ArrowUp') {
      nextIndex =
        currentIndex < 0 ? items.length - 1 : (currentIndex - 1 + items.length) % items.length;
    } else if (event.key === 'Home') {
      nextIndex = 0;
    } else if (event.key === 'End') {
      nextIndex = items.length - 1;
    }
    if (nextIndex === null) return;
    event.preventDefault();
    items[nextIndex]?.focus();
  }

  async function copyChannelValue(value: string, event: MouseEvent) {
    event.stopPropagation();
    closeChannelMenu(true);
    try {
      await navigator.clipboard.writeText(value);
    } catch {
      error = $t('ui_browser_denied_clipboard_access_allow_clipboa_1319db32');
    }
  }

  function absoluteChannelLink(target: Channel): string {
    if (!guild) return window.location.href;
    return `${window.location.origin}${guildChannelPath(guild, target)}`;
  }

  async function openMobileNavigation() {
    mobileNavigationOpen = true;
    await tick();
    mobileNavigationClose?.focus();
  }

  function closeMobileNavigation(restoreFocus = true) {
    if (!mobileNavigationOpen) return;
    mobileNavigationOpen = false;
    if (restoreFocus) void tick().then(() => mobileNavigationToggle?.focus());
  }

  function toggleMobileNavigation() {
    if (mobileNavigationOpen) closeMobileNavigation();
    else void openMobileNavigation();
  }

  function mobileNavigationKeydown(event: KeyboardEvent) {
    if (!mobileNavigationOpen) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      closeMobileNavigation();
      return;
    }
    if (event.key !== 'Tab' || !mobileNavigationDrawer) return;
    const focusable = Array.from(
      mobileNavigationDrawer.querySelectorAll<HTMLElement>(
        'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
      )
    );
    if (!focusable.length) {
      event.preventDefault();
      return;
    }
    const first = focusable[0];
    const last = focusable.at(-1) ?? first;
    if (!mobileNavigationDrawer.contains(document.activeElement)) {
      event.preventDefault();
      (event.shiftKey ? last : first).focus();
    } else if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }

  function openChannelDialog(
    type: number,
    parent: Channel | null = null,
    target: Channel | null = null,
    invoker: HTMLElement | null = null
  ) {
    if (target) {
      const current = currentGuildChannel(target);
      if (!current || !channelHasPermission(current, Permission.MANAGE_CHANNELS)) return;
      target = current;
    } else if (!canManageChannels) return;
    const returnFocus = channelMenuReturnFocus ?? invoker ?? activeElement();
    channelDialogReturnFocus = mobileNavigationOpen ? mobileNavigationToggle : returnFocus;
    closeChannelMenu(false);
    if (mobileNavigationOpen) closeMobileNavigation(false);
    channelDialogTarget = target;
    channelDialogName = target?.name ?? '';
    channelDialogType = target?.type ?? type;
    channelDialogTrackerPrefix = '';
    channelDialogParent =
      target?.parent_id && target.parent_domain
        ? `${target.parent_id}@${target.parent_domain}`
        : parent
          ? entityKey(parent)
          : '';
    channelDialogError = '';
    channelDialogOpen = true;
    void tick().then(() => channelDialogInput?.focus());
  }

  function closeChannelDialog(restoreFocus = true) {
    if (channelDialogBusy) return;
    const returnFocus = channelDialogReturnFocus;
    channelDialogOpen = false;
    channelDialogTarget = null;
    channelDialogError = '';
    channelDialogReturnFocus = null;
    if (restoreFocus && returnFocus?.isConnected) {
      void tick().then(() => returnFocus.focus());
    }
  }

  function channelDialogKeydown(event: KeyboardEvent) {
    if (!channelDialogOpen || !channelDialogElement) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      closeChannelDialog();
      return;
    }
    if (event.key !== 'Tab') return;
    trapDialogFocus(
      event,
      channelDialogElement,
      'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
    );
  }

  function openQuickInvite(invoker: HTMLElement) {
    if (!guild || !channel || !canCreateCurrentChannelInvite || inviteDialogOpen) return;
    inviteDialogReturnFocus = mobileNavigationOpen ? mobileNavigationToggle : invoker;
    if (mobileNavigationOpen) closeMobileNavigation(false);
    inviteDialogOpen = true;
  }

  function closeQuickInvite() {
    const returnFocus = inviteDialogReturnFocus;
    inviteDialogOpen = false;
    inviteDialogReturnFocus = null;
    if (returnFocus?.isConnected) void tick().then(() => returnFocus.focus());
  }

  function requestChannelDeletion(target: Channel) {
    const current = currentGuildChannel(target);
    if (!current || !channelHasPermission(current, Permission.MANAGE_CHANNELS)) return;
    target = current;
    channelDeleteReturnFocus = channelMenuReturnFocus ?? activeElement();
    closeChannelMenu(false);
    channelDeleteTarget = target;
    error = '';
    void tick().then(() => channelDeleteCancel?.focus());
  }

  function closeChannelDeleteDialog(restoreFocus = true) {
    if (channelDeleteBusy) return;
    const returnFocus = channelDeleteReturnFocus;
    channelDeleteTarget = null;
    channelDeleteReturnFocus = null;
    if (restoreFocus && returnFocus?.isConnected) {
      void tick().then(() => returnFocus.focus());
    }
  }

  function channelDeleteDialogKeydown(event: KeyboardEvent) {
    if (!channelDeleteTarget || !channelDeleteDialog) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      closeChannelDeleteDialog();
      return;
    }
    if (event.key !== 'Tab') return;
    trapDialogFocus(
      event,
      channelDeleteDialog,
      'button:not([disabled]), [tabindex]:not([tabindex="-1"])'
    );
  }

  const channelDialogDirty = $derived(
    !channelDialogTarget ||
      channelDialogName.trim() !== (channelDialogTarget.name ?? '') ||
      channelDialogParent !==
        (channelDialogTarget.parent_id && channelDialogTarget.parent_domain
          ? `${channelDialogTarget.parent_id}@${channelDialogTarget.parent_domain}`
          : '')
  );

  async function saveChannelDialog() {
    if (!channelDialogDirty) return;
    if (!guild || channelDialogBusy || !channelDialogName.trim()) return;
    const targetGuild = entityRef(guild);
    const routeGeneration = loadGeneration;
    const target = channelDialogTarget;
    const currentTarget = target ? currentGuildChannel(target) : null;
    if (target) {
      if (!currentTarget || !channelHasPermission(currentTarget, CHANNEL_MOVE_PERMISSIONS)) return;
    } else if (!canManageChannels) return;
    const stillCurrent = () =>
      routeGeneration === loadGeneration &&
      guild !== null &&
      entityRef(guild) === targetGuild &&
      channelDialogTarget === target;
    const parent = guild.channels?.find(
      (item) => entityKey(item) === channelDialogParent && item.type === 4
    );
    if (channelDialogParent && !parent) {
      channelDialogError = $t('ui_that_category_is_no_longer_available_3259687c');
      return;
    }
    const parentChanged = Boolean(
      currentTarget &&
      channelDialogParent !==
        (currentTarget.parent_id && currentTarget.parent_domain
          ? `${currentTarget.parent_id}@${currentTarget.parent_domain}`
          : '')
    );
    if (parentChanged && parent && !channelHasPermission(parent, CHANNEL_MOVE_PERMISSIONS)) {
      channelDialogError = $t('ui_you_cannot_move_this_channel_to_that_category_c8b19993');
      return;
    }
    channelDialogBusy = true;
    channelDialogError = '';
    let saved = false;
    try {
      if (target && currentTarget) {
        const updated = await api<Channel>(
          `/guilds/${encodeURIComponent(targetGuild)}/channels/${encodeURIComponent(entityRef(currentTarget))}`,
          {
            method: 'PATCH',
            body: JSON.stringify({
              name: channelDialogName.trim(),
              parent_id: currentTarget.type === 4 ? null : (parent?.id ?? null)
            })
          }
        );
        if (!stillCurrent()) return;
        setCurrentChannels(
          (guild.channels ?? []).map((item) =>
            entityKey(item) === entityKey(updated) ? updated : item
          )
        );
      } else {
        const created = await api<Channel>(`/guilds/${encodeURIComponent(targetGuild)}/channels`, {
          method: 'POST',
          body: JSON.stringify({
            name: channelDialogName.trim(),
            type: channelDialogType,
            parent_id: channelDialogType === 4 ? null : (parent?.id ?? null),
            ...(channelDialogType === TRACKER_CHANNEL_TYPE && channelDialogTrackerPrefix.trim()
              ? { tracker_key_prefix: channelDialogTrackerPrefix.trim().toUpperCase() }
              : {})
          })
        });
        if (!stillCurrent()) return;
        setCurrentChannels([...(guild.channels ?? []), created]);
      }
      saved = true;
      saveNotice = 'Channel saved.';
    } catch (caught) {
      if (!stillCurrent()) return;
      channelDialogError = userErrorMessage(
        caught,
        $t('ui_could_not_save_the_channel_check_its_details__a9e0b576')
      );
    } finally {
      if (stillCurrent()) {
        channelDialogBusy = false;
        if (saved) closeChannelDialog();
      }
    }
  }

  async function removeChannel(target: Channel) {
    const current = currentGuildChannel(target);
    if (
      !guild ||
      channelDeleteBusy ||
      channelDeleteTarget !== target ||
      !current ||
      !channelHasPermission(current, Permission.MANAGE_CHANNELS)
    )
      return;
    const label = target.type === 4 ? 'category' : 'channel';
    const targetGuild = entityRef(guild);
    const routeGeneration = loadGeneration;
    const deletionGeneration = ++channelDeleteGeneration;
    const stillCurrent = () =>
      deletionGeneration === channelDeleteGeneration &&
      routeGeneration === loadGeneration &&
      guild !== null &&
      entityRef(guild) === targetGuild &&
      channelDeleteTarget === target;
    channelDeleteBusy = true;
    error = '';
    try {
      await api(
        `/guilds/${encodeURIComponent(targetGuild)}/channels/${encodeURIComponent(entityRef(target))}`,
        { method: 'DELETE' }
      );
      if (!stillCurrent()) return;
      const remaining = (guild?.channels ?? []).filter(
        (item) => entityKey(item) !== entityKey(target)
      );
      setCurrentChannels(remaining);
      channelDeleteBusy = false;
      closeChannelDeleteDialog();
      if (channel && entityKey(channel) === entityKey(target)) {
        const next = remaining.find((item) => item.type !== 4);
        window.location.assign(guild && next ? guildChannelPath(guild, next) : resolve('home'));
      }
    } catch (caught) {
      if (!stillCurrent()) return;
      error = userErrorMessage(caught, `Could not delete the ${label}. Try again.`);
    } finally {
      if (deletionGeneration === channelDeleteGeneration) channelDeleteBusy = false;
    }
  }

  async function setChannelUnread(target: Channel, unread: boolean) {
    closeChannelMenu(true);
    if (
      !channelHasPermission(target, Permission.VIEW_CHANNEL) ||
      !channelHasPermission(target, Permission.READ_MESSAGE_HISTORY)
    )
      return;
    if (markingRead) return;
    if (unread) return markUnread(target);
    markingRead = true;
    try {
      await markConversationsRead({ channel: entityRef(target) });
      if (channel && entityKey(channel) === entityKey(target)) manualUnreadPaused = false;
    } catch (caught) {
      error = userErrorMessage(
        caught,
        $t('ui_could_not_mark_the_channel_as_read_try_again_a173f51d')
      );
    } finally {
      markingRead = false;
    }
  }

  function canStartChannelMove(target: Channel): boolean {
    if (!guild || !canManageChannels || reorderingChannels) return false;
    const current = currentGuildChannel(target);
    if (!current) return false;
    if (current.parent_id && current.parent_domain) {
      const parent = guild.channels?.find(
        (item) =>
          item.type === 4 &&
          item.id === current.parent_id &&
          item.origin_domain === current.parent_domain
      );
      return Boolean(parent && channelHasPermission(parent, CHANNEL_MOVE_PERMISSIONS));
    }
    if (current.type === 4) {
      const hasChildren = guild.channels?.some(
        (item) => item.parent_id === current.id && item.parent_domain === current.origin_domain
      );
      if (hasChildren) return channelHasPermission(current, CHANNEL_MOVE_PERMISSIONS);
    }
    return true;
  }

  function canPersistChannelOrder(previous: Channel[], next: Channel[], movedKey: string): boolean {
    if (!canManageChannels) return false;
    const targets = channelOrderPermissionTargets(previous, next, movedKey);
    return Boolean(
      targets &&
      targets.every((target) => {
        const current = currentGuildChannel(target);
        return Boolean(current && channelHasPermission(current, CHANNEL_MOVE_PERMISSIONS));
      })
    );
  }

  function channelDropPlacement(
    event: DragEvent,
    dragged: Channel,
    target: Channel | null
  ): ChannelDropPlacement {
    if (!target) return 'ungrouped';
    if (target.type === 4 && dragged.type !== 4) return 'inside';
    const bounds = (event.currentTarget as HTMLElement).getBoundingClientRect();
    return event.clientY > bounds.top + bounds.height / 2 ? 'after' : 'before';
  }

  function channelDragStart(event: DragEvent, target: Channel) {
    if (!canStartChannelMove(target)) {
      event.preventDefault();
      return;
    }
    draggedChannelKey = entityKey(target);
    closeChannelMenu();
    event.dataTransfer?.setData('text/plain', draggedChannelKey);
    if (event.dataTransfer) event.dataTransfer.effectAllowed = 'move';
  }

  function channelDragEnd() {
    draggedChannelKey = null;
    dragOverChannelKey = null;
    dragOverChannelPlacement = null;
  }

  function channelDragLeave(event: DragEvent, key: string) {
    const current = event.currentTarget as HTMLElement;
    if (current.contains(event.relatedTarget as Node | null)) return;
    if (dragOverChannelKey === key) {
      dragOverChannelKey = null;
      dragOverChannelPlacement = null;
    }
  }

  function channelDragOver(event: DragEvent, target: Channel | null) {
    if (target) event.stopPropagation();
    if (draggedVoiceMember) {
      voiceChannelDragOver(event, target);
      return;
    }
    if (!draggedChannelKey || !guild || reorderingChannels) return;
    const dragged = guild?.channels?.find((item) => entityKey(item) === draggedChannelKey);
    if (!dragged) return;
    const placement = channelDropPlacement(event, dragged, target);
    const previous = ordinaryGuildChannels(guild.channels ?? []);
    const next = moveChannel(
      previous,
      draggedChannelKey,
      target ? entityKey(target) : null,
      placement
    );
    const key = target ? entityKey(target) : 'ungrouped';
    if (
      !channelOrderChanged(previous, next) ||
      !canPersistChannelOrder(previous, next, draggedChannelKey)
    ) {
      if (dragOverChannelKey === key) {
        dragOverChannelKey = null;
        dragOverChannelPlacement = null;
      }
      return;
    }
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = 'move';
    dragOverChannelKey = key;
    dragOverChannelPlacement = placement;
  }

  async function channelDrop(event: DragEvent, target: Channel | null) {
    if (target) event.stopPropagation();
    if (draggedVoiceMember) {
      await voiceChannelDrop(event, target);
      return;
    }
    if (!draggedChannelKey || !guild || reorderingChannels) return;
    event.preventDefault();
    const dragged = guild.channels?.find((item) => entityKey(item) === draggedChannelKey);
    if (!dragged) return;
    const previous = ordinaryGuildChannels(guild.channels ?? []);
    const next = moveChannel(
      previous,
      draggedChannelKey,
      target ? entityKey(target) : null,
      channelDropPlacement(event, dragged, target)
    );
    const movedKey = draggedChannelKey;
    channelDragEnd();
    await persistChannelOrder(previous, next, movedKey, 'Channel order saved.');
  }

  function channelReorderSiblings(target: Channel): Channel[] {
    if (target.type === 4) {
      return channelGroups.flatMap((group) => (group.category ? [group.category] : []));
    }
    return (
      channelGroups.find((group) =>
        group.channels.some((item) => entityKey(item) === entityKey(target))
      )?.channels ?? []
    );
  }

  function canMoveChannel(target: Channel, direction: -1 | 1): boolean {
    if (!guild || !canStartChannelMove(target)) return false;
    const siblings = channelReorderSiblings(target);
    const index = siblings.findIndex((item) => entityKey(item) === entityKey(target));
    const neighbor = siblings[index + direction];
    if (index < 0 || !neighbor) return false;
    const previous = ordinaryGuildChannels(guild.channels ?? []);
    const next = moveChannel(
      previous,
      entityKey(target),
      entityKey(neighbor),
      direction < 0 ? 'before' : 'after'
    );
    return canPersistChannelOrder(previous, next, entityKey(target));
  }

  async function moveChannelByStep(target: Channel, direction: -1 | 1) {
    if (!guild || !canMoveChannel(target, direction)) return;
    const siblings = channelReorderSiblings(target);
    const index = siblings.findIndex((item) => entityKey(item) === entityKey(target));
    const neighbor = siblings[index + direction];
    if (!neighbor) return;
    const previous = ordinaryGuildChannels(guild.channels ?? []);
    const next = moveChannel(
      previous,
      entityKey(target),
      entityKey(neighbor),
      direction < 0 ? 'before' : 'after'
    );
    const label = target.type === 4 ? 'Category' : 'Channel';
    const destination = index + direction + 1;
    closeChannelMenu(true);
    await persistChannelOrder(
      previous,
      next,
      entityKey(target),
      `${label} “${target.name}” moved ${direction < 0 ? 'up' : 'down'} to position ${destination}.`
    );
  }

  function channelOrderChanged(previous: Channel[], next: Channel[]): boolean {
    return (
      previous.length !== next.length ||
      next.some(
        (item, index) =>
          entityKey(item) !== entityKey(previous[index]) ||
          item.position !== previous[index]?.position ||
          item.parent_id !== previous[index]?.parent_id ||
          item.parent_domain !== previous[index]?.parent_domain
      )
    );
  }

  async function persistChannelOrder(
    previous: Channel[],
    next: Channel[],
    movedKey: string,
    successMessage: string
  ) {
    if (!guild || reorderingChannels || !channelOrderChanged(previous, next)) return;
    if (!canPersistChannelOrder(previous, next, movedKey)) {
      error = $t('ui_you_do_not_have_permission_to_move_channels_i_a4a7d541');
      channelOrderStatus = 'Channel order was not changed.';
      return;
    }
    const reorderGeneration = ++channelReorderGeneration;
    const routeGeneration = loadGeneration;
    const targetGuild = entityRef(guild);
    const stillCurrent = () =>
      reorderGeneration === channelReorderGeneration &&
      routeGeneration === loadGeneration &&
      guild !== null &&
      entityRef(guild) === targetGuild;
    setCurrentChannels(withCurrentThreads(next));
    reorderingChannels = true;
    error = '';
    channelOrderStatus = 'Saving channel order…';
    try {
      await api<void>(`/guilds/${encodeURIComponent(targetGuild)}/channels`, {
        method: 'PATCH',
        body: JSON.stringify({
          channels: channelPositionRequest(previous, next, movedKey)
        })
      });
      if (!stillCurrent()) return;
      channelOrderStatus = successMessage;
    } catch (caught) {
      if (!stillCurrent()) return;
      setCurrentChannels(withCurrentThreads(previous));
      error = userErrorMessage(
        caught,
        $t('ui_could_not_save_the_channel_order_reload_and_t_08c68d73')
      );
      channelOrderStatus = 'Channel order was not saved. The previous order has been restored.';
    } finally {
      if (reorderGeneration === channelReorderGeneration) reorderingChannels = false;
    }
  }

  function toggleCategory(category: Channel) {
    const key = entityKey(category);
    if (collapsedCategories.has(key)) collapsedCategories.delete(key);
    else collapsedCategories.add(key);
  }

  function unreadFor(targetChannel: {
    id: string;
    origin_domain: string;
  }): ReadStateStatus | undefined {
    return readStates.find(
      (state) =>
        state.channel_id === targetChannel.id &&
        state.channel_domain === targetChannel.origin_domain
    );
  }

  function isCurrentChannel(targetId: string, targetDomain: string): boolean {
    return matchesEntityRef(channelId, { id: targetId, origin_domain: targetDomain }, localDomain);
  }

  function dispatchTargetsCurrentChannel(targetId: string, targetDomain?: string): boolean {
    return targetDomain ? isCurrentChannel(targetId, targetDomain) : channel?.id === targetId;
  }

  async function leaveGuild() {
    if (!guild || !canLeaveGuild || leavingGuild) return;
    const target = guild;
    const question = $t('ui_confirm_leave_guild', { name: target.name });
    const warning = $t('ui_you_will_lose_access_to_this_guild_and_its_ca_7fbdc849');
    if (
      !(await confirmDialog({
        title: 'Leave server',
        message: `${question}\n\n${warning}`,
        confirmLabel: 'Leave server',
        danger: true
      }))
    )
      return;
    if (
      !guild ||
      !canLeaveGuild ||
      leavingGuild ||
      !isCurrentGuild(target.id, target.origin_domain)
    )
      return;

    leavingGuild = true;
    error = '';
    if (guildNameMenu) guildNameMenu.open = false;
    closeMobileNavigation(false);
    try {
      await api(`/guilds/${encodeURIComponent(entityRef(target))}/members/@me`, {
        method: 'DELETE'
      });
      if (isCurrentGuild(target.id, target.origin_domain)) revokeActiveGuildAccess(target);
    } catch (caught) {
      if (isCurrentGuild(target.id, target.origin_domain)) {
        error = userErrorMessage(caught, $t('ui_leave_guild_failed'));
      }
    } finally {
      leavingGuild = false;
    }
  }

  function isCurrentGuild(targetId: string, targetDomain: string): boolean {
    return matchesEntityRef(guildId, { id: targetId, origin_domain: targetDomain }, localDomain);
  }

  async function refreshSelfModeration(targetGuild = guildId) {
    if (!targetGuild) return;
    const request = ++selfModerationRequest;
    const generation = loadGeneration;
    try {
      const status = await api<SelfModerationStatus>(
        `/guilds/${encodeURIComponent(targetGuild)}/members/@me/moderation-status`
      );
      if (request !== selfModerationRequest || generation !== loadGeneration) return;
      selfModeration = status;
      selfModerationWarning = '';
      scheduleSelfModerationExpiry(status);
      scheduleSelfModerationRetry(status);
    } catch (caught) {
      if (request !== selfModerationRequest || generation !== loadGeneration) return;
      // Keep an already-known active status visible while its home instance is
      // unreachable. Normal (not timed-out) users get no noisy channel banner.
      selfModerationWarning = selfModerationGuidance(selfModeration)
        ? userErrorMessage(caught, $t('ui_your_timeout_details_could_not_be_refreshed_s_1a37e999'))
        : '';
      scheduleSelfModerationRetry(selfModeration);
    }
  }

  function scheduleSelfModerationRetry(status: SelfModerationStatus | null) {
    if (selfModerationRetryTimer !== null) {
      window.clearTimeout(selfModerationRetryTimer);
      selfModerationRetryTimer = null;
    }
    if (document.hidden) return;
    const delay = selfModerationRetryDelay(status);
    if (delay === null) return;
    selfModerationRetryTimer = window.setTimeout(() => {
      selfModerationRetryTimer = null;
      void refreshSelfModeration();
    }, delay);
  }

  function scheduleSelfModerationExpiry(status: SelfModerationStatus | null) {
    if (selfModerationExpiryTimer !== null) {
      window.clearTimeout(selfModerationExpiryTimer);
      selfModerationExpiryTimer = null;
    }
    if (!status?.timed_out || status.timeout_indefinite || !status.timeout_until) return;
    const delay = selfModerationExpiryDelay(status);
    if (delay === null) return;
    if (delay <= 0) {
      scheduleSelfModerationRetry(null);
      selfModeration = null;
      return;
    }
    const timerDelay = selfModerationTimerDelay(status);
    if (timerDelay === null) return;
    selfModerationExpiryTimer = window.setTimeout(() => {
      selfModerationExpiryTimer = null;
      // Browsers clamp timers to roughly 24.85 days. A longer timeout must
      // remain visible and be scheduled again instead of clearing early.
      const remaining = selfModerationExpiryDelay(selfModeration);
      if (remaining !== null && remaining > 0) {
        scheduleSelfModerationExpiry(selfModeration);
        return;
      }
      scheduleSelfModerationRetry(null);
      selfModeration = null;
      void refreshSelfModeration();
    }, timerDelay);
  }

  function presenceFor(user: UserSummary) {
    return entities.presenceFor(user);
  }

  function myPresencePreference(): 'online' | 'idle' | 'dnd' | 'invisible' {
    return presenceControl.state?.effective_status ?? 'online';
  }

  function toggleMemberRoster() {
    memberRosterOpen = !memberRosterOpen;
    try {
      localStorage.setItem('kaede.member-roster.visible', String(memberRosterOpen));
    } catch {
      // The roster can still be toggled for this page when storage is unavailable.
    }
  }

  function memberFor(userId: string, userDomain: string) {
    return members.find(
      (member) => member.user.id === userId && member.user.origin_domain === userDomain
    );
  }

  function roleRank(role: Role): [number, bigint] {
    return [role.position, -BigInt(role.id)];
  }

  function compareRoleRank(left: Role, right: Role): number {
    const [leftPosition, leftId] = roleRank(left);
    const [rightPosition, rightId] = roleRank(right);
    return leftPosition - rightPosition || (leftId < rightId ? -1 : leftId > rightId ? 1 : 0);
  }

  function highestRoleFor(member: GuildMemberSummary | undefined): Role | undefined {
    if (!guild || !member) return undefined;
    const assigned = (guild.roles ?? []).filter(
      (role) => role.id === guild?.id || member.role_ids.includes(role.id)
    );
    return assigned.sort(compareRoleRank).at(-1);
  }

  function actorOutranks(user: UserSummary): boolean {
    return guildMemberOutranks(guild, currentUser, user, members);
  }

  function manageableRolesFor(user: UserSummary): Role[] {
    if (!guild || !currentUser || !canManageRoles) return [];
    const actorMember = memberFor(currentUser.id, currentUser.origin_domain);
    const editingSelf = entityKey(user) === entityKey(currentUser);
    if (!editingSelf && !actorOutranks(user)) return [];
    const actorIsOwner =
      currentUser.id === guild.owner_id &&
      currentUser.origin_domain === (guild.owner_domain ?? guild.origin_domain);
    const actorHighest =
      highestRoleFor(actorMember) ??
      (guild.roles ?? []).find((role) => role.id === guild?.actor_highest_role_id);
    return (guild.roles ?? [])
      .filter(
        (role) =>
          role.id !== guild?.id &&
          (actorIsOwner || Boolean(actorHighest && compareRoleRank(actorHighest, role) > 0))
      )
      .sort((left, right) => compareRoleRank(right, left));
  }

  async function changeMemberRole(user: UserSummary, role: Role, enabled: boolean) {
    if (
      !guild ||
      !manageableRolesFor(user).some((candidate) => entityKey(candidate) === entityKey(role))
    ) {
      return;
    }
    const guildRef = encodeURIComponent(entityRef(guild));
    const memberRef = encodeURIComponent(entityRef(user));
    const roleRef = encodeURIComponent(entityRef(role));
    await api(`/guilds/${guildRef}/members/${memberRef}/roles/${roleRef}`, {
      method: enabled ? 'PUT' : 'DELETE'
    });
    setMembers(
      members.map((member) =>
        entityKey(member.user) === entityKey(user)
          ? {
              ...member,
              role_ids: enabled
                ? [...new Set([...member.role_ids, role.id])]
                : member.role_ids.filter((id) => id !== role.id)
            }
          : member
      )
    );
  }

  function occupantsFor(target: Channel): VoiceOccupant[] {
    return voiceOccupancy[entityKey(target)] ?? [];
  }

  function canMoveVoiceMember(user: UserSummary, source: Channel): boolean {
    return Boolean(
      guild && channelHasPermission(source, Permission.MOVE_MEMBERS) && actorOutranks(user)
    );
  }

  function canMoveVoiceMemberTo(
    user: UserSummary,
    source: Channel,
    target: Channel | null
  ): target is Channel {
    return Boolean(
      target &&
      isVoiceLikeChannel(target) &&
      entityKey(target) !== entityKey(source) &&
      canMoveVoiceMember(user, source) &&
      channelHasPermission(target, Permission.MOVE_MEMBERS)
    );
  }

  function voiceMemberDragStart(
    event: DragEvent,
    occupant: VoiceOccupant,
    user: UserSummary,
    source: Channel
  ) {
    event.stopPropagation();
    if (!canMoveVoiceMember(user, source) || voiceModerationBusy) {
      event.preventDefault();
      return;
    }
    closeChannelMenu(false);
    closeVoiceMemberMenu();
    draggedVoiceMember = { occupant, user, source };
    event.dataTransfer?.setData('application/x-kaede-voice-member', occupant.identity);
    if (event.dataTransfer) event.dataTransfer.effectAllowed = 'move';
  }

  function voiceMemberDragEnd() {
    draggedVoiceMember = null;
    voiceDropChannelKey = null;
  }

  function voiceChannelDragOver(event: DragEvent, target: Channel | null) {
    const dragged = draggedVoiceMember;
    if (!dragged || !canMoveVoiceMemberTo(dragged.user, dragged.source, target)) return;
    event.preventDefault();
    event.stopPropagation();
    if (event.dataTransfer) event.dataTransfer.dropEffect = 'move';
    voiceDropChannelKey = entityKey(target);
  }

  async function voiceChannelDrop(event: DragEvent, target: Channel | null) {
    const dragged = draggedVoiceMember;
    if (!dragged || !guild || !canMoveVoiceMemberTo(dragged.user, dragged.source, target)) {
      voiceMemberDragEnd();
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    voiceMemberDragEnd();
    voiceModerationBusy = true;
    error = '';
    try {
      await api(
        `/guilds/${encodeURIComponent(entityRef(guild))}/members/${encodeURIComponent(entityRef(dragged.user))}/voice/move`,
        {
          method: 'POST',
          body: JSON.stringify({ channel_id: entityRef(target) })
        }
      );
      const withoutMember = applyVoiceStateUpdate(voiceOccupancy, guild.channels ?? [], {
        user_id: dragged.user.id,
        user_domain: dragged.user.origin_domain,
        channel_id: dragged.source.id,
        channel_domain: dragged.source.origin_domain,
        connected: false
      });
      voiceOccupancy = applyVoiceStateUpdate(withoutMember, guild.channels ?? [], {
        user_id: dragged.user.id,
        user_domain: dragged.user.origin_domain,
        channel_id: target.id,
        channel_domain: target.origin_domain,
        connected: true,
        state: { ...dragged.occupant, channel_id: target.id }
      });
      voiceOccupancyVersion += 1;
    } catch (caught) {
      error = userErrorMessage(
        caught,
        $t('ui_could_not_move_this_voice_member_try_again_1eebfd00')
      );
    } finally {
      voiceModerationBusy = false;
    }
  }

  function openVoiceMemberMenu(
    event: MouseEvent,
    occupant: VoiceOccupant,
    user: UserSummary,
    source: Channel
  ) {
    event.preventDefault();
    event.stopPropagation();
    dismissFloatingLayers();
    closeChannelMenu(false);
    profile = null;
    voiceMemberMenu = { occupant, user, source, x: event.clientX, y: event.clientY };
    void tick().then(() => {
      if (voiceMemberMenu && voiceMemberMenuElement) {
        placeContextMenu(voiceMemberMenuElement, voiceMemberMenu.x, voiceMemberMenu.y);
        voiceMemberMenuElement.querySelector<HTMLElement>('[role="menuitem"]')?.focus();
      }
    });
  }

  function closeVoiceMemberMenu() {
    voiceMemberMenu = null;
  }

  function viewVoiceMemberProfile(menu: NonNullable<typeof voiceMemberMenu>) {
    const anchor = voiceMemberMenuElement;
    const bounds = anchor?.getBoundingClientRect();
    closeVoiceMemberMenu();
    profile = {
      user: menu.user,
      x: bounds?.right ?? window.innerWidth / 2,
      y: bounds?.top ?? window.innerHeight / 2
    };
  }

  async function disconnectVoiceMember(menu: NonNullable<typeof voiceMemberMenu>) {
    if (!guild || !canMoveVoiceMember(menu.user, menu.source) || voiceModerationBusy) return;
    closeVoiceMemberMenu();
    voiceModerationBusy = true;
    error = '';
    try {
      await api(
        `/guilds/${encodeURIComponent(entityRef(guild))}/members/${encodeURIComponent(entityRef(menu.user))}/voice`,
        { method: 'DELETE' }
      );
      voiceOccupancy = applyVoiceStateUpdate(voiceOccupancy, guild.channels ?? [], {
        user_id: menu.user.id,
        user_domain: menu.user.origin_domain,
        channel_id: menu.source.id,
        channel_domain: menu.source.origin_domain,
        connected: false
      });
      voiceOccupancyVersion += 1;
    } catch (caught) {
      error = userErrorMessage(
        caught,
        $t('ui_could_not_disconnect_this_voice_member_try_ag_fd851f2e')
      );
    } finally {
      voiceModerationBusy = false;
    }
  }

  function openProfile(user: UserSummary, event: MouseEvent) {
    event.preventDefault();
    event.stopPropagation();
    dismissFloatingLayers();
    const target = event.currentTarget as HTMLElement | null;
    const bounds = target?.getBoundingClientRect();
    profile = {
      user,
      x: event.clientX || (bounds?.right ?? window.innerWidth / 2),
      y: event.clientY || (bounds?.top ?? window.innerHeight / 2)
    };
  }

  function openMessageProfile(message: Message, event: MouseEvent) {
    if (message.author) openProfile(message.author, event);
  }

  function moderationActionsFor(user: UserSummary) {
    return guildModerationActions(guild, currentUser, user, members);
  }

  function requestModeration(user: UserSummary, action: 'kick' | 'timeout' | 'ban') {
    if (!moderationActionsFor(user).some((candidate) => candidate.id === action)) return;
    dismissFloatingLayers();
    moderationReason = '';
    moderationDuration = action === 'timeout' ? '86400' : 'permanent';
    moderationError = '';
    moderationDialog = { user, action };
  }

  function closeModerationDialog() {
    moderationGeneration += 1;
    moderationController?.abort();
    moderationController = null;
    moderationBusy = false;
    moderationDialog = null;
    moderationError = '';
  }

  function cancelModerationDialog(event: Event) {
    event.preventDefault();
    event.stopPropagation();
    closeModerationDialog();
  }

  function moderationDialogKeydown(event: KeyboardEvent) {
    if (event.key !== 'Escape') return;
    event.preventDefault();
    event.stopPropagation();
    closeModerationDialog();
  }

  async function confirmModeration() {
    if (!guild || !moderationDialog || moderationBusy) return;
    const request = moderationDialog;
    const requestGeneration = ++moderationGeneration;
    const controller = new AbortController();
    moderationController = controller;
    moderationBusy = true;
    moderationError = '';
    const headers = moderationReason.trim()
      ? { 'X-Audit-Log-Reason': moderationReason.trim() }
      : undefined;
    const guildRef = encodeURIComponent(entityRef(guild));
    const userRef = encodeURIComponent(entityRef(request.user));
    try {
      if (request.action === 'kick') {
        await api(`/guilds/${guildRef}/members/${userRef}`, {
          method: 'DELETE',
          headers,
          signal: controller.signal
        });
        if (requestGeneration !== moderationGeneration) return;
        moderationDialog = null;
        setMembers(members.filter((member) => entityKey(member.user) !== entityKey(request.user)));
      } else if (request.action === 'ban') {
        const expiresAt =
          moderationDuration === 'permanent'
            ? null
            : new Date(Date.now() + Number(moderationDuration) * 1000).toISOString();
        await api(`/guilds/${guildRef}/bans/${userRef}`, {
          method: 'PUT',
          headers,
          signal: controller.signal,
          body: JSON.stringify({
            reason: moderationReason.trim() || null,
            expires_at: expiresAt,
            delete_message_seconds: 0
          })
        });
        if (requestGeneration !== moderationGeneration) return;
        moderationDialog = null;
        setMembers(members.filter((member) => entityKey(member.user) !== entityKey(request.user)));
      } else {
        const indefinite = moderationDuration === 'permanent';
        const updated = await api<GuildMemberSummary>(`/guilds/${guildRef}/members/${userRef}`, {
          method: 'PATCH',
          headers,
          signal: controller.signal,
          body: JSON.stringify({
            timeout_until: indefinite
              ? null
              : new Date(Date.now() + Number(moderationDuration) * 1000).toISOString(),
            timeout_indefinite: indefinite
          })
        });
        if (requestGeneration !== moderationGeneration) return;
        moderationDialog = null;
        setMembers(
          members.map((member) =>
            entityKey(member.user) === entityKey(updated.user) ? updated : member
          )
        );
      }
    } catch (caught) {
      if (requestGeneration !== moderationGeneration || controller.signal.aborted) return;
      moderationError = userErrorMessage(
        caught,
        $t('ui_the_moderation_action_could_not_be_applied_tr_f65acfb2')
      );
    } finally {
      if (requestGeneration === moderationGeneration) {
        moderationController = null;
        moderationBusy = false;
      }
    }
  }

  async function openHandleProfile(event: Event) {
    const detail = (event as CustomEvent<{ handle?: string; reference?: string }>).detail;
    const handle = detail?.handle;
    if (detail?.reference) {
      const reference = detail.reference.includes('@')
        ? detail.reference
        : `${detail.reference}@${localDomain}`;
      const knownUser = entities.users.get(reference);
      if (knownUser) {
        profile = { user: knownUser, x: window.innerWidth / 2, y: window.innerHeight / 2 };
        return;
      }
    }
    if (!handle) return;
    try {
      const user = await api<UserSummary>(`/users/lookup?handle=${encodeURIComponent(handle)}`);
      profile = { user, x: window.innerWidth / 2, y: window.innerHeight / 2 };
    } catch (caught) {
      error = userErrorMessage(caught, $t('ui_could_not_load_that_profile_try_again_829ce57b'));
    }
  }

  async function loadVoiceOccupancy(channels: Channel[], generation: number) {
    const voiceChannels = channels.filter(isVoiceLikeChannel);
    if (voiceChannels.length === 0) return;
    const sequence = ++voiceRefreshSequence;
    const version = voiceOccupancyVersion;
    voiceOccupancyLoading = {
      ...voiceOccupancyLoading,
      ...Object.fromEntries(voiceChannels.map((item) => [entityKey(item), true]))
    };
    const snapshots = await Promise.all(
      voiceChannels.map(async (item) => {
        const key = entityKey(item);
        try {
          const snapshot = await api<{ participants: VoiceOccupant[] }>(
            `/channels/${encodeURIComponent(entityRef(item))}/voice/occupancy`
          );
          return { key, participants: snapshot.participants, error: '' };
        } catch (caught) {
          return {
            key,
            participants: null,
            error: userErrorMessage(
              caught,
              $t('ui_could_not_refresh_this_voice_roster_check_you_4a0decb6')
            )
          };
        }
      })
    );
    if (generation !== loadGeneration || sequence !== voiceRefreshSequence) return;
    if (version !== voiceOccupancyVersion) {
      const nextLoading = { ...voiceOccupancyLoading };
      for (const item of voiceChannels) nextLoading[entityKey(item)] = false;
      voiceOccupancyLoading = nextLoading;
      return;
    }
    const nextOccupancy = { ...voiceOccupancy };
    const nextErrors = { ...voiceOccupancyErrors };
    const nextLoading = { ...voiceOccupancyLoading };
    for (const snapshot of snapshots) {
      nextLoading[snapshot.key] = false;
      if (snapshot.participants) {
        nextOccupancy[snapshot.key] = snapshot.participants;
        delete nextErrors[snapshot.key];
      } else {
        nextErrors[snapshot.key] = snapshot.error;
      }
    }
    voiceOccupancy = nextOccupancy;
    voiceOccupancyErrors = nextErrors;
    voiceOccupancyLoading = nextLoading;
    voiceOccupancyVersion += 1;
  }

  function refreshVoiceOccupancy() {
    if (document.visibilityState !== 'visible' || !guild) return;
    // An apparently empty channel may have missed its join event.
    void loadVoiceOccupancy(guild.channels ?? [], loadGeneration);
  }

  function reconcileReactionMutation(eventName: ReactionDispatchName, payload: unknown) {
    const update = reactionUpdateFromDispatch(eventName, payload);
    if (!update) return;
    const patch = (message: Message) =>
      applyReactionDispatch(message, eventName, payload, currentUser);
    // The gateway updates the shared message list. Only patch separate copies here.
    pinnedMessages = pinnedMessages.map(patch);
    if (channel?.starter_message && entityKey(channel.starter_message) === entityKey(update)) {
      rememberThread({ ...channel, starter_message: patch(channel.starter_message) });
    }
    const updatedChannelId = update.channel_id ?? channel?.id;
    const updatedChannelDomain = update.channel_domain ?? channel?.origin_domain;
    if (updatedChannelId && updatedChannelDomain) {
      scheduleForumRefreshForChannel(updatedChannelId, updatedChannelDomain);
    }
  }

  function reconcilePollVote(eventName: PollVoteDispatchName, payload: unknown) {
    const update = pollVoteUpdateFromDispatch(payload);
    if (!update) return;
    const patch = (message: Message) =>
      applyPollVoteDispatch(message, eventName, payload, currentUser);
    // The gateway updates the shared message list. Only patch separate copies here.
    pinnedMessages = pinnedMessages.map(patch);
    if (
      channel?.starter_message &&
      entityKey(channel.starter_message) ===
        entityKey({ id: update.message_id, origin_domain: update.message_domain })
    ) {
      rememberThread({ ...channel, starter_message: patch(channel.starter_message) });
    }
    scheduleForumRefreshForChannel(update.channel_id, update.channel_domain);
  }

  const editVersions = new SvelteMap<string, symbol>();
  async function refreshRemoteEdit(update: Message) {
    if (!isCurrentChannel(update.channel_id, update.channel_domain)) return;
    const key = entityKey(update);
    if (!editVersions.has(key) && !messages.some((item) => entityKey(item) === key)) return;
    const version = Symbol();
    editVersions.set(key, version);
    setMessages(messages.filter((item) => entityKey(item) !== key));
    try {
      const rows = await api<Message[]>(
        `/channels/${encodeURIComponent(channelId)}/messages?around=${encodeURIComponent(entityRef(update))}&limit=1`
      );
      const fresh = rows.find((item) => entityKey(item) === key);
      if (editVersions.get(key) === version && fresh?.history_transient && !fresh.deleted_at)
        reconcile(fresh);
    } catch {
      if (editVersions.get(key) === version) error = historyUnavailable;
    } finally {
      if (editVersions.get(key) === version) editVersions.delete(key);
    }
  }

  let refreshCheckpoint = $state(false);
  let checkpointRetry = $state<number | null>(null);
  let missedCheckpoint = $state(false);

  $effect(() => {
    if (checkpointRetry === null || !timelineAtBottom || !channelReady || jumpingHistory) return;
    const timer = window.setTimeout(() => {
      checkpointRetry = null;
      refreshCheckpoint = true;
    }, checkpointRetry);
    return () => window.clearTimeout(timer);
  });

  $effect(() => {
    if (!refreshCheckpoint || !channelReady || jumpingHistory || loadingEarlier || loadingLater)
      return;
    refreshCheckpoint = false;
    if ((hasLater && !missedCheckpoint) || (!timelineAtBottom && messages.length)) {
      hasLater = true;
      return;
    }
    hasLater = true;
    untrack(() => void loadLater(true));
  });

  // Starter edits and removals must reach visible cards even when a feed
  // refresh is waiting for the reader to return to the top.
  function loadedThread(id: string, domain: string) {
    // A regular thread can reference a starter from its parent channel.
    if (!forumPosts.length || isCurrentChannel(id, domain)) return channel;
    return forumPosts.find((post) => post.id === id && post.origin_domain === domain);
  }

  function applyDispatch(dispatch: Dispatch, decryptedUpdate = false) {
    if (dispatch.t === 'MESSAGE_DELETE') editVersions.delete(entityKey(dispatch.d as Message));
    if (dispatch.t === 'MESSAGE_CREATE') {
      const message = dispatch.d as Message;
      if (
        message.history_checkpoint &&
        isCurrentChannel(message.channel_id, message.channel_domain)
      ) {
        refreshCheckpoint = true;
        return;
      }
      // Replayed messages can finish decrypting after the safety check completes.
      const speak = contentSafety.ready ? speakTtsMessage : undefined;
      if (isCurrentChannel(message.channel_id, message.channel_domain)) {
        if (message.e2ee && channel && e2eeClient) {
          const targetChannel = channel;
          const targetRef = channelId;
          const generation = loadGeneration;
          void decryptConversationMessages(e2eeClient, targetChannel, [message])
            .then(([decrypted]) => {
              if (generation !== loadGeneration || targetRef !== channelId) return;
              speak?.(decrypted, entityRef(targetChannel));
              if (!hasLater && !jumpingHistory) reconcile(decrypted);
            })
            .catch(() => {
              if (generation !== loadGeneration || targetRef !== channelId) return;
              if (!hasLater && !jumpingHistory) reconcile(message);
            });
        } else {
          speak?.(message, channel ? entityRef(channel) : null);
          if (!hasLater && !jumpingHistory) reconcile(message);
        }
        if (
          document.visibilityState === 'visible' &&
          document.hasFocus() &&
          timelineAtBottom &&
          !hasLater &&
          !jumpingHistory
        )
          void acknowledge(message);
      } else {
        const target = entities.channels.values.find(
          (candidate) =>
            candidate.id === message.channel_id &&
            candidate.origin_domain === message.channel_domain
        );
        if (message.e2ee && target?.encryption_mode === 'e2ee' && e2eeClient) {
          void decryptConversationMessages(e2eeClient, target, [message])
            .then(([decrypted]) => speak?.(decrypted, channel ? entityRef(channel) : null))
            .catch(() => undefined);
        } else if (!message.e2ee) {
          speak?.(message, channel ? entityRef(channel) : null);
        }
        setReadStates(
          applyIncomingMessage(
            readStates,
            message,
            currentUser,
            target ?? null,
            guildMentionOptionsForChannel(
              target ?? null,
              currentUser,
              currentUser
                ? memberFor(currentUser.id, currentUser.origin_domain)?.role_ids
                : undefined
            )
          )
        );
      }
    } else if (dispatch.t === 'MESSAGE_REACTION_ADD' || dispatch.t === 'MESSAGE_REACTION_REMOVE') {
      reconcileReactionMutation(dispatch.t, dispatch.d);
    } else if (
      dispatch.t === 'MESSAGE_POLL_VOTE_ADD' ||
      dispatch.t === 'MESSAGE_POLL_VOTE_REMOVE'
    ) {
      reconcilePollVote(dispatch.t, dispatch.d);
    } else if (
      dispatch.t === 'MESSAGE_REACTION_REMOVE_ALL' ||
      dispatch.t === 'MESSAGE_REACTION_REMOVE_EMOJI'
    ) {
      const update = dispatch.d as ReactionClearUpdate;
      reconcileClearedReactions(update, reactionClearEmoji(update));
      scheduleForumRefreshForChannel(update.channel_id, update.channel_domain);
    } else if (dispatch.t === 'CHANNEL_PINS_UPDATE') {
      const update = dispatch.d as ChannelPinsUpdate;
      if (
        channel &&
        update.channel_id === channel.id &&
        update.channel_domain === channel.origin_domain
      ) {
        setMessages(reconcileChannelPinsUpdate(messages, update));
        pinnedMessages = reconcileChannelPinsUpdate(pinnedMessages, update).filter(
          (message) => message.pinned !== false
        );
        if (pinsOpen) void loadPins();
      }
    } else if (dispatch.t === 'MESSAGE_UPDATE') {
      const update = dispatch.d as Message;
      if (update.history_checkpoint) {
        void refreshRemoteEdit(update);
        return;
      }
      if ('reaction' in update) {
        reconcileReactionMutation('MESSAGE_UPDATE', dispatch.d);
        return;
      }
      if (update.e2ee && channel && e2eeClient && !decryptedUpdate) {
        const generation = loadGeneration;
        const targetRef = channelId;
        void decryptConversationMessages(e2eeClient, channel, [update])
          .then(([decrypted]) => {
            if (generation === loadGeneration && targetRef === channelId)
              applyDispatch({ ...dispatch, d: decrypted }, true);
          })
          .catch(() => undefined);
        return;
      }
      setMessages(messages.map((item) => mergeMessageUpdate(item, update, decryptedUpdate)));
      pinnedMessages = pinnedMessages.map((item) =>
        mergeMessageUpdate(item, update, decryptedUpdate)
      );
      const thread = loadedThread(update.channel_id, update.channel_domain);
      if (thread?.starter_message && entityKey(thread.starter_message) === entityKey(update)) {
        rememberThread({
          ...thread,
          starter_message: mergeMessageUpdate(thread.starter_message, update, decryptedUpdate)
        });
      }
      scheduleForumRefreshForChannel(update.channel_id, update.channel_domain);
    } else if (dispatch.t === 'ATTACHMENT_UPDATE') {
      const update = dispatch.d as {
        message_id: string;
        message_domain: string;
        channel_id: string;
        channel_domain: string;
        attachment: Attachment;
      };
      setMessages(
        messages.map((item) =>
          item.id === update.message_id && item.origin_domain === update.message_domain
            ? {
                ...item,
                attachments: item.attachments?.map((attachment) =>
                  attachment.id === update.attachment.id &&
                  attachment.origin_domain === update.attachment.origin_domain
                    ? update.attachment
                    : attachment
                )
              }
            : item
        )
      );
      const thread = loadedThread(update.channel_id, update.channel_domain);
      if (
        thread?.starter_message &&
        thread.starter_message.id === update.message_id &&
        thread.starter_message.origin_domain === update.message_domain
      ) {
        rememberThread({
          ...thread,
          starter_message: {
            ...thread.starter_message,
            attachments: thread.starter_message.attachments?.map((attachment) =>
              attachment.id === update.attachment.id &&
              attachment.origin_domain === update.attachment.origin_domain
                ? update.attachment
                : attachment
            )
          }
        });
      }
      scheduleForumRefreshForChannel(update.channel_id, update.channel_domain);
    } else if (dispatch.t === 'MESSAGE_DELETE') {
      const deleted = dispatch.d as {
        id: string;
        origin_domain: string;
        channel_id: string;
        channel_domain: string;
      };
      if (isCurrentChannel(deleted.channel_id, deleted.channel_domain)) {
        const deletedAt = new Date().toISOString();
        setMessages(
          messages.map((item) =>
            item.id === deleted.id && item.origin_domain === deleted.origin_domain
              ? tombstoneMessage(item, deletedAt)
              : item
          )
        );
        pinnedMessages = pinnedMessages.filter(
          (item) => item.id !== deleted.id || item.origin_domain !== deleted.origin_domain
        );
      }
      const thread = loadedThread(deleted.channel_id, deleted.channel_domain);
      if (thread?.starter_message && entityKey(thread.starter_message) === entityKey(deleted)) {
        rememberThread({
          ...thread,
          starter_message: {
            ...tombstoneMessage(thread.starter_message),
            content_unavailable: true
          }
        });
      }
      scheduleForumRefreshForChannel(deleted.channel_id, deleted.channel_domain);
    } else if (dispatch.t === 'MESSAGE_DELETE_BULK') {
      const update = dispatch.d as MessageBulkDeleteUpdate;
      if (typeof update.channel_id !== 'string' || typeof update.channel_domain !== 'string')
        return;
      const deleted = bulkDeletedMessageKeys(update);
      const deletedAt = new Date().toISOString();
      if (
        channel &&
        update.channel_id === channel.id &&
        update.channel_domain === channel.origin_domain
      ) {
        for (const key of deleted) editVersions.delete(key);
        setMessages(applyBulkMessageDelete(messages, update, deletedAt));
        pinnedMessages = pinnedMessages.filter((item) => !deleted.has(entityKey(item)));
      }
      const thread = loadedThread(update.channel_id, update.channel_domain);
      if (thread?.starter_message && deleted.has(entityKey(thread.starter_message))) {
        rememberThread({
          ...thread,
          starter_message: {
            ...tombstoneMessage(thread.starter_message, deletedAt),
            content_unavailable: true
          }
        });
      }
      scheduleForumRefreshForChannel(update.channel_id, update.channel_domain);
    } else if (dispatch.t === 'MESSAGE_SEND_REJECTED') {
      const rejected = dispatch.d as {
        channel_id: string;
        channel_domain: string;
        client_nonce: string;
        code: string;
        reason?: string | null;
        timeout_until?: string | null;
        timeout_indefinite?: boolean;
      };
      if (isCurrentChannel(rejected.channel_id, rejected.channel_domain)) {
        const failure = messageDeliveryFailure(rejected);
        setMessages(
          messages.map((item) =>
            item.client_nonce === rejected.client_nonce
              ? {
                  ...item,
                  queued: false,
                  pending: false,
                  failed: true,
                  failure_reason: failure.reason,
                  retryable: failure.retryable
                }
              : item
          )
        );
        error =
          failure.reason ??
          apiErrorMessage(rejected.code || 'REQUEST_FAILED', 400, {
            message: rejected.reason
          });
      }
    } else if (dispatch.t === 'THREAD_CREATE') {
      try {
        const created = parseCreatedThread(dispatch.d);
        rememberThread(
          created.starter_message
            ? { ...created.channel, starter_message: created.starter_message }
            : created.channel
        );
        scheduleForumRefreshForThread(created.channel);
      } catch {
        // Ignore a malformed projection; the next guild/channel snapshot repairs it.
      }
    } else if (dispatch.t === 'THREAD_UPDATE') {
      const updated = dispatch.d as Channel;
      if (updated.id && updated.origin_domain && isThreadChannel(updated)) {
        rememberThread(updated);
        scheduleForumRefreshForThread(updated);
      }
    } else if (dispatch.t === 'THREAD_DELETE') {
      const deleted = dispatch.d as {
        id: string;
        origin_domain: string;
        parent_id?: string;
        parent_domain?: string;
      };
      const deletedKey = entityKey(deleted);
      scheduleForumRefreshForThread(deleted);
      forumPosts = forumPosts.filter((item) => entityKey(item) !== deletedKey);
      threadDirectoryActive = threadDirectoryActive.filter(
        (item) => entityKey(item) !== deletedKey
      );
      threadDirectoryArchived = threadDirectoryArchived.filter(
        (item) => entityKey(item) !== deletedKey
      );
      if (messages.some((item) => item.thread && entityKey(item.thread) === deletedKey)) {
        setMessages(
          messages.map((item) => {
            if (!item.thread || entityKey(item.thread) !== deletedKey) return item;
            return {
              ...item,
              flags: item.message_type === 18 ? item.flags : item.flags & ~(1 << 5),
              thread: null
            };
          })
        );
      }
      if (guild) {
        setCurrentChannels((guild.channels ?? []).filter((item) => entityKey(item) !== deletedKey));
        if (channel && entityKey(channel) === deletedKey) {
          const destination = (guild.channels ?? []).find(
            (item) => item.id === deleted.parent_id && item.origin_domain === deleted.parent_domain
          );
          if (destination) window.location.assign(guildChannelPath(guild, destination));
        }
      }
    } else if (dispatch.t === 'THREAD_LIST_SYNC') {
      const update = dispatch.d as { threads?: Channel[]; members?: ThreadMember[] };
      const syncedMembers = update.members ?? [];
      const syncedThreads = (update.threads ?? []).map((thread) => {
        const member = syncedMembers.find(
          (item) =>
            item.id === thread.id &&
            (!item.thread_domain || item.thread_domain === thread.origin_domain)
        );
        return { ...thread, member: member ?? null };
      });
      rememberThreads(syncedThreads);
      scheduleForumRefreshForThread(...syncedThreads);
      // A parent-scoped sync describes only our own memberships. Keep the
      // rest of the open thread's roster.
      const current = syncedThreads.find((thread) =>
        matchesEntityRef(channelId, thread, localDomain)
      );
      if (current && currentUser) {
        threadMembers = threadMembers.filter((member) => !isOwnThreadMember(member));
        if (current.member) threadMembers.push(current.member);
      }
    } else if (dispatch.t === 'THREAD_MEMBER_UPDATE') {
      const member = dispatch.d as ThreadMember & { thread_domain?: string };
      if (
        channel &&
        isThreadChannel(channel) &&
        member.id === channel.id &&
        (!member.thread_domain || member.thread_domain === channel.origin_domain)
      ) {
        const memberRef = `${member.user_id}@${member.user_domain}`;
        threadMembers = [
          ...threadMembers.filter((item) => `${item.user_id}@${item.user_domain}` !== memberRef),
          member
        ];
        if (
          currentUser &&
          member.user_id === currentUser.id &&
          member.user_domain === currentUser.origin_domain
        ) {
          rememberThread({ ...channel, member });
        }
      }
    } else if (dispatch.t === 'THREAD_MEMBERS_UPDATE') {
      const update = dispatch.d as {
        id: string;
        thread_domain?: string;
        member_count?: number;
        removed_member_ids?: string[];
        removed_member_refs?: Array<{ id: string; origin_domain: string }>;
      };
      const threadDomain = update.thread_domain ?? guild?.origin_domain ?? localDomain;
      const target = (guild?.channels ?? []).find(
        (item) => item.id === update.id && item.origin_domain === threadDomain
      );
      if (target && isThreadChannel(target)) {
        const removesCurrentUser = threadMembersUpdateRemovesUser(update, currentUser);
        const targetIsCurrent = channel ? entityKey(channel) === entityKey(target) : false;
        if (removesCurrentUser && target.type === 12) {
          if (targetIsCurrent) {
            setMessages([]);
            threadMembers = [];
          }
          forumPosts = forumPosts.filter((item) => entityKey(item) !== entityKey(target));
          threadDirectoryActive = threadDirectoryActive.filter(
            (item) => entityKey(item) !== entityKey(target)
          );
          threadDirectoryArchived = threadDirectoryArchived.filter(
            (item) => entityKey(item) !== entityKey(target)
          );
          entities.channels.remove(entityKey(target));
          if (guild) {
            setCurrentChannels(
              (guild.channels ?? []).filter((item) => entityKey(item) !== entityKey(target))
            );
            if (targetIsCurrent) {
              const destination = (guild.channels ?? []).find(
                (item) =>
                  item.id === target.parent_id && item.origin_domain === target.parent_domain
              );
              window.location.assign(
                destination ? guildChannelPath(guild, destination) : resolve('home')
              );
            }
          }
        } else {
          rememberThread({
            ...target,
            member_count: update.member_count ?? target.member_count,
            member: removesCurrentUser ? null : target.member
          });
          if (targetIsCurrent) {
            if (removesCurrentUser && currentUser) {
              threadMembers = threadMembers.filter((member) => !isOwnThreadMember(member));
            } else {
              void fetchThreadMembers(target).then((members) => {
                if (matchesEntityRef(channelId, target, localDomain)) threadMembers = members;
              });
            }
          }
        }
      }
    } else if (dispatch.t === 'GUILD_EMOJI_CREATE') {
      const emoji = dispatch.d as CustomEmoji;
      availableEmojis = [
        ...availableEmojis.filter((item) => entityKey(item) !== entityKey(emoji)),
        emoji
      ];
    } else if (dispatch.t === 'GUILD_EMOJI_DELETE') {
      const emoji = dispatch.d as CustomEmoji;
      availableEmojis = availableEmojis.filter((item) => entityKey(item) !== entityKey(emoji));
    } else if (dispatch.t === 'GUILD_STICKER_CREATE') {
      const sticker = dispatch.d as GuildSticker;
      availableStickers = [
        ...availableStickers.filter((item) => entityKey(item) !== entityKey(sticker)),
        sticker
      ];
    } else if (dispatch.t === 'GUILD_STICKER_DELETE') {
      const sticker = dispatch.d as GuildSticker;
      availableStickers = availableStickers.filter(
        (item) => entityKey(item) !== entityKey(sticker)
      );
    } else if (dispatch.t === 'GUILD_DELETE') {
      const removed = dispatch.d as { id: string; origin_domain: string };
      availableEmojis = availableEmojis.filter(
        (item) => item.guild_id !== removed.id || item.guild_domain !== removed.origin_domain
      );
      availableStickers = availableStickers.filter(
        (item) => item.guild_id !== removed.id || item.guild_domain !== removed.origin_domain
      );
      if (matchesEntityRef(guildId, removed, localDomain)) revokeActiveGuildAccess(removed);
    } else if (dispatch.t === 'GUILD_MEMBER_UPDATE') {
      const update = dispatch.d as {
        user_id?: string;
        user_domain?: string;
        user?: { id?: string; origin_domain?: string };
      };
      const userId = update.user_id ?? update.user?.id;
      const userDomain = update.user_domain ?? update.user?.origin_domain;
      if (
        currentUser &&
        userId === currentUser.id &&
        (!userDomain || userDomain === currentUser.origin_domain)
      ) {
        void refreshSelfModeration();
      }
    } else if (dispatch.t === 'TYPING_START') {
      const started = dispatch.d as {
        channel_id: string;
        channel_domain?: string;
        user_id: string;
        user_domain?: string;
      };
      const authoredByMe =
        currentUser?.id === started.user_id &&
        (!started.user_domain || currentUser.origin_domain === started.user_domain);
      if (
        !authoredByMe &&
        dispatchTargetsCurrentChannel(started.channel_id, started.channel_domain)
      ) {
        registerTyping(started.user_id, started.user_domain);
      }
    } else if (dispatch.t === 'READ_STATE_UPDATE') {
      const update = dispatch.d as ReadStateDispatch;
      if (
        (update.read_version ?? 0) > visitReadVersion &&
        (update.read_version ?? 0) >=
          (readStates.find(
            (s) => s.channel_id === update.channel_id && s.channel_domain === update.channel_domain
          )?.read_version ?? 0) &&
        update.manual_unread &&
        channel &&
        update.channel_id === channel.id &&
        update.channel_domain === channel.origin_domain
      ) {
        readAcknowledgements.reset();
        manualUnreadPaused = true;
        visitReadRef =
          update.last_message_id && update.last_message_domain
            ? { id: update.last_message_id, origin_domain: update.last_message_domain }
            : null;
        visitUnreadCount = null;
        visitUnreadSince = update.first_unread_at ?? null;
        visitReadVersion = update.read_version ?? 0;
        visitReadInclusive = !visitReadRef;
        if (!visitReadRef && update.unread_message_id && update.unread_message_domain)
          visitReadRef = {
            id: update.unread_message_id,
            origin_domain: update.unread_message_domain
          };
      }
      setReadStates(applyReadStateDispatch(readStates, dispatch.d as ReadStateDispatch));
      if (
        channel &&
        update.channel_id === channel.id &&
        update.channel_domain === channel.origin_domain &&
        !unreadFor(channel)?.unread
      ) {
        manualUnreadPaused = false;
        visitUnreadCount = 0;
      }
    } else if (dispatch.t === 'CHANNEL_CREATE' || dispatch.t === 'CHANNEL_ACCESS_GRANTED') {
      const created = dispatch.d as Channel;
      if (
        guild &&
        created.guild_id === guild.id &&
        created.guild_domain === guild.origin_domain &&
        !(guild.channels ?? []).some((item) => entityKey(item) === entityKey(created))
      ) {
        setCurrentChannels([...(guild.channels ?? []), created]);
      }
    } else if (dispatch.t === 'CHANNEL_UPDATE') {
      const updated = dispatch.d as Channel;
      if (guild && updated.guild_id === guild.id && updated.guild_domain === guild.origin_domain) {
        setCurrentChannels(
          (guild.channels ?? []).map((item) =>
            entityKey(item) === entityKey(updated) ? { ...item, ...updated } : item
          )
        );
      }
    } else if (dispatch.t === 'CHANNEL_PERMISSION_UPDATE') {
      const updated = dispatch.d as {
        channel_id: string;
        channel_domain: string;
        permissions: string;
      };
      const target = guild?.channels?.find(
        (item) => item.id === updated.channel_id && item.origin_domain === updated.channel_domain
      );
      if (target && target.permissions !== updated.permissions) {
        setCurrentChannels(
          (guild?.channels ?? []).map((item) =>
            item === target ? { ...item, permissions: updated.permissions } : item
          )
        );
      }
    } else if (dispatch.t === 'CHANNEL_DELETE' || dispatch.t === 'CHANNEL_ACCESS_REVOKED') {
      const deleted = dispatch.d as {
        id?: string;
        origin_domain?: string;
        channel_id?: string;
        channel_domain?: string;
        guild_id: string;
        guild_domain: string;
      };
      if (guild && deleted.guild_id === guild.id && deleted.guild_domain === guild.origin_domain) {
        const deletedId = deleted.id ?? deleted.channel_id;
        const deletedDomain = deleted.origin_domain ?? deleted.channel_domain;
        const remaining = (guild.channels ?? []).filter(
          (item) => item.id !== deletedId || item.origin_domain !== deletedDomain
        );
        const revokedCurrent = Boolean(
          deletedId &&
          deletedDomain &&
          matchesEntityRef(channelId, { id: deletedId, origin_domain: deletedDomain }, localDomain)
        );
        setCurrentChannels(remaining);
        if (deletedId && deletedDomain) {
          forumPosts = forumPosts.filter(
            (item) => item.id !== deletedId || item.origin_domain !== deletedDomain
          );
          entities.removeChannel({ id: deletedId, origin_domain: deletedDomain });
        }
        if (revokedCurrent) {
          loadedRouteChannel = null;
          pinnedMessages = [];
          pinsOpen = false;
          messageSearchOpen = false;
          channelReady = false;
          readAcknowledgements.reset();
          const next = firstNavigableChannel(remaining);
          window.location.assign(guild && next ? guildChannelPath(guild, next) : resolve('home'));
        }
      }
    } else if (dispatch.t === 'CHANNEL_INFO' || dispatch.t === 'VOICE_CHANNEL_START_TIME_UPDATE') {
      if (channel && isVoiceLikeChannel(channel)) {
        const updated = voiceStartTimeFromDispatch(dispatch.t, dispatch.d, channel);
        if (updated !== undefined) voiceStartedAt = updated;
      }
    } else if (dispatch.t === 'GUILD_UPDATE') {
      const updated = dispatch.d as Guild;
      if (guild && entityKey(updated) === entityKey(guild)) {
        guild = { ...guild, ...updated };
        entities.guilds.upsert(guild);
      }
    } else if (dispatch.t === 'USER_UPDATE') {
      const user = dispatch.d as UserSummary;
      if (user.id && user.origin_domain) {
        entities.applyUserProfile(user);
        const patch = (message: Message): Message =>
          message.author_id === user.id && message.author_domain === user.origin_domain
            ? { ...message, author: { ...(message.author ?? user), ...user } }
            : message;
        pinnedMessages = pinnedMessages.map(patch);
        if (replyingMessage) replyingMessage = patch(replyingMessage);
        if (profile && entityKey(profile.user) === entityKey(user)) {
          profile = { ...profile, user: { ...profile.user, ...user } };
        }
      }
    } else if (dispatch.t === 'GUILD_HISTORY_SYNC_UPDATE') {
      const update = dispatch.d as {
        guild_id: string;
        guild_domain: string;
        status: Guild['history_sync_status'];
        code?: string | null;
        retry_after_ms?: number | null;
        resource?: string | null;
      };
      if (guild && isCurrentGuild(update.guild_id, update.guild_domain)) {
        guild = {
          ...guild,
          history_sync_status: update.status,
          history_sync_error_code: update.status === 'ready' ? null : (update.code ?? null),
          history_sync_retry_after_ms:
            update.status === 'retrying' ? (update.retry_after_ms ?? null) : null,
          history_sync_resource: update.status === 'failed' ? (update.resource ?? null) : null
        };
        entities.guilds.upsert(guild);
      }
    } else if (dispatch.t === 'GUILD_ROLE_CREATE' || dispatch.t === 'GUILD_ROLE_UPDATE') {
      const role = dispatch.d as Role;
      if (guild && role.guild_id === guild.id && role.guild_domain === guild.origin_domain) {
        guild = {
          ...guild,
          roles: [
            ...(guild.roles ?? []).filter((candidate) => entityKey(candidate) !== entityKey(role)),
            role
          ]
        };
      }
    } else if (dispatch.t === 'GUILD_ROLE_DELETE') {
      const role = dispatch.d as {
        id: string;
        origin_domain: string;
        guild_id: string;
        guild_domain: string;
      };
      if (guild && role.guild_id === guild.id && role.guild_domain === guild.origin_domain) {
        guild = {
          ...guild,
          roles: (guild.roles ?? []).filter(
            (candidate) =>
              candidate.id !== role.id || candidate.origin_domain !== role.origin_domain
          )
        };
      }
    } else if (dispatch.t === 'GUILD_MEMBER_LIST_UPDATE') {
      const update = dispatch.d as {
        guild_id: string;
        guild_domain: string;
        ops: { op: string; items: GuildMemberSummary[] }[];
      };
      if (isCurrentGuild(update.guild_id, update.guild_domain))
        setMembers(update.ops.flatMap((operation) => operation.items ?? []));
    } else if (dispatch.t === 'GUILD_MEMBERS_CHUNK') {
      const chunk = dispatch.d as {
        guild_id: string;
        guild_domain: string;
        members: GuildMemberSummary[];
      };
      if (isCurrentGuild(chunk.guild_id, chunk.guild_domain)) setMembers(chunk.members);
    } else if (dispatch.t === 'GUILD_AVAILABILITY_UPDATE') {
      const update = dispatch.d as {
        guild_id: string;
        guild_domain: string;
        available: boolean;
      };
      if (isCurrentGuild(update.guild_id, update.guild_domain) && guild) {
        guild = { ...guild, unavailable: !update.available };
      }
      setGuilds(
        guilds.map((item) =>
          item.id === update.guild_id && item.origin_domain === update.guild_domain
            ? { ...item, unavailable: !update.available }
            : item
        )
      );
    } else if (dispatch.t === 'PRESENCE_UPDATE') {
      const update = dispatch.d as {
        user_id: string;
        user_domain: string;
        status: import('$lib/chat/types').PresenceStatus;
        preference?: 'online' | 'idle' | 'dnd' | 'invisible';
      };
      entities.setPresence(
        { id: update.user_id, origin_domain: update.user_domain },
        update.status
      );
      if (
        update.preference &&
        currentUser?.id === update.user_id &&
        currentUser.origin_domain === update.user_domain
      ) {
        presencePreference = update.preference;
      }
    } else if (dispatch.t === 'VOICE_STATE_UPDATE') {
      voiceOccupancy = applyVoiceStateUpdate(
        voiceOccupancy,
        guild?.channels ?? [],
        dispatch.d as VoiceStateUpdate
      );
      voiceOccupancyVersion += 1;
    } else if (
      dispatch.t === 'STAGE_INSTANCE_CREATE' ||
      dispatch.t === 'STAGE_INSTANCE_UPDATE' ||
      dispatch.t === 'STAGE_INSTANCE_DELETE'
    ) {
      const stage = dispatch.d as {
        channel_id: string;
        channel_domain: string;
        guild_id: string;
        guild_domain: string;
        topic?: string;
        send_start_notification?: boolean;
        notification_id?: string;
      };
      window.dispatchEvent(
        new CustomEvent('kaede:stage-instance', {
          detail: { eventType: dispatch.t, stage }
        })
      );
      if (
        dispatch.t === 'STAGE_INSTANCE_CREATE' &&
        stage.send_start_notification &&
        stage.notification_id &&
        !seenStageNotifications.has(stage.notification_id) &&
        isCurrentGuild(stage.guild_id, stage.guild_domain)
      ) {
        seenStageNotifications.add(stage.notification_id);
        if (seenStageNotifications.size > 256) {
          seenStageNotifications.delete(seenStageNotifications.values().next().value as string);
        }
        const notice = `Stage started${stage.topic ? `: ${stage.topic}` : ''}`;
        commandNotice = notice;
        window.setTimeout(() => {
          if (commandNotice === notice) commandNotice = '';
        }, 8_000);
      }
    } else if (dispatch.t === 'VOICE_TOKEN') {
      const update = dispatch.d as {
        move_session_id?: string;
        channel_id: string;
        channel_domain: string;
        grant: import('$lib/voice/session').VoiceToken;
      };
      if ((update.move_session_id ?? null) === (update.grant.move_session_id ?? null)) {
        window.dispatchEvent(
          new CustomEvent('kaede:voice-token', {
            detail: {
              grant: update.grant,
              channelRef: `${update.channel_id}@${update.channel_domain}`
            }
          })
        );
      }
    }
  }

  function ensureMemberSubscription(targetGuild: string, refresh = false) {
    if (!gateway || !targetGuild) return;
    if (!refresh && subscribedGuildRef === targetGuild) return;
    const now = Date.now();
    if (refresh && subscribedGuildRef === targetGuild && now - lastMemberRefreshAt < 5_000) return;
    subscribedGuildRef = targetGuild;
    lastMemberRefreshAt = now;
    gateway.subscribeMembers(targetGuild);
  }

  async function refreshGifConfiguration() {
    const controller = featureController;
    if (!controller || gifConfigurationLoading) return;
    gifConfigurationLoading = true;
    gifConfigurationError = '';
    try {
      const configuration = await loadAuthConfiguration(controller.signal);
      gifPickerEnabled = configuration.gif_picker_enabled;
      e2eeActivationEnabled = configuration.e2ee_activation_enabled;
    } catch (caught) {
      if (controller.signal.aborted) return;
      gifPickerEnabled = false;
      e2eeActivationEnabled = false;
      gifConfigurationError = userErrorMessage(
        caught,
        $t('ui_could_not_check_whether_gif_search_is_availab_48239bb9')
      );
    } finally {
      if (featureController === controller) gifConfigurationLoading = false;
    }
  }

  onMount(() => {
    const client = authenticatedGateway.client;
    const desktopViewport = window.matchMedia('(min-width: 741px)');
    const viewportChanged = () => {
      if (desktopViewport.matches) closeMobileNavigation(false);
    };
    const dismissChannelMenu = () => closeChannelMenu(false);
    const dismissChannelMenuOnContext = (event: MouseEvent) => {
      if (!channelMenuElement?.contains(event.target as Node)) closeChannelMenu(false);
    };
    const dismissTransientLayers = () => {
      closeChannelMenu(false);
      memberMenu.close();
      profile = null;
      gifPickerOpen = false;
      emojiPickerOpen = false;
    };
    gateway = client;
    featureController = new AbortController();
    void refreshGifConfiguration();
    try {
      memberRosterOpen = localStorage.getItem('kaede.member-roster.visible') !== 'false';
    } catch {
      memberRosterOpen = true;
    }
    const visibilityChanged = () => {
      acknowledgeLatestIfVisible();
      refreshVoiceOccupancy();
      if (document.hidden) {
        if (selfModerationRetryTimer !== null) window.clearTimeout(selfModerationRetryTimer);
        selfModerationRetryTimer = null;
      } else {
        ensureMemberSubscription(guildId, true);
        void refreshSelfModeration();
      }
    };
    const focused = () => {
      refreshVoiceOccupancy();
      ensureMemberSubscription(guildId, true);
      void refreshSelfModeration();
    };
    const voiceRefreshTimer = window.setInterval(refreshVoiceOccupancy, 30_000);
    const sessionReset = () => {
      ensureMemberSubscription(guildId, true);
      recoverCurrentRoute();
    };
    const profileRequest = (event: Event) => void openHandleProfile(event);
    const receive = (event: Event) => {
      const dispatch = (event as CustomEvent<Dispatch>).detail;
      if (dispatchBuffer && dispatch.t !== 'READY' && dispatch.t !== 'RESUMED') {
        dispatchBuffer.push(dispatch);
        return;
      }
      applyDispatch(dispatch);
    };
    document.addEventListener('visibilitychange', visibilityChanged);
    window.addEventListener('focus', focused);
    window.addEventListener('resize', dismissChannelMenu);
    window.addEventListener('scroll', dismissChannelMenu, true);
    window.addEventListener('contextmenu', dismissChannelMenuOnContext, true);
    window.addEventListener('kaede:open-user-profile', profileRequest);
    window.addEventListener(DISMISS_FLOATING_LAYERS_EVENT, dismissTransientLayers);
    desktopViewport.addEventListener('change', viewportChanged);
    viewportChanged();
    client.addEventListener('dispatch', receive);
    client.addEventListener(GATEWAY_SESSION_RESET_EVENT, sessionReset);
    ensureMemberSubscription(guildId);
    return () => {
      featureController?.abort();
      featureController = null;
      readAcknowledgements.reset();
      loadGeneration += 1;
      snapshotGeneration += 1;
      voiceRefreshSequence += 1;
      dispatchBuffer = null;
      document.removeEventListener('visibilitychange', visibilityChanged);
      window.removeEventListener('focus', focused);
      window.clearInterval(voiceRefreshTimer);
      window.removeEventListener('resize', dismissChannelMenu);
      window.removeEventListener('scroll', dismissChannelMenu, true);
      window.removeEventListener('contextmenu', dismissChannelMenuOnContext, true);
      window.removeEventListener('kaede:open-user-profile', profileRequest);
      window.removeEventListener(DISMISS_FLOATING_LAYERS_EVENT, dismissTransientLayers);
      desktopViewport.removeEventListener('change', viewportChanged);
      client.removeEventListener('dispatch', receive);
      client.removeEventListener(GATEWAY_SESSION_RESET_EVENT, sessionReset);
      client.releaseMembers();
      subscribedGuildRef = '';
      lastMemberRefreshAt = 0;
      if (gateway === client) gateway = null;
      resetTyping();
      if (slowmodeTimer) window.clearInterval(slowmodeTimer);
      if (selfModerationExpiryTimer !== null) window.clearTimeout(selfModerationExpiryTimer);
      selfModerationExpiryTimer = null;
      if (selfModerationRetryTimer !== null) window.clearTimeout(selfModerationRetryTimer);
      selfModerationRetryTimer = null;
      resetUploads();
      resetForumUploads();
    };
  });

  function chooseGif(gif: GifResult) {
    if (busy || !channelReady || !channel || !canSendMessages || editingMessage) return;
    gifPickerOpen = false;
    emojiPickerOpen = false;
    void send(pendingMessageSend(gif.url, [], []));
  }

  function chooseEmoji(value: string) {
    if (busy || !channelReady || !channel || !canSendMessages) return;
    const start = composerInput?.selectionStart ?? composerCursor;
    const end = composerInput?.selectionEnd ?? start;
    const next = `${content.slice(0, start)}${value}${content.slice(end)}`;
    content = next;
    composerCursor = start + value.length;
    emojiPickerOpen = false;
    void tick().then(() => {
      composerInput?.focus();
      composerInput?.setSelectionRange(composerCursor, composerCursor);
    });
  }

  function chooseSticker(sticker: StickerOption) {
    if (busy || !channelReady || !channel || !canSendMessages || editingMessage) return;
    emojiPickerOpen = false;
    gifPickerOpen = false;
    void send(
      pendingMessageSend(
        null,
        [],
        [],
        crypto.randomUUID(),
        null,
        [],
        false,
        [sticker.value],
        [stickerItem(sticker)]
      )
    );
  }

  function startSlowmode(milliseconds: number) {
    const deadline = Date.now() + Math.max(1000, milliseconds);
    try {
      localStorage.setItem(
        `kaede.slowmode.${currentUser ? entityRef(currentUser) : 'unknown'}.${channelId}`,
        String(deadline)
      );
    } catch {
      // Slow mode remains accurate in memory when browser storage is unavailable.
    }
    if (slowmodeTimer) window.clearInterval(slowmodeTimer);
    const update = () => {
      slowmodeRemaining = Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
      if (slowmodeRemaining === 0 && slowmodeTimer) {
        window.clearInterval(slowmodeTimer);
        slowmodeTimer = null;
        try {
          localStorage.removeItem(
            `kaede.slowmode.${currentUser ? entityRef(currentUser) : 'unknown'}.${channelId}`
          );
        } catch {
          // Nothing else is required when browser storage is unavailable.
        }
      }
    };
    update();
    slowmodeTimer = window.setInterval(update, 250);
  }

  function restoreSlowmode(targetChannel: string) {
    if (canBypassSlowmode) {
      slowmodeRemaining = 0;
      return;
    }
    try {
      const stored = Number(
        localStorage.getItem(
          `kaede.slowmode.${currentUser ? entityRef(currentUser) : 'unknown'}.${targetChannel}`
        )
      );
      if (Number.isFinite(stored) && stored > Date.now()) startSlowmode(stored - Date.now());
    } catch {
      // An unavailable local store only removes the refresh-time hint.
    }
  }

  $effect(() => {
    const targetGuild = guildId;
    const targetChannel = channelId;
    const targetAround = aroundMessage;
    const targetAccount = draftAccount;
    untrack(() => {
      const routeGeneration = ++loadGeneration;
      const snapshot = ++snapshotGeneration;
      const buffered: Dispatch[] = [];
      dispatchBuffer = buffered;
      // Keep the guild navigation mounted while another channel in it loads.
      if (!guild || !matchesEntityRef(targetGuild, guild, localDomain)) guild = null;
      loadedRouteChannel = null;
      proxyText = '';
      proxyNonce = undefined;
      editVersions.clear();
      refreshCheckpoint = false;
      checkpointRetry = null;
      missedCheckpoint = false;
      selfModeration = null;
      selfModerationWarning = '';
      selfModerationRequest += 1;
      if (selfModerationExpiryTimer !== null) window.clearTimeout(selfModerationExpiryTimer);
      selfModerationExpiryTimer = null;
      if (selfModerationRetryTimer !== null) window.clearTimeout(selfModerationRetryTimer);
      selfModerationRetryTimer = null;
      setMessages([]);
      // Members belong to the guild; channel changes reuse its existing subscription.
      resetUploads();
      resetForumUploads();
      publicPosting.settle(null);
      activeDraftKey = targetAccount ? draftKey(targetAccount, targetChannel) : null;
      activeReadingKey = readingPositionKey(targetAccount, targetChannel);
      initialSavedPosition = targetAround ? null : readReadingPosition(activeReadingKey);
      content = activeDraftKey ? readDraft(activeDraftKey) : '';
      applicationCommands = [];
      selectedApplicationCommand = null;
      nativeThreadComposer = false;
      commandOptionValues = {};
      commandNotice = '';
      publishingMessageRef = null;
      announcementFollowOpen = false;
      composerCursor = 0;
      editingMessage = null;
      composerDraftBeforeEdit = null;
      channelMenu = null;
      channelMenuReturnFocus = null;
      if (slowmodeTimer) window.clearInterval(slowmodeTimer);
      slowmodeTimer = null;
      slowmodeRemaining = 0;
      channelDialogOpen = false;
      channelDialogTarget = null;
      channelDialogReturnFocus = null;
      channelDialogBusy = false;
      channelDeleteGeneration += 1;
      channelDeleteTarget = null;
      channelDeleteBusy = false;
      channelDeleteDialog = null;
      channelDeleteCancel = null;
      channelDeleteReturnFocus = null;
      inviteDialogOpen = false;
      inviteDialogReturnFocus = null;
      draggedChannelKey = null;
      dragOverChannelKey = null;
      channelReorderGeneration += 1;
      reorderingChannels = false;
      channelOrderStatus = '';
      mobileNavigationOpen = false;
      memberMenu.close();
      profile = null;
      moderationGeneration += 1;
      moderationController?.abort();
      moderationController = null;
      moderationDialog = null;
      moderationBusy = false;
      moderationError = '';
      voiceOccupancy = {};
      voiceOccupancyErrors = {};
      voiceOccupancyLoading = {};
      voiceOccupancyVersion += 1;
      voiceRefreshSequence += 1;
      resetTyping();
      replyingMessage = null;
      replyNotify = true;
      pinnedMessages = [];
      pinsOpen = false;
      pinsLoading = false;
      pinsError = '';
      error = '';
      busy = false;
      channelReady = false;
      forumPosts = [];
      forumLoading = false;
      forumLoadingMore = false;
      forumError = '';
      forumHasMore = false;
      forumCursor = '';
      forumFilterState = { query: '', selectedTagIds: [], sort: 'recent_activity' };
      forumRequestSequence += 1;
      forumAtTop = true;
      pendingForumRefresh = 0;
      forumPostBusy = false;
      threadMembers = [];
      threadActionBusy = false;
      threadEncryptionBusy = false;
      threadEncryptionStatus = '';
      threadCreateSource = null;
      threadCreateBusy = false;
      threadCreateError = '';
      threadDirectoryActive = [];
      threadDirectoryArchived = [];
      threadDirectoryOpen = false;
      threadDirectoryLoading = false;
      threadDirectoryLoadingMore = false;
      threadDirectoryActiveHasMore = false;
      threadDirectoryArchivedHasMore = false;
      threadDirectoryActiveCursor = '';
      threadDirectoryArchivedCursor = '';
      threadDirectoryBusy = false;
      jumpingHistory = false;
      visitReadRef = null;
      historyTarget = null;
      timelineAtBottom = false;
      loadingEarlier = false;
      hasLater = false;
      loadingLater = false;
      lastTypingAt = 0;
      hasEarlier = true;
      historyGap = false;
      laterHistoryGap = false;
      pendingSends.clear();
      readAcknowledgements.reset();
      ensureMemberSubscription(targetGuild);
      void refreshSelfModeration(targetGuild);
      void load(
        targetGuild,
        targetChannel,
        routeGeneration,
        snapshot,
        buffered,
        false,
        targetAround
      );
    });
  });

  $effect(() => {
    if (canSendMessages && canAttachFiles) return;
    untrack(() => {
      gifPickerOpen = false;
      emojiPickerOpen = false;
      if (!canAttachFiles && uploads.length) resetUploads();
    });
  });

  $effect(() => {
    if (canAttachForumFiles) return;
    untrack(() => {
      if (forumUploads.length) resetForumUploads();
    });
  });

  function recoverCurrentRoute() {
    const targetGuild = guildId;
    const targetChannel = channelId;
    const targetAround = historyTarget;
    const routeGeneration = loadGeneration;
    const snapshot = ++snapshotGeneration;
    const buffered: Dispatch[] = [];
    dispatchBuffer = buffered;
    void load(targetGuild, targetChannel, routeGeneration, snapshot, buffered, true, targetAround);
  }

  $effect(() => {
    const key = channel && (hasLater || jumpingHistory) ? entityKey(channel) : null;
    setDetachedHistoryChannel(key);
    return () => {
      if (key) clearDetachedHistoryChannel(key);
    };
  });

  function trackHistoryCounts() {
    const generation = loadGeneration;
    const snapshot = snapshotGeneration;
    const client = authenticatedGateway.client;
    return watchHistoryCounts(
      client,
      () => gateway === client && generation === loadGeneration && snapshot === snapshotGeneration,
      (key, patch) => {
        entities.messages.update(key, patch);
        pinnedMessages = pinnedMessages.map(patch);
        if (channel?.starter_message && entityKey(channel.starter_message) === key)
          rememberThread({ ...channel, starter_message: patch(channel.starter_message) });
      }
    );
  }

  async function load(
    targetGuild: string,
    targetChannel: string,
    routeGeneration: number,
    snapshot: number,
    buffered: Dispatch[],
    preserveMessages: boolean,
    targetAround: string | null
  ) {
    let loadedAroundSavedAnchor = false;
    const finishCounts = trackHistoryCounts();
    try {
      const [loadedGuildResponse, routeChannel] = await Promise.all([
        api<Guild>(`/guilds/${encodeURIComponent(targetGuild)}`),
        fetchChannel(targetChannel).catch(() => null)
      ]);
      let loadedGuild = loadedGuildResponse;
      if (
        routeGeneration !== loadGeneration ||
        snapshot !== snapshotGeneration ||
        targetGuild !== guildId ||
        targetChannel !== channelId
      )
        return;
      const initialChannel =
        loadedGuild.channels?.find((item) => matchesEntityRef(targetChannel, item, localDomain)) ??
        routeChannel;
      const trackerRoute = initialChannel?.type === TRACKER_CHANNEL_TYPE;
      let initialEffectivePermissions = 0n;
      try {
        initialEffectivePermissions = BigInt(
          initialChannel?.permissions ?? loadedGuild.permissions ?? '0'
        );
      } catch {
        initialEffectivePermissions = 0n;
      }
      const historyAccessible = Boolean(
        initialChannel && canReadChannelHistory(initialEffectivePermissions)
      );
      const [
        loadedGuilds,
        loadedHistory,
        loadedReadStates,
        loadedCurrentUser,
        loadedEmojis,
        loadedStickers,
        loadedPins,
        loadedCommands,
        activeGuildThreads
      ] = await Promise.all([
        api<Guild[]>('/users/@me/guilds'),
        trackerRoute || !historyAccessible
          ? Promise.resolve({ messages: [] as Message[], hasLater: false })
          : initialGuildHistory(targetChannel, targetAround),
        api<ReadStateStatus[]>('/users/@me/read-states'),
        api<UserSummary>('/users/@me'),
        api<CustomEmoji[]>('/users/@me/emojis').catch(() => [] as CustomEmoji[]),
        trackerRoute
          ? Promise.resolve([] as GuildSticker[])
          : api<GuildSticker[]>('/users/@me/stickers'),
        trackerRoute || !historyAccessible
          ? Promise.resolve([] as Message[])
          : loadPinnedMessages(targetChannel).catch(() => []),
        trackerRoute
          ? Promise.resolve([] as ApplicationCommand[])
          : api<unknown>(`/channels/${encodeURIComponent(targetChannel)}/application-commands`)
              .then(parseApplicationCommands)
              .catch(() => []),
        historyAccessible
          ? fetchActiveGuildThreads(targetGuild).catch(() => ({
              threads: [],
              members: [],
              has_more: false,
              next_cursor: null
            }))
          : Promise.resolve({
              threads: [],
              members: [],
              has_more: false,
              next_cursor: null
            })
      ]);
      const loadedMessages = loadedHistory.messages;
      if (
        routeGeneration !== loadGeneration ||
        snapshot !== snapshotGeneration ||
        targetGuild !== guildId ||
        targetChannel !== channelId
      )
        return;
      loadedGuild.channels = mergeThreadsIntoChannels(
        loadedGuild.channels ?? [],
        activeGuildThreads.threads
      );
      let loadedChannel =
        loadedGuild.channels?.find((item) => matchesEntityRef(targetChannel, item, localDomain)) ??
        routeChannel;
      if (loadedChannel && isThreadChannel(loadedChannel)) {
        loadedGuild.channels = mergeThreadsIntoChannels(loadedGuild.channels, [loadedChannel]);
      }
      loadedGuild = preserveHistorySync(loadedGuild);
      entities.ingestGuilds([loadedGuild]);
      guild = loadedGuild;
      loadedRouteChannel = loadedChannel;
      if (trackerRoute && !preserveMessages) memberRosterOpen = false;
      availableEmojis = loadedEmojis;
      availableStickers = loadedStickers;
      pinnedMessages = loadedPins;
      applicationCommands = loadedCommands;
      setGuilds(loadedGuilds);
      if (!preserveMessages) {
        const state = loadedReadStates.find((item) =>
          matchesEntityRef(
            targetChannel,
            {
              id: item.channel_id,
              origin_domain: item.channel_domain
            },
            localDomain
          )
        );
        visitReadRef =
          state?.read_message_id && state.read_message_domain
            ? { id: state.read_message_id, origin_domain: state.read_message_domain }
            : null;
        visitReadInclusive = !visitReadRef && Boolean(state?.first_unread_message_id);
        if (
          visitReadInclusive &&
          state?.first_unread_message_id &&
          state.first_unread_message_domain
        )
          visitReadRef = {
            id: state.first_unread_message_id,
            origin_domain: state.first_unread_message_domain
          };
        manualUnreadPaused = false;
        visitUnreadCount = state?.unread ? (state.unread_count ?? null) : 0;
        visitUnreadSince = state?.first_unread_at ?? null;
        visitReadVersion = state?.read_version ?? 0;
        historyTarget = targetAround;
        const savedScroll = !targetAround ? initialSavedPosition : null;
        if (
          savedScroll &&
          !savedScroll.atBottom &&
          savedScroll.messageRef &&
          historyAccessible &&
          !trackerRoute
        ) {
          const anchorRef = savedScroll.messageRef;
          const alreadyHasAnchor = loadedMessages.some((item) => entityKey(item) === anchorRef);
          if (!alreadyHasAnchor) {
            const history = await initialGuildHistory(targetChannel, anchorRef);
            if (
              routeGeneration !== loadGeneration ||
              snapshot !== snapshotGeneration ||
              targetChannel !== channelId
            )
              return;
            if (!history.unavailable) {
              loadedMessages.splice(0, loadedMessages.length, ...history.messages);
              loadedHistory.hasLater = history.hasLater;
              Object.assign(loadedHistory, { unavailable: false });
              loadedAroundSavedAnchor = true;
            } else {
              initialSavedPosition = null;
            }
          }
        } else if (
          !targetAround &&
          state?.unread &&
          visitReadRef &&
          historyAccessible &&
          !trackerRoute
        ) {
          targetAround = entityRef(visitReadRef);
          const history = await initialGuildHistory(targetChannel, targetAround);
          if (
            routeGeneration !== loadGeneration ||
            snapshot !== snapshotGeneration ||
            targetChannel !== channelId
          )
            return;
          if (!history.unavailable)
            loadedMessages.splice(0, loadedMessages.length, ...history.messages);
          Object.assign(loadedHistory, { unavailable: history.unavailable });
          loadedHistory.hasLater = history.hasLater;
          historyTarget = targetAround;
        }
      }
      setReadStates(loadedReadStates);
      entities.ingestCurrentUser(loadedCurrentUser);
      const preferredPresence = myPresencePreference();
      presencePreference = preferredPresence;
      entities.setPresence(
        loadedCurrentUser,
        preferredPresence === 'idle' || preferredPresence === 'dnd'
          ? preferredPresence
          : preferredPresence === 'invisible'
            ? 'offline'
            : 'online'
      );
      void loadVoiceOccupancy(loadedGuild.channels ?? [], routeGeneration);
      const boundary = guildHistoryBoundary(
        loadedMessages,
        Boolean(targetAround) || loadedAroundSavedAnchor
      );
      const unavailable =
        ('unavailable' in loadedHistory && loadedHistory.unavailable === true) ||
        boundary.unavailable;
      hasEarlier = historyAccessible && (unavailable || boundary.hasEarlier);
      historyGap = historyAccessible && unavailable;
      laterHistoryGap = false;
      hasLater = loadedHistory.hasLater;
      if (historyAccessible && loadedChannel && isForumChannel(loadedChannel)) {
        forumLoading = true;
        try {
          const feed = await fetchThreads(loadedChannel, { includeArchived: true });
          if (routeGeneration !== loadGeneration || targetChannel !== channelId) return;
          forumPosts = feed.threads;
          const initialSort = forumDefaultSort(loadedChannel);
          forumFilterState = { query: '', selectedTagIds: [], sort: initialSort };
          forumHasMore = feed.has_more;
          forumCursor = feed.next_cursor ?? '';
          threadMembers = feed.members;
          loadedGuild.channels = mergeThreadsIntoChannels(loadedGuild.channels ?? [], feed.threads);
          guild = preserveHistorySync(loadedGuild);
        } catch (caught) {
          forumError = userErrorMessage(
            caught,
            $t('ui_could_not_load_forum_posts_try_again_02de9f51')
          );
        } finally {
          forumLoading = false;
        }
      } else if (historyAccessible && loadedChannel && isThreadChannel(loadedChannel)) {
        threadMembers = await fetchThreadMembers(loadedChannel).catch(() => []);
        const loadedParent = loadedGuild.channels?.find(
          (item) =>
            item.id === loadedChannel?.parent_id &&
            item.origin_domain === loadedChannel?.parent_domain
        );
        if (loadedParent && isForumChannel(loadedParent)) {
          forumLoading = true;
          try {
            const feed = await fetchThreads(loadedParent, { includeArchived: true });
            if (routeGeneration !== loadGeneration || targetChannel !== channelId) return;
            forumPosts = feed.threads;
            const initialSort = forumDefaultSort(loadedParent);
            forumFilterState = { query: '', selectedTagIds: [], sort: initialSort };
            forumHasMore = feed.has_more;
            forumCursor = feed.next_cursor ?? '';
            loadedGuild.channels = mergeThreadsIntoChannels(
              loadedGuild.channels ?? [],
              feed.threads
            );
            guild = preserveHistorySync(loadedGuild);
          } catch (caught) {
            forumError = userErrorMessage(
              caught,
              $t('ui_could_not_load_forum_posts_try_again_02de9f51')
            );
          } finally {
            forumLoading = false;
          }
        }
        if (threadRequiresE2EEActivation(loadedChannel)) {
          threadEncryptionStatus = 'Securing replies with end-to-end encryption…';
          try {
            const client = await initializeE2EE(loadedCurrentUser);
            const updated = await client.activateRoom(entityRef(loadedChannel));
            if (routeGeneration !== loadGeneration || targetChannel !== channelId) return;
            loadedChannel = updated;
            loadedRouteChannel = updated;
            loadedGuild.channels = mergeThreadsIntoChannels(loadedGuild.channels ?? [], [updated]);
            guild = preserveHistorySync(loadedGuild);
            e2eeClient = client;
            threadEncryptionStatus = 'End-to-end encryption is active for replies.';
          } catch {
            threadEncryptionStatus =
              'Encryption setup is required before anyone can reply. Retrying…';
            const retryThread = loadedChannel;
            window.setTimeout(() => {
              if (routeGeneration !== loadGeneration || targetChannel !== channelId) return;
              void activateRequiredThread(retryThread, loadedParent).catch(() => {
                if (routeGeneration === loadGeneration)
                  threadEncryptionStatus =
                    'Encryption activation is still required. Replies remain disabled.';
              });
            }, 1500);
          }
        }
      }
      if (!trackerRoute && loadedChannel?.encryption_mode !== 'e2ee') {
        void initializeE2EE(loadedCurrentUser)
          .then((client) => {
            if (routeGeneration === loadGeneration) e2eeClient = client;
          })
          .catch(() => {
            // Plaintext channels remain usable when secure device storage is unavailable.
          });
      }
      let orderedMessages = loadedMessages.reverse().sort(compareMessages);
      if (
        loadedChannel?.encryption_mode === 'e2ee' &&
        (loadedChannel.encryption_state === 'active' ||
          loadedChannel.encryption_state === 'rekeying')
      ) {
        const accepted = await confirmEncryptedRoomJoin(
          entityRef(loadedCurrentUser),
          entityRef(loadedChannel),
          isVoiceLikeChannel(loadedChannel) ? 'media' : 'messages'
        );
        if (routeGeneration !== loadGeneration || targetChannel !== channelId) return;
        if (!accepted) {
          window.location.assign(resolve('home'));
          return;
        }
        const client = await initializeE2EE(loadedCurrentUser);
        if (routeGeneration !== loadGeneration || targetChannel !== channelId) return;
        e2eeClient = client;
        if (orderedMessages.length) {
          orderedMessages = await decryptConversationMessages(
            client,
            loadedChannel,
            orderedMessages
          );
        }
        const decryptedPins = loadedPins.length
          ? await decryptConversationMessages(client, loadedChannel, loadedPins)
          : loadedPins;
        const safetyNumber = await client.safetyNumber(loadedChannel).catch(() => '');
        if (routeGeneration !== loadGeneration || snapshot !== snapshotGeneration) return;
        pinnedMessages = decryptedPins;
        e2eeSafetyNumber = safetyNumber;
      } else {
        e2eeClient = null;
        e2eeSafetyNumber = '';
      }
      setMessages(
        preserveMessages && !historyAccessible
          ? messages
          : preserveMessages
            ? mergeMessageSnapshot(messages, orderedMessages, {
                authoritative: true,
                complete: !unavailable && !boundary.hasEarlier && !loadedHistory.hasLater,
                preserveNonces: new Set(pendingSends.keys())
              })
            : orderedMessages
      );
      for (const dispatch of buffered) applyDispatch(dispatch);
      forgetConfirmedSends();
      if (dispatchBuffer === buffered) dispatchBuffer = null;
      channelReady = true;
      if (!trackerRoute) {
        restoreSlowmode(targetChannel);
        acknowledgeLatestIfVisible();
      }
    } catch (caught) {
      if (
        routeGeneration !== loadGeneration ||
        snapshot !== snapshotGeneration ||
        targetGuild !== guildId ||
        targetChannel !== channelId
      )
        return;
      for (const dispatch of buffered) applyDispatch(dispatch);
      forgetConfirmedSends();
      if (dispatchBuffer === buffered) dispatchBuffer = null;
      if (!preserveMessages) {
        error = userErrorMessage(caught, $t('ui_could_not_open_this_channel_try_again_5f7bf995'));
      } else if (!error) {
        error = $t('ui_live_updates_resumed_but_channel_state_could__1e6678c9');
      }
    } finally {
      finishCounts([
        ...messages,
        ...pinnedMessages,
        ...(channel?.starter_message ? [channel.starter_message] : [])
      ]);
    }
  }

  async function showEncryptionInfo() {
    if (!channel || channel.encryption_mode !== 'e2ee') return;
    if (channel.encryption_state !== 'active') {
      await alertDialog({
        title: 'End-to-end encryption',
        message:
          channel.encryption_state === 'rekeying'
            ? $t('ui_paused_the_member_list_changed_and_requires_f_53f1fd53')
            : $t('ui_encrypted_room_state_is_unavailable_on_this_d_3c6e6cd7'),
        confirmLabel: 'Close'
      });
      return;
    }
    if (currentUser) {
      try {
        const client = e2eeClient ?? (await initializeE2EE(currentUser));
        e2eeClient = client;
        e2eeSafetyNumber = await client.safetyNumber(channel);
      } catch {
        // The cached number or an explicit unavailable state remains useful.
      }
    }
    await alertDialog({
      title: 'Safety number',
      message: `End-to-end encryption is on, but participant identities remain unverified until this safety number is compared with the other members using a separate trusted channel. A match detects first-contact key substitution by an actively malicious instance. Compare it again after membership or identity changes:\n\n${e2eeSafetyNumber || $t('ui_safety_number_unavailable_on_this_device_52363a69')}`,
      confirmLabel: 'Close',
      wide: true
    });
  }

  async function loadEarlier() {
    const generation = loadGeneration;
    const targetChannel = channelId;
    const oldest = messages[0];
    if (!oldest && historyGap && canReadMessageHistory) return jumpHistory(historyTarget);
    if (
      !canReadMessageHistory ||
      !oldest ||
      loadingEarlier ||
      !hasEarlier ||
      messages.length >= 1_000
    )
      return;
    loadingEarlier = true;
    const finishCounts = trackHistoryCounts();
    try {
      const older = await api<Message[]>(
        `/channels/${encodeURIComponent(targetChannel)}/messages?before=${encodeURIComponent(entityRef(oldest))}`
      );
      if (generation !== loadGeneration || targetChannel !== channelId) return;
      const available = Math.max(0, 1_000 - messages.length);
      const boundary = guildHistoryBoundary(older);
      let prepended = older.reverse().slice(-available);
      if (channel?.encryption_mode === 'e2ee' && e2eeClient)
        prepended = await decryptConversationMessages(e2eeClient, channel, prepended);
      if (generation !== loadGeneration) return;
      const byKey = Object.create(null) as Record<string, Message>;
      for (const message of prepended) byKey[entityKey(message)] = message;
      for (const message of messages) byKey[entityKey(message)] = message;
      setMessages(Object.values(byKey).sort(compareMessages));
      hasEarlier = boundary.hasEarlier && messages.length < 1_000;
      historyGap = boundary.unavailable;
    } catch (caught) {
      if (generation !== loadGeneration || targetChannel !== channelId) return;
      if (caught instanceof ApiError && caught.code === 'FEDERATED_GUILD_HISTORY_UNAVAILABLE') {
        historyGap = true;
        return;
      }
      error = userErrorMessage(caught, $t('ui_could_not_load_earlier_messages_try_again_7d0ea620'));
    } finally {
      finishCounts(messages);
      if (generation === loadGeneration && targetChannel === channelId) loadingEarlier = false;
    }
  }

  async function loadLater(live = false) {
    const generation = loadGeneration;
    const targetChannel = channelId;
    if (!canReadMessageHistory || loadingLater || !hasLater) return;
    const retry = missedCheckpoint;
    checkpointRetry = null;
    loadingLater = true;
    const finishCounts = trackHistoryCounts();
    try {
      const newer = await api<Message[]>(newerMessagePath(targetChannel, messages));
      if (generation !== loadGeneration || targetChannel !== channelId) return;
      const byKey = Object.create(null) as Record<string, Message>;
      const { unavailable, hasEarlier: hasMore } = guildHistoryBoundary(newer);
      const newest = newer[0];
      let decryptedNewer = newer.reverse();
      if (channel?.encryption_mode === 'e2ee' && e2eeClient)
        decryptedNewer = await decryptConversationMessages(e2eeClient, channel, decryptedNewer);
      if (generation !== loadGeneration) return;
      for (const message of decryptedNewer) byKey[entityKey(message)] = message;
      for (const message of messages) byKey[entityKey(message)] = message;
      setMessages(Object.values(byKey).sort(compareMessages).slice(-1_000));
      if (!unavailable && hasMore && newer.length === 50) {
        // Probe past the newest server row, ignoring any pending local sends.
        const probe = await api<Message[]>(
          `/channels/${encodeURIComponent(targetChannel)}/messages?after=${encodeURIComponent(entityRef(newest))}&limit=1`
        );
        if (generation !== loadGeneration || targetChannel !== channelId) return;
        hasLater = probe.length > 0;
      } else {
        hasLater = unavailable || hasMore;
      }
      laterHistoryGap = unavailable;
      missedCheckpoint = live && unavailable;
      if (missedCheckpoint && !retry) checkpointRetry = 2000;
    } catch (caught) {
      if (generation !== loadGeneration || targetChannel !== channelId) return;
      missedCheckpoint = live;
      if (
        caught instanceof ApiError &&
        (caught.code === 'FEDERATED_GUILD_HISTORY_UNAVAILABLE' || (live && caught.status === 503))
      ) {
        laterHistoryGap = true;
        if (live && !retry) checkpointRetry = Math.max(500, caught.retryAfterMs ?? 2000);
        return;
      }
      error = userErrorMessage(caught, $t('ui_could_not_load_newer_messages_try_again_e1bc8d7b'));
    } finally {
      finishCounts(messages);
      if (generation === loadGeneration && targetChannel === channelId) loadingLater = false;
    }
  }

  function markMessageAcknowledged(message: Message) {
    const targetChannel = {
      id: message.channel_id,
      origin_domain: message.channel_domain
    };
    setReadStates(
      readStates.map((state) =>
        state.channel_id === targetChannel.id &&
        state.channel_domain === targetChannel.origin_domain
          ? state.read_message_id !== null &&
            state.read_message_domain !== null &&
            compareEntityRefs(message, {
              id: state.read_message_id,
              origin_domain: state.read_message_domain
            }) < 0
            ? state
            : {
                ...state,
                read_message_id: message.id,
                read_message_domain: message.origin_domain,
                mention_count:
                  state.last_message_id === message.id &&
                  state.last_message_domain === message.origin_domain
                    ? 0
                    : state.mention_count,
                unread: Boolean(
                  state.last_message_id &&
                  state.last_message_domain &&
                  compareEntityRefs(
                    { id: state.last_message_id, origin_domain: state.last_message_domain },
                    message
                  ) > 0
                )
              }
          : state
      )
    );
  }

  function markMessageUnread(message: Message) {
    return markUnread({ id: message.channel_id, origin_domain: message.channel_domain }, message);
  }

  async function markUnread(target: Pick<Channel, 'id' | 'origin_domain'>, message?: Message) {
    if (markingRead) return;
    const generation = loadGeneration;
    const active = channel && entityKey(channel) === entityKey(target);
    const wasPaused = manualUnreadPaused;
    markingRead = true;
    readStateWarning = '';
    if (active) {
      manualUnreadPaused = true;
      readAcknowledgements.reset();
    }
    try {
      const saved = await markConversationUnread(
        target,
        () => generation === loadGeneration,
        message
      );
      if (!active || generation !== loadGeneration) return;
      manualUnreadPaused = Boolean(saved?.unread);
      if (!saved?.unread) return;
      visitUnreadCount = saved.unread_count ?? null;
      visitUnreadSince = saved.first_unread_at ?? null;
      visitReadVersion = saved.read_version ?? 0;
      visitReadRef =
        saved.read_message_id && saved.read_message_domain
          ? { id: saved.read_message_id, origin_domain: saved.read_message_domain }
          : null;
      visitReadInclusive = !visitReadRef;
      if (!visitReadRef && saved.first_unread_message_id && saved.first_unread_message_domain)
        visitReadRef = {
          id: saved.first_unread_message_id,
          origin_domain: saved.first_unread_message_domain
        };
    } catch (caught) {
      if (generation !== loadGeneration) return;
      if (active) manualUnreadPaused = wasPaused;
      error = userErrorMessage(caught, $t('chat_mark_unread_error'));
    } finally {
      markingRead = false;
    }
  }

  function acknowledge(message: Message): Promise<void> {
    if (!contentSafety.ready || manualUnreadPaused || document.querySelector('dialog[open]'))
      return Promise.resolve();
    if (!canReadMessageHistory) return Promise.resolve();
    return readAcknowledgements.acknowledge({
      ...message,
      read_version:
        readStates.find(
          (s) => s.channel_id === message.channel_id && s.channel_domain === message.channel_domain
        )?.read_version ?? 0
    });
  }

  function reconcile(message: Message) {
    if (message.client_nonce && !dispatchBuffer) pendingSends.delete(message.client_nonce);
    setMessages(reconcileMessage(messages, message));
  }

  function rememberThread(thread: Channel) {
    rememberThreads([thread]);
  }

  function rememberThreads(threads: Channel[]) {
    const current = guild;
    if (!current) return;
    const guildThreads = threads.filter(
      (thread) => thread.guild_id === current.id && thread.guild_domain === current.origin_domain
    );
    if (!guildThreads.length) return;
    // The gateway sends all active siblings when a new post becomes visible.
    // Publish the guild channel list once for the whole batch.
    for (const thread of guildThreads) updateThreadViews(thread);
    setCurrentChannels(mergeThreadsIntoChannels(current.channels ?? [], guildThreads));
  }

  function updateThreadViews(thread: Channel) {
    loadedRouteChannel = matchesEntityRef(channelId, thread, localDomain)
      ? { ...loadedRouteChannel, ...thread }
      : loadedRouteChannel;
    if (
      channel &&
      thread.parent_id === channel.id &&
      thread.parent_domain === channel.origin_domain
    ) {
      const targetKey = entityKey(thread);
      let updatedMessages = false;
      const nextMessages = messages.map((item) => {
        const matchesThread = Boolean(item.thread && entityKey(item.thread) === targetKey);
        const matchesStarter = Boolean(
          thread.starter_message_id &&
          item.id === thread.starter_message_id &&
          item.origin_domain === thread.starter_message_domain
        );
        const matchesNotice = item.message_type === 18 && entityKey(item) === targetKey;
        if (!matchesThread && !matchesStarter && !matchesNotice) return item;
        updatedMessages = true;
        return {
          ...item,
          flags: item.message_type === 18 ? item.flags : item.flags | (1 << 5),
          thread: mergeThreadSummary(item.thread, thread)
        };
      });
      if (updatedMessages) setMessages(nextMessages);
    }
    // Syncs can include other forums and unloaded pages. Only the ordered,
    // filtered forum endpoint should insert cards into the feed.
    const index = forumPosts.findIndex((item) => entityKey(item) === entityKey(thread));
    if (index !== -1) forumPosts[index] = { ...forumPosts[index], ...thread };
    if (
      threadDirectoryParent &&
      thread.parent_id === threadDirectoryParent.id &&
      thread.parent_domain === threadDirectoryParent.origin_domain
    ) {
      const mergeDirectory = (items: Channel[]) =>
        items.some((item) => entityKey(item) === entityKey(thread))
          ? items.map((item) =>
              entityKey(item) === entityKey(thread) ? { ...item, ...thread } : item
            )
          : [...items, thread];
      if (thread.archived) {
        threadDirectoryActive = threadDirectoryActive.filter(
          (item) => entityKey(item) !== entityKey(thread)
        );
        threadDirectoryArchived = mergeDirectory(threadDirectoryArchived);
      } else {
        threadDirectoryArchived = threadDirectoryArchived.filter(
          (item) => entityKey(item) !== entityKey(thread)
        );
        threadDirectoryActive = mergeDirectory(threadDirectoryActive);
      }
    }
  }

  async function activateRequiredThread(
    thread: Channel,
    parent: Channel | null | undefined
  ): Promise<Channel> {
    if (!threadRequiresE2EEActivation(thread)) return thread;
    if (!currentUser)
      throw new Error($t('ui_sign_in_again_before_opening_this_encrypted_p_5a516c9d'));
    threadEncryptionStatus = 'Securing replies with end-to-end encryption…';
    try {
      const client = await initializeE2EE(currentUser);
      const updated = await client.activateRoom(entityRef(thread));
      e2eeClient = client;
      if (
        matchesEntityRef(channelId, updated, localDomain) &&
        !(await confirmEncryptedRoomJoin(entityRef(currentUser), entityRef(updated), 'messages'))
      ) {
        if (!matchesEntityRef(channelId, updated, localDomain)) {
          throw new Error($t('ui_the_encrypted_room_disclosure_was_declined_57d48289'));
        }
        threadEncryptionStatus =
          'Open the post again when you are ready to review its encryption disclosure.';
        if (guild && parent) window.location.assign(guildChannelPath(guild, parent));
        throw new Error($t('ui_the_encrypted_room_disclosure_was_declined_57d48289'));
      }
      rememberThread(updated);
      threadEncryptionStatus = 'End-to-end encryption is active for replies.';
      return updated;
    } catch (caught) {
      threadEncryptionStatus =
        'Encryption setup is required before anyone can reply. Replies remain disabled.';
      throw caught;
    }
  }

  async function uploadEncryptedStarterFile(target: Channel, item: PendingUpload) {
    // Starter files stay queued locally until the new channel can encrypt them.
    const previousProgress = item.progress;
    item.status = 'uploading';
    item.progress = 0;
    try {
      return await uploadEncryptedChannelFile(entityRef(target), item.file, (progress) => {
        item.progress = progress;
      });
    } finally {
      // Restore the queued file even on failure so the composer can retry.
      item.progress = previousProgress;
      item.status = 'ready';
    }
  }

  async function createForumPost(
    forum: Channel,
    draft: { name: string; content: string; appliedTagIds: string[] }
  ): Promise<boolean | void> {
    if (!guild || forumPostBusy) return;
    const generation = loadGeneration;
    forumError = '';
    const encryptedStarter = deferThreadStarterUntilE2EEActive(forum);
    if (forumUploads.some((item) => item.status === 'uploading')) {
      forumError = $t('ui_wait_for_attachments_to_finish_before_creatin_b4a85eaf');
      return;
    }
    const pendingUploads = forumUploads.filter((item) => item.status === 'ready');
    const attachmentIds = forumUploads
      .filter((item) => item.status === 'ready' && item.attachmentId)
      .map((item) => item.attachmentId as string);
    if (
      !draft.name.trim() ||
      (!draft.content.trim() && !(encryptedStarter ? pendingUploads.length : attachmentIds.length))
    )
      return;
    if (draft.content.length > FORUM_POST_CONTENT_MAX_LENGTH) {
      forumError = `Post messages can be at most ${FORUM_POST_CONTENT_MAX_LENGTH} characters.`;
      return;
    }
    forumPostBusy = true;
    try {
      draft = {
        ...draft,
        content: await preparePrivateLinks(
          draft.content,
          currentUser ? entityRef(currentUser) : 'anonymous'
        )
      };
      if (generation !== loadGeneration) return;
      if (encryptedStarter) {
        const forumKey = entityKey(forum);
        const draftKey = JSON.stringify({
          forum: forumKey,
          name: draft.name.trim(),
          content: draft.content,
          appliedTagIds: [...draft.appliedTagIds].sort(),
          files: pendingUploads.map((item) => ({
            key: item.key,
            name: item.file.name,
            size: item.file.size,
            modified: item.file.lastModified
          }))
        });
        if (
          pendingEncryptedForumStarter &&
          (pendingEncryptedForumStarter.forumKey !== forumKey ||
            pendingEncryptedForumStarter.draftKey !== draftKey)
        ) {
          throw new Error($t('ui_finish_retrying_the_pending_encrypted_post_be_a80c93ba'));
        }
        let pending =
          pendingEncryptedForumStarter ??
          ({
            forumKey,
            draftKey,
            nonce: crypto.randomUUID(),
            channel: null,
            claimBody: null
          } satisfies PendingEncryptedForumStarter);
        pendingEncryptedForumStarter = pending;
        if (!pending.channel) {
          const created = await createThread(forum, {
            name: draft.name,
            appliedTagIds: draft.appliedTagIds,
            autoArchiveDuration: forum.default_auto_archive_duration ?? 1440,
            starterReservationNonce: pending.nonce
          });
          if (
            created.starter_message !== null ||
            created.starter_reservation?.client_nonce !== pending.nonce ||
            created.starter_reservation.claimed
          ) {
            throw new Error($t('ui_the_encrypted_forum_starter_reservation_is_in_0792372b'));
          }
          pending = { ...pending, channel: created.channel };
          pendingEncryptedForumStarter = pending;
          rememberThread(created.channel);
        }
        if (!pending.channel) {
          throw new Error($t('ui_the_encrypted_forum_shell_is_unavailable_3e4d69ae'));
        }
        let createdChannel: Channel = pending.channel;
        if (threadRequiresE2EEActivation(createdChannel)) {
          createdChannel = await activateRequiredThread(createdChannel, forum);
          pending = { ...pending, channel: createdChannel };
          pendingEncryptedForumStarter = pending;
        }
        if (generation !== loadGeneration) return;
        if (!pending.claimBody) {
          const client = e2eeClient ?? (currentUser ? await initializeE2EE(currentUser) : null);
          if (!client) throw new Error($t('ui_encryption_is_unavailable_on_this_device_cc08d0c6'));
          e2eeClient = client;
          const encryptedUploads: Awaited<ReturnType<typeof uploadEncryptedChannelFile>>[] = [];
          for (const item of pendingUploads) {
            encryptedUploads.push(await uploadEncryptedStarterFile(createdChannel, item));
            if (generation !== loadGeneration) return;
          }
          const allowedMentions: EncryptedAllowedMentions = {
            parse: ['everyone', 'roles', 'users'],
            users: [],
            roles: [],
            replied_user: false
          };
          const intent = richMessageMentionIntent({
            content: draft.content.trim() || null,
            components: [],
            allowed_mentions: allowedMentions
          });
          const mentionUserIds = expandedEncryptedGuildMentionRecipients(
            intent,
            members,
            guild.roles ?? [],
            null,
            channelHasPermission(createdChannel, Permission.MENTION_EVERYONE)
          );
          const encrypted = await client.encryptMessage(createdChannel, draft.content, {
            attachments: encryptedUploads.map((item) => item.manifest),
            mentionUserRefs: mentionUserIds,
            rich: { allowedMentions }
          });
          pending = {
            ...pending,
            claimBody: {
              content: null,
              e2ee: encrypted,
              client_nonce: pending.nonce,
              attachment_ids: encryptedUploads.map((item) => item.ticket.id),
              mention_user_ids: mentionUserIds
            }
          };
          pendingEncryptedForumStarter = pending;
        }
        const starter = await api<Message>(
          `/channels/${encodeURIComponent(entityRef(createdChannel))}/starter`,
          { method: 'POST', body: JSON.stringify(pending.claimBody) }
        );
        createdChannel = { ...createdChannel, starter_message: starter };
        rememberThread(createdChannel);
        pendingEncryptedForumStarter = null;
        resetForumUploads();
        if (generation === loadGeneration) {
          await goto(guildChannelPath(guild, createdChannel));
        }
        return;
      }
      const clientNonce = crypto.randomUUID();
      const create = (publicAcknowledged: boolean) =>
        createThread(forum, {
          ...draft,
          attachmentIds,
          clientNonce,
          publicAcknowledged,
          autoArchiveDuration: forum.default_auto_archive_duration ?? 1440
        });
      const created =
        publicForumRef === entityRef(forum)
          ? await publicPosting.run(publicForumRef, 'topic', create)
          : await create(false);
      if (generation !== loadGeneration) return;
      let createdChannel: Channel = {
        ...created.channel,
        starter_message: created.starter_message ?? created.channel.starter_message
      };
      rememberThread(createdChannel);
      clearSubmittedForumUploads(attachmentIds);
      if (threadRequiresE2EEActivation(createdChannel)) {
        try {
          createdChannel = await activateRequiredThread(createdChannel, forum);
        } catch {
          // The detail view keeps replies disabled and retries activation on reload.
        }
      }
      if (generation === loadGeneration) {
        await goto(guildChannelPath(guild, createdChannel));
      }
    } catch (caught) {
      if (caught instanceof PublicPostCancelled) return false;
      if (generation === loadGeneration)
        forumError = userErrorMessage(
          caught,
          $t('ui_could_not_create_the_post_try_again_0a708e0f')
        );
    } finally {
      if (generation === loadGeneration) forumPostBusy = false;
    }
  }

  async function reloadForumPosts(
    forum: Channel,
    filters: { query: string; selectedTagIds: string[]; sort: 'recent_activity' | 'creation_date' },
    refreshSignal?: AbortSignal
  ) {
    const generation = loadGeneration;
    const requestSequence = refreshSignal ? forumRequestSequence : ++forumRequestSequence;
    const isCurrent = () =>
      generation === loadGeneration && requestSequence === forumRequestSequence;
    const forumKey = entityKey(forum);
    if (!refreshSignal) {
      pendingForumRefresh = 0;
      forumFilterState = filters;
      forumLoading = true;
      forumLoadingMore = false;
      forumError = '';
    }
    try {
      const feed = await fetchThreads(forum, {
        query: filters.query,
        tagIds: filters.selectedTagIds,
        sort: filters.sort,
        includeArchived: true,
        signal: refreshSignal
      });
      const activeForum = isForumChannel(channel) ? channel : forumParent;
      if (
        refreshSignal?.aborted ||
        !isCurrent() ||
        !activeForum ||
        entityKey(activeForum) !== forumKey
      )
        return;
      forumPosts = feed.threads;
      forumHasMore = feed.has_more;
      forumCursor = feed.next_cursor ?? '';
      rememberThreads(feed.threads);
    } catch (caught) {
      if (!refreshSignal && isCurrent())
        forumError = userErrorMessage(
          caught,
          $t('ui_could_not_search_forum_posts_try_again_d1cd004a')
        );
    } finally {
      if (!refreshSignal && isCurrent()) forumLoading = false;
    }
  }

  function scheduleForumRefreshForChannel(channelId: string, channelDomain: string) {
    const thread = (guild?.channels ?? []).find(
      (item) => item.id === channelId && item.origin_domain === channelDomain
    );
    if (thread && isThreadChannel(thread)) scheduleForumRefreshForThread(thread);
  }

  function scheduleForumRefreshForThread(
    ...threads: { parent_id?: string | null; parent_domain?: string | null }[]
  ) {
    const forum = isForumChannel(channel) ? channel : forumParent;
    if (
      forum &&
      threads.some(
        (thread) => thread.parent_id === forum.id && thread.parent_domain === forum.origin_domain
      )
    )
      pendingForumRefresh += 1;
  }

  // Replacing the feed with page one while reading would drop older pages.
  // Cancel even an in-flight refresh if the reader scrolls away from the top.
  $effect(() => {
    if (!pendingForumRefresh || !forumAtTop || forumLoading || forumLoadingMore) return;
    const signal = getAbortSignal();
    const timer = window.setTimeout(async () => {
      const activeForum = isForumChannel(channel) ? channel : forumParent;
      if (activeForum) await reloadForumPosts(activeForum, forumFilterState, signal);
      if (!signal.aborted) pendingForumRefresh = 0;
    }, 180);
    return () => window.clearTimeout(timer);
  });

  async function loadMoreForumPosts(forum: Channel) {
    if (forumLoading || forumLoadingMore || !forumHasMore) return;
    const generation = loadGeneration;
    const requestSequence = forumRequestSequence;
    const forumKey = entityKey(forum);
    forumLoadingMore = true;
    forumError = '';
    const options = {
      query: forumFilterState.query,
      tagIds: forumFilterState.selectedTagIds,
      sort: forumFilterState.sort,
      limit: 100
    } as const;
    try {
      const page = await fetchThreads(forum, {
        ...options,
        includeArchived: true,
        cursor: forumCursor
      });
      const activeForum = isForumChannel(channel) ? channel : forumParent;
      if (
        generation !== loadGeneration ||
        requestSequence !== forumRequestSequence ||
        !activeForum ||
        entityKey(activeForum) !== forumKey
      )
        return;
      const appended = page.threads;
      forumPosts = [
        ...new Map(
          [...forumPosts, ...appended].map((thread) => [entityKey(thread), thread])
        ).values()
      ];
      forumHasMore = page.has_more;
      forumCursor = page.next_cursor ?? '';
      rememberThreads(appended);
    } catch (caught) {
      if (generation === loadGeneration && requestSequence === forumRequestSequence)
        forumError = userErrorMessage(
          caught,
          $t('ui_could_not_load_more_forum_posts_try_again_40bfaf7f')
        );
    } finally {
      if (generation === loadGeneration && requestSequence === forumRequestSequence)
        forumLoadingMore = false;
    }
  }

  function requestThreadForMessage(message: Message) {
    if (!canCreatePublicThreads || !channel) return;
    threadCreateError = '';
    threadCreateSource = message;
  }

  async function createMessageThread(name: string) {
    if (!threadCreateSource || !channel || !guild || threadCreateBusy) return;
    const source = threadCreateSource;
    const parent = channel;
    const generation = loadGeneration;
    threadCreateBusy = true;
    threadCreateError = '';
    try {
      const created = await createThreadFromMessage(parent, source, name);
      if (generation !== loadGeneration) return;
      let createdChannel: Channel = {
        ...created.channel,
        starter_message:
          created.starter_message ??
          created.channel.starter_message ??
          (parent.encryption_mode === 'e2ee' ? null : source)
      };
      rememberThread(createdChannel);
      if (threadRequiresE2EEActivation(createdChannel)) {
        createdChannel = await activateRequiredThread(createdChannel, parent);
        if (generation !== loadGeneration) return;
      }
      threadCreateSource = null;
      window.location.assign(guildChannelPath(guild, createdChannel));
    } catch (caught) {
      if (generation === loadGeneration)
        threadCreateError = userErrorMessage(
          caught,
          $t('ui_could_not_create_the_thread_try_again_0a22f785')
        );
    } finally {
      if (generation === loadGeneration) threadCreateBusy = false;
    }
  }

  async function openThreadDirectory() {
    const parent = threadDirectoryParent;
    if (!parent || threadDirectoryLoading) return;
    const generation = loadGeneration;
    const parentKey = entityKey(parent);
    threadDirectoryLoading = true;
    error = '';
    try {
      const [active, archived] = await Promise.all([
        fetchThreads(parent, { archived: false, limit: 100 }),
        fetchThreads(parent, { archived: true, limit: 100 })
      ]);
      if (
        generation !== loadGeneration ||
        !threadDirectoryParent ||
        entityKey(threadDirectoryParent) !== parentKey
      )
        return;
      threadDirectoryActive = active.threads;
      threadDirectoryArchived = archived.threads;
      threadDirectoryActiveHasMore = active.has_more;
      threadDirectoryArchivedHasMore = archived.has_more;
      threadDirectoryActiveCursor = active.next_cursor ?? '';
      threadDirectoryArchivedCursor = archived.next_cursor ?? '';
      for (const thread of [...active.threads, ...archived.threads]) rememberThread(thread);
    } catch (caught) {
      if (generation === loadGeneration)
        error = userErrorMessage(
          caught,
          $t('ui_could_not_load_the_thread_directory_try_again_b0d0d5ab')
        );
    } finally {
      if (generation === loadGeneration) threadDirectoryLoading = false;
    }
  }

  async function loadMoreThreadDirectory(archived: boolean) {
    const parent = threadDirectoryParent;
    const hasMore = archived ? threadDirectoryArchivedHasMore : threadDirectoryActiveHasMore;
    if (!parent || !hasMore || threadDirectoryLoading || threadDirectoryLoadingMore) return;
    const generation = loadGeneration;
    const parentKey = entityKey(parent);
    threadDirectoryLoadingMore = true;
    try {
      const page = await fetchThreads(parent, {
        archived,
        limit: 100,
        cursor: archived ? threadDirectoryArchivedCursor : threadDirectoryActiveCursor
      });
      if (
        generation !== loadGeneration ||
        !threadDirectoryParent ||
        entityKey(threadDirectoryParent) !== parentKey
      )
        return;
      for (const thread of page.threads) rememberThread(thread);
      if (archived) {
        threadDirectoryArchivedHasMore = page.has_more;
        threadDirectoryArchivedCursor = page.next_cursor ?? '';
      } else {
        threadDirectoryActiveHasMore = page.has_more;
        threadDirectoryActiveCursor = page.next_cursor ?? '';
      }
    } catch (caught) {
      if (generation === loadGeneration)
        error = userErrorMessage(caught, $t('ui_could_not_load_more_threads_try_again_13144052'));
    } finally {
      if (generation === loadGeneration) threadDirectoryLoadingMore = false;
    }
  }

  function showThreadDirectory() {
    if (!threadDirectoryParent) return;
    threadDirectoryOpen = true;
    void openThreadDirectory();
  }

  function openProjectedThread(thread: Channel) {
    if (!guild) return;
    rememberThread(thread);
    window.location.assign(guildChannelPath(guild, thread));
  }

  async function createDirectoryThread(draft: { name: string; message: string; private: boolean }) {
    const parent = threadDirectoryParent;
    if (
      !parent ||
      !guild ||
      threadDirectoryBusy ||
      (draft.private ? !canCreateDirectoryPrivateThread : !canCreateDirectoryPublicThread)
    )
      return;
    const generation = loadGeneration;
    threadDirectoryBusy = true;
    error = '';
    try {
      draft = {
        ...draft,
        message: await preparePrivateLinks(
          draft.message,
          currentUser ? entityRef(currentUser) : 'anonymous'
        )
      };
      if (generation !== loadGeneration) return;
      const created = await createThread(parent, {
        name: draft.name,
        content: parent.encryption_mode === 'e2ee' ? undefined : draft.message || undefined,
        type: draft.private ? 12 : parent.type === 5 ? 10 : 11,
        invitable: draft.private ? true : undefined
      });
      if (generation !== loadGeneration) return;
      let createdChannel: Channel = {
        ...created.channel,
        starter_message: created.starter_message ?? created.channel.starter_message
      };
      rememberThread(createdChannel);
      if (threadRequiresE2EEActivation(createdChannel)) {
        try {
          createdChannel = await activateRequiredThread(createdChannel, parent);
        } catch {
          // The detail view keeps replies disabled and retries activation on reload.
        }
      }
      window.location.assign(guildChannelPath(guild, createdChannel));
    } catch (caught) {
      if (generation === loadGeneration)
        error = userErrorMessage(caught, $t('ui_could_not_create_the_thread_try_again_0a22f785'));
    } finally {
      if (generation === loadGeneration) threadDirectoryBusy = false;
    }
  }

  async function createNativeThread(name: string, message: string) {
    if (!channel || !guild || !canCreateNativeThread || busy) return;
    if (uploads.some((item) => item.status === 'uploading')) {
      error = $t('ui_wait_for_attachments_to_finish_uploading_befo_0a46ee07');
      return;
    }
    const generation = loadGeneration;
    const encryptedParent = deferThreadStarterUntilE2EEActive(channel);
    const pendingUploads = [...uploads];
    const attachmentIds = pendingUploads.flatMap((item) =>
      item.status === 'ready' && item.attachmentId ? [item.attachmentId] : []
    );
    let createdChannel: Channel | null = null;
    busy = true;
    error = '';
    try {
      message = await preparePrivateLinks(
        message,
        currentUser ? entityRef(currentUser) : 'anonymous'
      );
      if (generation !== loadGeneration) return;
      const created = await createThread(channel, {
        name,
        content: encryptedParent ? undefined : message,
        type: channel.type === 5 ? 10 : 11,
        attachmentIds: encryptedParent ? undefined : attachmentIds
      });
      if (generation !== loadGeneration) return;
      createdChannel = {
        ...created.channel,
        starter_message: created.starter_message ?? created.channel.starter_message
      };
      rememberThread(createdChannel);
      if (encryptedParent) {
        createdChannel = await activateRequiredThread(createdChannel, channel);
        if (generation !== loadGeneration) return;
        const client = e2eeClient ?? (currentUser ? await initializeE2EE(currentUser) : null);
        if (!client) throw new Error($t('ui_encryption_is_unavailable_on_this_device_cc08d0c6'));
        e2eeClient = client;
        const encryptedUploads: Awaited<ReturnType<typeof uploadEncryptedChannelFile>>[] = [];
        for (const item of pendingUploads) {
          if (item.status !== 'ready') continue;
          encryptedUploads.push(await uploadEncryptedStarterFile(createdChannel, item));
          if (generation !== loadGeneration) return;
        }
        const manifests = encryptedUploads.map((item) => item.manifest);
        const encrypted = await client.encryptMessage(createdChannel, message, {
          attachments: manifests
        });
        const mentionUserIds = members
          .filter((member) => mentionsUser(message, member.user, localDomain))
          .map((member) => entityRef(member.user));
        await api(`/channels/${encodeURIComponent(entityRef(createdChannel))}/messages`, {
          method: 'POST',
          body: JSON.stringify({
            content: null,
            e2ee: encrypted,
            client_nonce: crypto.randomUUID(),
            attachment_ids: encryptedUploads.map((item) => item.ticket.id),
            mention_user_ids: [...new Set(mentionUserIds)]
          })
        });
      }
      clearSubmittedUploads(attachmentIds);
      content = '';
      composerCursor = 0;
      nativeThreadComposer = false;
      commandOptionValues = {};
      window.location.assign(guildChannelPath(guild, createdChannel));
    } catch (caught) {
      if (generation === loadGeneration) {
        error = createdChannel
          ? userErrorMessage(
              caught,
              $t('ui_the_encrypted_thread_was_created_but_its_firs_2e696324')
            )
          : userErrorMessage(caught, $t('ui_could_not_create_the_thread_try_again_0a22f785'));
      }
    } finally {
      if (generation === loadGeneration) busy = false;
    }
  }

  async function changeThreadMembership(joined: boolean) {
    if (!channel || !isThreadChannel(channel) || threadActionBusy) return;
    const target = channel;
    const member = currentThreadMember;
    const generation = loadGeneration;
    threadActionBusy = true;
    error = '';
    try {
      const notificationLevel = currentThreadNotificationLevel;
      await setThreadMembership(target, joined, notificationLevel);
      if (generation !== loadGeneration) return;
      rememberThread({
        ...target,
        member: joined ? { ...(member ?? {}), notification_level: notificationLevel } : null
      });
      const loaded = await fetchThreadMembers(target);
      if (generation === loadGeneration) threadMembers = loaded;
    } catch (caught) {
      if (generation !== loadGeneration) return;
      error = userErrorMessage(
        caught,
        joined
          ? $t('ui_could_not_join_this_thread_3e2e9288')
          : $t('ui_could_not_leave_this_thread_5eed10b0')
      );
    } finally {
      if (generation === loadGeneration) threadActionBusy = false;
    }
  }

  async function changeThreadNotifications(
    notificationLevel: NonNullable<ThreadMember['notification_level']>
  ) {
    if (
      !channel ||
      !isThreadChannel(channel) ||
      !currentThreadJoined ||
      channel.archived ||
      threadActionBusy
    )
      return;
    const target = channel;
    const member = currentThreadMember;
    const generation = loadGeneration;
    threadActionBusy = true;
    error = '';
    try {
      await setThreadMembership(target, true, notificationLevel);
      if (generation !== loadGeneration) return;
      rememberThread({
        ...target,
        member: { ...(member ?? {}), notification_level: notificationLevel }
      });
      const loaded = await fetchThreadMembers(target);
      if (generation === loadGeneration) threadMembers = loaded;
    } catch (caught) {
      if (generation !== loadGeneration) return;
      error = userErrorMessage(caught, $t('ui_could_not_update_thread_notifications_912a2dae'));
    } finally {
      if (generation === loadGeneration) threadActionBusy = false;
    }
  }

  async function updateCurrentThreadEncryption() {
    if (
      !channel ||
      !isThreadChannel(channel) ||
      !currentUser ||
      threadActionBusy ||
      (!canEnableThreadEncryption && !canRekeyThreadEncryption)
    )
      return;
    const target = channel;
    const user = currentUser;
    const rekey = canRekeyThreadEncryption;
    const warning =
      'Turn on end-to-end encryption for this thread? This is permanent and protects only new content; existing history stays readable to the server. Server search, link and GIF previews, server file previews, malware scanning, and PhotoDNA scanning will stop. Webhooks receive no access automatically; a server administrator must explicitly grant a verified webhook device future-only access, which stages a rekey and history floor. Participant-mode apps follow the same future-only admission rule. Notifications become generic, while participants, timing, and message-size metadata remain visible. Participant identities remain unverified until everyone compares the safety number through a separate trusted channel; repeat that comparison after membership or identity changes to detect key substitution by an actively malicious instance. Losing the synchronized account vault, all trusted local state, and the recovery backup loses encrypted history. Removed members, apps, and webhooks keep content they already received.';
    if (
      !(await confirmDialog({
        title: rekey ? 'Rotate encryption keys' : 'Enable end-to-end encryption',
        message: rekey ? $t('ui_create_fresh_encryption_keys_for_the_current__f01e2172') : warning,
        confirmLabel: rekey ? 'Rotate keys' : 'Enable encryption',
        wide: !rekey
      }))
    )
      return;
    if (!channel || !isThreadChannel(channel) || !currentUser || threadActionBusy) return;
    threadActionBusy = true;
    threadEncryptionBusy = true;
    threadEncryptionStatus = rekey
      ? 'Securing the current thread members…'
      : 'Turning on end-to-end encryption for new replies…';
    error = '';
    try {
      const client = e2eeClient ?? (await initializeE2EE(user));
      const updated = rekey
        ? await client.rekeyRoom(entityRef(target))
        : await client.activateRoom(entityRef(target));
      if (!rekey) acknowledgeEncryptedRoom(entityRef(user), entityRef(updated));
      e2eeClient = client;
      rememberThread(updated);
      e2eeSafetyNumber = await client.safetyNumber(updated).catch(() => '');
      threadEncryptionStatus = rekey
        ? 'Fresh encryption keys are active for the current thread members.'
        : 'End-to-end encryption is active for new replies.';
    } catch (caught) {
      const refreshed = await fetchChannel(entityRef(target)).catch(() => null);
      if (refreshed) rememberThread(refreshed);
      threadEncryptionStatus = rekey
        ? 'Encryption remains paused until the current members are secured.'
        : 'End-to-end encryption could not be activated.';
      error = userErrorMessage(caught, $t('ui_could_not_update_end_to_end_encryption_c95a10cb'));
    } finally {
      threadEncryptionBusy = false;
      threadActionBusy = false;
    }
  }

  async function patchCurrentThread(patch: {
    name?: string;
    archived?: boolean;
    locked?: boolean;
    invitable?: boolean;
    pinned?: boolean;
    applied_tag_ids?: string[];
  }) {
    if (!channel || !isThreadChannel(channel) || threadActionBusy) return false;
    const moderatorOnly = patch.locked !== undefined || patch.pinned !== undefined;
    if (moderatorOnly ? !canManageThreads : !canEditCurrentThread) return false;
    threadActionBusy = true;
    error = '';
    try {
      rememberThread(await updateThread(channel, patch));
      return true;
    } catch (caught) {
      error = userErrorMessage(caught, $t('ui_could_not_update_the_thread_try_again_26f0e2f6'));
      return false;
    } finally {
      threadActionBusy = false;
    }
  }

  async function changeThreadMember(userRef: string, joined: boolean) {
    if (
      !channel ||
      !isThreadChannel(channel) ||
      (joined ? !canInviteThreadMembers : !canRemoveThreadMembers) ||
      threadActionBusy
    )
      return;
    threadActionBusy = true;
    error = '';
    try {
      await setThreadMember(channel, userRef, joined);
      threadMembers = await fetchThreadMembers(channel);
    } catch (caught) {
      error = userErrorMessage(caught, $t('ui_could_not_update_the_thread_member_9315e445'));
    } finally {
      threadActionBusy = false;
    }
  }

  async function deleteCurrentThread() {
    if (
      !channel ||
      !isThreadChannel(channel) ||
      !parentChannel ||
      !guild ||
      !canManageThreads ||
      threadActionBusy
    )
      return;
    const label = isForumChannel(parentChannel) ? 'post' : 'thread';
    if (
      !(await confirmDialog({
        title: `Delete ${label}`,
        message: `Delete “${channel.name ?? label}”? This cannot be undone.`,
        confirmLabel: `Delete ${label}`,
        danger: true
      }))
    )
      return;
    if (
      !channel ||
      !isThreadChannel(channel) ||
      !parentChannel ||
      !guild ||
      !canManageThreads ||
      threadActionBusy
    )
      return;
    threadActionBusy = true;
    error = '';
    try {
      await api(`/channels/${encodeURIComponent(entityRef(channel))}`, { method: 'DELETE' });
      window.location.assign(guildChannelPath(guild, parentChannel));
    } catch (caught) {
      error = userErrorMessage(caught, `Could not delete the ${label}. Try again.`);
      threadActionBusy = false;
    }
  }

  function forgetConfirmedSends() {
    for (const message of messages) {
      if (message.client_nonce && !message.id.startsWith('pending-')) {
        pendingSends.delete(message.client_nonce);
      }
    }
  }

  function clearSubmittedUploads(attachmentIds: readonly string[]) {
    uploads = withoutSubmittedUploads(uploads, attachmentIds);
  }

  function clearSubmittedForumUploads(attachmentIds: readonly string[]) {
    forumUploads = withoutSubmittedUploads(forumUploads, attachmentIds);
  }

  $effect(() => {
    // The retained timeline can already be at the bottom when it becomes visible again.
    if (contentSafety.ready) untrack(acknowledgeLatestIfVisible);
  });

  function acknowledgeLatestIfVisible() {
    if (document.querySelector('dialog[open]')) return;
    if (manualUnreadPaused) return;
    if (
      document.visibilityState !== 'visible' ||
      !document.hasFocus() ||
      !timelineAtBottom ||
      hasLater ||
      jumpingHistory
    )
      return;
    for (let index = messages.length - 1; index >= 0; index -= 1) {
      const message = messages[index];
      if (!message.id.startsWith('pending-')) {
        void acknowledge(message);
        return;
      }
    }
  }

  async function sendProxyText() {
    const text = proxyText.trim();
    if (
      !proxyOnly ||
      busy ||
      !channelReady ||
      !channel ||
      !canSendMessages ||
      !text ||
      timeoutGuidance ||
      slowmodeRemaining > 0 ||
      messageCount(proxyText).overLimit ||
      channel.encryption_mode === 'e2ee'
    )
      return;
    const generation = loadGeneration;
    busy = true;
    error = '';
    try {
      const saved = await api<Message>(`/channels/${encodeURIComponent(channelId)}/messages`, {
        method: 'POST',
        body: JSON.stringify({ content: text, client_nonce: (proxyNonce ??= crypto.randomUUID()) })
      });
      if (generation !== loadGeneration) return;
      if (!saved.history_transient || !saved.id) throw new Error(historyUnavailable);
      proxyText = '';
      proxyNonce = undefined;
      // The POST can beat earlier checkpoints. Only a history page can
      // advance the visible and acknowledged cursor past those messages.
      refreshCheckpoint = true;
      if (channel.rate_limit_per_user > 0 && !canBypassSlowmode)
        startSlowmode(channel.rate_limit_per_user * 1000);
    } catch (caught) {
      if (generation === loadGeneration) error = userErrorMessage(caught, historyUnavailable);
    } finally {
      if (generation === loadGeneration) busy = false;
    }
  }

  async function send(retry?: PendingMessageSend) {
    if (proxyOnly) return;
    if (!retry && count.overLimit) return;
    if (!retry && /^\/spoiler$/i.test(content.trim())) {
      error = $t('spoilerEmpty');
      return;
    }
    const text = expandSpoilerCommand(content.trim());
    if (editingMessage && !retry) {
      if (channel?.archived) {
        error = $t('ui_archived_threads_cannot_be_edited_c4b03cbd');
        return;
      }
      if (!text || busy) return;
      const editing = editingMessage;
      const generation = loadGeneration;
      busy = true;
      try {
        const editBindings =
          channel?.encryption_mode === 'e2ee' ? encryptedMessageEditBindings(editing) : null;
        const encrypted =
          channel?.encryption_mode === 'e2ee'
            ? await (
                e2eeClient ?? (currentUser ? await initializeE2EE(currentUser) : null)
              )?.encryptMessage(channel, text, {
                operation: 'edit',
                targetMessage: entityRef(editing),
                attachments: editing.decrypted_attachments ?? [],
                ...(editBindings ?? {})
              })
            : null;
        if (channel?.encryption_mode === 'e2ee' && !encrypted)
          throw new Error($t('ui_encryption_is_unavailable_on_this_device_cc08d0c6'));
        const saved = await api<Message>(
          `/channels/${encodeURIComponent(channelId)}/messages/${encodeURIComponent(entityRef(editing))}`,
          {
            method: 'PATCH',
            body: JSON.stringify(encrypted ? { e2ee: encrypted } : { content: text })
          }
        );
        if (generation !== loadGeneration) return;
        reconcile(
          encrypted
            ? {
                ...saved,
                e2ee_verified: true,
                decrypted_content: text,
                decrypted_attachments: editing.decrypted_attachments ?? [],
                decrypted_allowed_mentions: editing.decrypted_allowed_mentions
              }
            : saved
        );
        finishEditing();
      } catch (caught) {
        if (generation === loadGeneration)
          error = userErrorMessage(caught, $t('ui_could_not_edit_the_message_try_again_ba5399d9'));
      } finally {
        if (generation === loadGeneration) busy = false;
      }
      return;
    }
    if (nativeThreadComposer && !retry) {
      const name =
        typeof commandOptionValues.name === 'string' ? commandOptionValues.name.trim() : '';
      const message =
        typeof commandOptionValues.message === 'string' ? commandOptionValues.message.trim() : '';
      if (!name || !message) return;
      await createNativeThread(name, message);
      return;
    }
    if (selectedApplicationCommand && !retry) {
      const selected = selectedApplicationCommand;
      if (
        !applicationCommandAllowedByChannelPermissions(
          selected,
          canUseApplicationCommands,
          canSendUserContextCommands
        )
      ) {
        error = $t('ui_you_do_not_have_permission_to_use_application_5f4e1182');
        return;
      }
      if (
        !commandOptionsComplete(selected, commandOptionValues) ||
        !channelReady ||
        !channel ||
        busy
      )
        return;
      if (channel.archived) {
        error = $t('ui_commands_are_unavailable_in_archived_threads_ac9c9c18');
        return;
      }
      const generation = loadGeneration;
      const commandAttachmentIds = commandAttachmentOptionIds(selected, commandOptionValues);
      busy = true;
      error = '';
      commandNotice = '';
      try {
        await createInteraction(
          await commandInteractionRequestContext(channel, selected, currentUser, e2eeClient),
          {
            ...applicationCommandRequestIdentity(selected),
            options: commandOptionPayload(selected, commandOptionValues)
          },
          channel.encryption_mode === 'e2ee'
            ? interactionFileEncryptionIntent(commandAttachmentIds, uploads)
            : {}
        );
        if (generation !== loadGeneration) return;
        clearSubmittedUploads(commandAttachmentIds);
        selectedApplicationCommand = null;
        commandOptionValues = {};
        content = '';
        commandNotice = `/${selected.name} sent to ${selected.application_name}.`;
      } catch (caught) {
        if (generation === loadGeneration)
          error = userErrorMessage(
            caught,
            $t('ui_the_bot_command_could_not_be_delivered_f00c1081')
          );
      } finally {
        if (generation === loadGeneration) busy = false;
      }
      return;
    }
    if (!retry && /^\/thread(?:\s|$)/i.test(text)) {
      if (!canCreateNativeThread) {
        error =
          channel?.encryption_mode === 'e2ee'
            ? 'Finish securing this channel before creating an encrypted thread.'
            : 'You do not have permission to create threads in this channel.';
        return;
      }
      const nativeThread = parseNativeThreadCommand(text);
      if (!nativeThread) {
        error = $t('ui_use_thread_with_both_name_and_message_options_a9158adc');
        return;
      }
      await createNativeThread(nativeThread.name, nativeThread.message);
      return;
    }
    const ttsInvocation = retry ? { matched: false, content: '' } : ttsCommand(text);
    const tts = retry?.tts ?? ttsInvocation.matched;
    if (!retry && ttsInvocation.matched && !ttsInvocation.content) {
      error = $t('ui_enter_a_message_after_tts_f057a42d');
      return;
    }
    if (tts) {
      if (!currentTtsPreferences().enabled) {
        error = $t('ui_enable_allow_playback_and_usage_of_tts_comman_204eb385');
        return;
      }
      if (!channel || !channelHasPermission(channel, Permission.SEND_TTS_MESSAGES)) {
        error = $t('ui_you_do_not_have_permission_to_send_text_to_sp_c75ad420');
        return;
      }
    }
    let outgoingText = tts ? (retry?.content ?? ttsInvocation.content) : text;
    const commandResolution =
      !retry && !tts
        ? resolveCommandInvocation(text, usableApplicationCommands)
        : { kind: 'none' as const };
    if (commandResolution.kind === 'ambiguous') {
      error = `More than one app provides /${commandResolution.commands[0]?.name ?? 'command'}. Choose the app from the command list or Apps launcher.`;
      return;
    }
    const invocation = commandResolution.kind === 'resolved' ? commandResolution : null;
    if (invocation) {
      if (!channelReady || !channel || busy) return;
      if (channel.archived) {
        error = $t('ui_commands_are_unavailable_in_archived_threads_ac9c9c18');
        return;
      }
      if (invocation.command.options?.length) {
        selectedApplicationCommand = invocation.command;
        nativeThreadComposer = false;
        commandOptionValues = {};
        content = '';
        composerCursor = 0;
        error = invocation.options.raw
          ? 'Choose the command options in the typed fields. Free-form command arguments are not sent.'
          : '';
        return;
      }
      const generation = loadGeneration;
      busy = true;
      error = '';
      commandNotice = '';
      try {
        await createInteraction(
          await commandInteractionRequestContext(
            channel,
            invocation.command,
            currentUser,
            e2eeClient
          ),
          {
            ...applicationCommandRequestIdentity(invocation.command),
            options: invocation.options
          }
        );
        if (generation !== loadGeneration) return;
        content = '';
        composerCursor = 0;
        commandNotice = `/${invocation.command.name} sent to ${invocation.command.application_name}.`;
        window.setTimeout(() => {
          if (generation === loadGeneration) commandNotice = '';
        }, 5000);
      } catch (caught) {
        if (generation === loadGeneration)
          error = userErrorMessage(
            caught,
            $t('ui_the_bot_command_could_not_be_delivered_f00c1081')
          );
      } finally {
        if (generation === loadGeneration) busy = false;
      }
      return;
    }
    if (!canSendMessages) {
      error = $t('ui_you_do_not_have_permission_to_send_messages_i_9fd7c47b');
      return;
    }
    if (!editingMessage && slowmodeRemaining > 0) return;
    if (busy || !channelReady || !channel) return;
    const privacyGeneration = loadGeneration;
    busy = true;
    try {
      outgoingText = await preparePrivateLinks(
        retry ? (retry.content ?? '') : outgoingText,
        currentUser ? entityRef(currentUser) : 'anonymous'
      );
      // Ask before the draft leaves the composer.
      if (publicTopicRef && privacyGeneration === loadGeneration)
        await publicPosting.prepare(publicTopicRef, 'reply');
    } catch (caught) {
      if (!(caught instanceof PublicPostCancelled)) throw caught;
      return;
    } finally {
      if (privacyGeneration === loadGeneration) busy = false;
    }
    if (privacyGeneration !== loadGeneration) return;
    const attachmentIds = retry
      ? retry.attachmentIds
      : uploads
          .filter((item) => item.status === 'ready' && item.attachmentId)
          .map((item) => item.attachmentId as string);
    if (!retry && uploads.some((item) => item.status === 'uploading')) return;
    let mentionUserIds: string[];
    let encryptedAllowedMentions: EncryptedAllowedMentions | null;
    let repliedUserRef: string | null;
    if (retry) {
      mentionUserIds = retry.mentionUserIds;
      encryptedAllowedMentions =
        retry.encryptedAllowedMentions ??
        (channel.encryption_mode === 'e2ee'
          ? {
              parse: ['everyone', 'roles', 'users'],
              users: [],
              roles: [],
              replied_user: retry.repliedUserRef !== null
            }
          : null);
      repliedUserRef = retry.repliedUserRef;
    } else {
      repliedUserRef =
        replyingMessage &&
        replyNotify &&
        (replyingMessage.author_id !== currentUser?.id ||
          replyingMessage.author_domain !== currentUser?.origin_domain)
          ? `${replyingMessage.author_id}@${replyingMessage.author_domain}`
          : null;
      if (channel.encryption_mode === 'e2ee') {
        encryptedAllowedMentions = {
          parse: ['everyone', 'roles', 'users'],
          users: [],
          roles: [],
          replied_user: repliedUserRef !== null
        };
        try {
          const intent = richMessageMentionIntent({
            content: outgoingText || null,
            components: [],
            allowed_mentions: encryptedAllowedMentions
          });
          mentionUserIds = expandedEncryptedGuildMentionRecipients(
            intent,
            members,
            guild?.roles ?? [],
            repliedUserRef,
            channelHasPermission(channel, Permission.MENTION_EVERYONE)
          );
        } catch (caught) {
          error = userErrorMessage(
            caught,
            $t('ui_encrypted_mentions_must_use_a_fully_qualified_a1d86c45')
          );
          return;
        }
      } else {
        encryptedAllowedMentions = null;
        mentionUserIds = [
          ...members
            .filter((member) => mentionsUser(outgoingText, member.user, localDomain))
            .map((member) => entityRef(member.user)),
          ...(repliedUserRef ? [repliedUserRef] : [])
        ].filter((value, index, values) => values.indexOf(value) === index);
      }
    }
    if (!retry && !outgoingText && !attachmentIds.length) return;
    const draft = retry
      ? { ...retry, content: outgoingText || null, encryptedAllowedMentions, repliedUserRef }
      : pendingMessageSend(
          outgoingText || null,
          attachmentIds,
          mentionUserIds,
          crypto.randomUUID(),
          replyingMessage ? entityRef(replyingMessage) : null,
          uploads.flatMap((item) => (item.encryptedManifest ? [item.encryptedManifest] : [])),
          tts,
          [],
          [],
          encryptedAllowedMentions,
          repliedUserRef
        );
    if (!draft.content && !draft.attachmentIds.length && !draft.stickerIds.length) {
      error = $t('ui_reattach_this_message_s_files_before_retrying_08c69cee');
      return;
    }
    const generation = loadGeneration;
    const routeChannel = channelId;
    const targetChannel = channel ? entityRef(channel) : channelId;
    const nonce = draft.clientNonce;
    error = '';
    pendingSends.set(nonce, draft);
    const existing = messages.find((message) => message.client_nonce === nonce);
    const optimistic: Message = existing
      ? { ...existing, pending: true, queued: false, failed: false }
      : {
          id: `pending-${nonce}`,
          origin_domain: '',
          channel_id: channel.id,
          channel_domain: channel.origin_domain,
          author_id: 'me',
          author_domain: currentUser?.origin_domain ?? localDomain,
          author: currentUser,
          content: draft.content,
          sticker_items: draft.stickerItems,
          tts: draft.tts,
          e2ee_verified: channel.encryption_mode === 'e2ee' ? true : undefined,
          decrypted_content: channel.encryption_mode === 'e2ee' ? draft.content : undefined,
          decrypted_attachments:
            channel.encryption_mode === 'e2ee' ? draft.encryptedAttachments : undefined,
          decrypted_allowed_mentions:
            channel.encryption_mode === 'e2ee'
              ? (draft.encryptedAllowedMentions ?? undefined)
              : undefined,
          message_type: 0,
          flags: 0,
          client_nonce: nonce,
          referenced_message_id:
            messages.find((item) =>
              draft.referencedMessageId
                ? matchesEntityRef(draft.referencedMessageId, item, localDomain)
                : false
            )?.id ?? null,
          referenced_message_domain:
            messages.find((item) =>
              draft.referencedMessageId
                ? matchesEntityRef(draft.referencedMessageId, item, localDomain)
                : false
            )?.origin_domain ?? null,
          mention_user_refs: [],
          edited_at: null,
          deleted_at: null,
          created_at: new Date().toISOString(),
          pending: true
        };
    setMessages(
      existing
        ? messages.map((message) => (message.client_nonce === nonce ? optimistic : message))
        : [...messages, optimistic].slice(-250)
    );
    if (!retry) {
      content = '';
      composerCursor = 0;
      replyingMessage = null;
      replyNotify = true;
    }
    busy = true;
    try {
      const encrypted =
        channel.encryption_mode === 'e2ee'
          ? await (
              e2eeClient ?? (currentUser ? await initializeE2EE(currentUser) : null)
            )?.encryptMessage(channel, draft.content ?? '', {
              attachments: draft.encryptedAttachments,
              mentionUserRefs: draft.mentionUserIds,
              repliedUserRef: draft.repliedUserRef,
              referencedMessageRef: draft.referencedMessageId,
              rich: {
                stickerItems: draft.stickerItems,
                tts: draft.tts,
                allowedMentions: draft.encryptedAllowedMentions ?? undefined
              }
            })
          : null;
      if (channel.encryption_mode === 'e2ee' && !encrypted)
        throw new Error($t('ui_encryption_is_unavailable_on_this_device_cc08d0c6'));
      const saved = await postInConversation((acknowledgement) =>
        api<Message | { status: 'queued'; client_nonce: string }>(
          `/channels/${encodeURIComponent(targetChannel)}/messages`,
          {
            method: 'POST',
            body: JSON.stringify({
              content: encrypted ? null : draft.content,
              e2ee: encrypted,
              client_nonce: nonce,
              attachment_ids: draft.attachmentIds,
              mention_user_ids: draft.mentionUserIds,
              referenced_message_id: draft.referencedMessageId,
              sticker_ids: encrypted ? [] : draft.stickerIds,
              tts: draft.tts,
              ...acknowledgement
            })
          }
        )
      );
      if (generation !== loadGeneration || routeChannel !== channelId) return;
      if ('status' in saved) {
        setMessages(
          messages.map((item) =>
            item.client_nonce === saved.client_nonce && item.pending
              ? { ...item, pending: false, queued: true }
              : item
          )
        );
        clearSubmittedUploads(draft.attachmentIds);
        if (channel.rate_limit_per_user > 0 && !canBypassSlowmode)
          startSlowmode(channel.rate_limit_per_user * 1000);
        return;
      }
      reconcile(
        encrypted
          ? {
              ...saved,
              e2ee_verified: true,
              decrypted_content: draft.content,
              decrypted_attachments: draft.encryptedAttachments,
              decrypted_allowed_mentions: draft.encryptedAllowedMentions ?? undefined,
              sticker_items: draft.stickerItems,
              tts: draft.tts
            }
          : saved
      );
      clearSubmittedUploads(draft.attachmentIds);
      if (channel.rate_limit_per_user > 0 && !canBypassSlowmode)
        startSlowmode(channel.rate_limit_per_user * 1000);
      await acknowledge(saved);
    } catch (caught) {
      if (generation !== loadGeneration || routeChannel !== channelId) return;
      const stillPending = messages.some((item) => item.client_nonce === nonce && item.pending);
      const slowmodeFailure = caught instanceof ApiError && caught.code === 'SLOWMODE_RATE_LIMITED';
      if (slowmodeFailure || caught instanceof PublicPostCancelled) {
        if (slowmodeFailure) {
          const retryAfter = Number(caught.detail.retry_after_ms);
          startSlowmode(
            Number.isFinite(retryAfter) ? retryAfter : channel.rate_limit_per_user * 1000
          );
        }
        pendingSends.delete(nonce);
        setMessages(
          existing
            ? messages.map((item) =>
                item.client_nonce === nonce ? { ...item, pending: false } : item
              )
            : messages.filter((item) => item.client_nonce !== nonce)
        );
        if (!retry && draft.content) {
          content = draft.tts ? `/tts ${draft.content}` : draft.content;
          composerCursor = content.length;
          replyingMessage = draft.referencedMessageId
            ? (messages.find((item) =>
                matchesEntityRef(draft.referencedMessageId ?? '', item, localDomain)
              ) ?? null)
            : null;
        }
        error = '';
        return;
      }
      const failure =
        caught instanceof ApiError ? messageSendFailure(caught.code, caught.detail) : undefined;
      setMessages(failPendingMessage(messages, nonce, failure));
      if (stillPending) {
        if (caught instanceof ApiError && caught.code === 'ATTACHMENT_ALREADY_USED') {
          pendingSends.set(nonce, discardAttachments(draft));
          clearSubmittedUploads(draft.attachmentIds);
          error = $t('ui_those_files_were_already_used_by_another_mess_12a34083');
        } else {
          error =
            failure?.reason ??
            userErrorMessage(caught, $t('ui_could_not_send_the_message_try_again_86b6cd6a'));
        }
      }
    } finally {
      if (generation === loadGeneration && routeChannel === channelId) busy = false;
    }
  }

  async function queueFiles(
    files: FileList | File[],
    commandTarget?: { path: string; fileTypes?: string[]; command: ApplicationCommand }
  ) {
    if (!channel || !canAttachFiles || busy || uploads.length >= 10) return;
    const target = entityRef(channel);
    const generation = loadGeneration;
    const routeChannel = channelId;
    for (const file of Array.from(files).slice(0, 10 - uploads.length)) {
      if (commandTarget && !fileUploadMatches(commandTarget.fileTypes, file.name, file.type)) {
        error = `“${file.name}” is not an accepted file type for this command option.`;
        continue;
      }
      const upload =
        channel.encryption_mode === 'e2ee' ? uploadEncryptedChannelFile : uploadChannelFile;
      uploadQueue.add(
        file,
        (progress, signal) => upload(target, file, progress, signal),
        () => generation === loadGeneration && routeChannel === channelId,
        (attachmentId) => {
          if (commandTarget && selectedApplicationCommand === commandTarget.command) {
            commandOptionValues = { ...commandOptionValues, [commandTarget.path]: attachmentId };
          }
        }
      );
    }
  }

  async function queueForumFiles(forum: Channel, files: FileList | File[]) {
    if (pendingEncryptedForumStarter) {
      forumError = $t('ui_finish_retrying_the_pending_encrypted_post_be_20690ee1');
      return;
    }
    if (
      forumPostBusy ||
      forumUploads.length >= 10 ||
      !isForumChannel(forum) ||
      !forumUploadTarget ||
      entityKey(forumUploadTarget) !== entityKey(forum) ||
      !channelHasPermission(forum, Permission.SEND_MESSAGES) ||
      !channelHasPermission(forum, Permission.ATTACH_FILES)
    )
      return;
    if (deferThreadStarterUntilE2EEActive(forum)) {
      forumError = '';
      forumUploads = [
        ...forumUploads,
        ...Array.from(files)
          .slice(0, 10 - forumUploads.length)
          .map((file) => ({
            key: crypto.randomUUID(),
            file,
            progress: 100,
            status: 'ready' as const
          }))
      ];
      return;
    }
    const target = entityRef(forum);
    const forumKey = entityKey(forum);
    const generation = loadGeneration;
    const routeChannel = channelId;
    for (const file of Array.from(files).slice(0, 10 - forumUploads.length)) {
      forumUploadQueue.add(
        file,
        (progress, signal) => uploadChannelFile(target, file, progress, signal),
        () =>
          generation === loadGeneration &&
          routeChannel === channelId &&
          Boolean(forumUploadTarget && entityKey(forumUploadTarget) === forumKey)
      );
    }
  }

  function removeUpload(key: string) {
    uploadQueue.remove(key);
  }

  function removeForumUpload(key: string) {
    if (pendingEncryptedForumStarter) {
      forumError = $t('ui_finish_retrying_the_pending_encrypted_post_be_20690ee1');
      return;
    }
    forumUploadQueue.remove(key);
  }

  function resetUploads() {
    uploadQueue.reset();
  }

  function resetForumUploads() {
    forumUploadQueue.reset();
  }

  function composerPaste(event: ClipboardEvent) {
    if (editingMessage) return;
    if (event.clipboardData?.files.length) void queueFiles(event.clipboardData.files);
  }

  function composerDrop(event: DragEvent) {
    event.preventDefault();
    if (editingMessage) return;
    if (event.dataTransfer?.files.length) void queueFiles(event.dataTransfer.files);
  }

  function announceTyping() {
    if (Date.now() - lastTypingAt < 8000) return;
    lastTypingAt = Date.now();
    const targetChannel = channel ? entityRef(channel) : channelId;
    void api(`/channels/${encodeURIComponent(targetChannel)}/typing`, { method: 'POST' }).catch(
      () => undefined
    );
  }

  function syncComposerCursor() {
    composerCursor = composerInput?.selectionStart ?? content.length;
  }

  function composerChanged() {
    syncComposerCursor();
    announceTyping();
  }

  function composerKeydown(event: KeyboardEvent) {
    if (autocomplete?.handleKeydown(event)) return;
    if (event.key === 'Escape' && editingMessage) {
      event.preventDefault();
      finishEditing();
      return;
    }
    if (event.key === 'ArrowUp' && !content && !event.shiftKey) {
      const own = messages.findLast(
        (message) =>
          !message.deleted_at &&
          !message.pending &&
          message.author_id === currentUser?.id &&
          message.author_domain === currentUser.origin_domain
      );
      if (own) {
        event.preventDefault();
        startEditing(own);
      }
      return;
    }
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      void send();
    }
  }

  function startEditing(message: Message) {
    if (message.e2ee && message.e2ee_verified !== true) {
      error = $t('ui_this_encrypted_message_is_unavailable_on_this_019dc894');
      return;
    }
    replyingMessage = null;
    if (!editingMessage) {
      composerDraftBeforeEdit = { content, cursor: composerCursor };
    }
    editingMessage = message;
    content = message.e2ee ? (message.decrypted_content ?? '') : (message.content ?? '');
    composerCursor = content.length;
    void tick().then(() => {
      composerInput?.focus();
      composerInput?.setSelectionRange(composerCursor, composerCursor);
    });
  }

  function startReply(message: Message) {
    if (!canSendMessages || timeoutGuidance) return;
    if (editingMessage) finishEditing();
    replyingMessage = message;
    replyNotify = Boolean(
      message.author &&
      (message.author.id !== currentUser?.id ||
        message.author.origin_domain !== currentUser?.origin_domain)
    );
    void tick().then(() => composerInput?.focus());
  }

  function cancelReply() {
    replyingMessage = null;
    replyNotify = true;
    void tick().then(() => composerInput?.focus());
  }

  async function loadPins() {
    if (!channel || !canReadMessageHistory) return;
    const target = channel;
    const client = e2eeClient;
    const generation = loadGeneration;
    pinsLoading = true;
    pinsError = '';
    const finishCounts = trackHistoryCounts();
    try {
      let loaded = await loadPinnedMessages(entityRef(target));
      if (generation !== loadGeneration) return;
      if (client && target.encryption_mode === 'e2ee')
        loaded = await decryptConversationMessages(client, target, loaded);
      if (generation !== loadGeneration) return;
      pinnedMessages = loaded;
    } catch (caught) {
      if (generation !== loadGeneration) return;
      pinsError = userErrorMessage(
        caught,
        $t('ui_could_not_load_pinned_messages_close_this_pan_7f16cd85')
      );
    } finally {
      finishCounts(pinnedMessages);
      if (generation === loadGeneration) pinsLoading = false;
    }
  }

  function togglePins() {
    if (!canReadMessageHistory) return;
    pinsOpen = !pinsOpen;
    if (pinsOpen) void loadPins();
  }

  async function togglePinnedMessage(
    message: Message,
    shouldPin: boolean,
    skipConfirmation = false
  ) {
    if (!channel || !canPinMessages) return;
    const targetChannelRef = entityRef(channel);
    if (
      !skipConfirmation &&
      !(await confirmDialog({
        title: shouldPin ? 'Pin message' : 'Unpin message',
        message: shouldPin
          ? $t('ui_pin_this_message_befe11f0')
          : $t('ui_unpin_this_message_27c1a290'),
        confirmLabel: shouldPin ? 'Pin' : 'Unpin',
        danger: !shouldPin
      }))
    )
      return;
    if (!channel || !canPinMessages || entityRef(channel) !== targetChannelRef) return;
    try {
      await api(messagePinPath(entityRef(channel), entityRef(message)), {
        method: shouldPin ? 'PUT' : 'DELETE'
      });
      pinnedMessages = shouldPin
        ? [message, ...pinnedMessages.filter((item) => entityKey(item) !== entityKey(message))]
        : pinnedMessages.filter((item) => entityKey(item) !== entityKey(message));
    } catch (caught) {
      error = userErrorMessage(
        caught,
        $t('ui_could_not_update_the_pinned_message_try_again_657d6df4')
      );
    }
  }

  async function toggleMessageReaction(message: Message, emoji: string, remove: boolean) {
    const canonical = canonicalReactionEmoji(emoji);
    if (!canonical) return;
    const emojiExists = messageReactionCount(message, canonical) > 0;
    if (channel?.archived || !channel || (!remove && !canAddReactions && !emojiExists)) return;
    const channelRef = entityRef(channel);
    const messageRef = entityRef(message);
    try {
      await api(
        remove
          ? ownReactionPath(channelRef, messageRef, canonical)
          : messageReactionsPath(channelRef, messageRef),
        remove
          ? { method: 'DELETE' }
          : { method: 'POST', body: JSON.stringify({ emoji: canonical }) }
      );
    } catch (caught) {
      error = userErrorMessage(caught, $t('ui_could_not_update_that_reaction_try_again_9ff32cc9'));
    }
  }

  function reconcileClearedReactions(
    target: { message_id: string; message_domain: string },
    emoji?: string
  ) {
    const patch = (item: Message) =>
      item.id === target.message_id && item.origin_domain === target.message_domain
        ? applyReactionClear(item, emoji)
        : item;
    setMessages(messages.map(patch));
    pinnedMessages = pinnedMessages.map(patch);
    if (
      channel?.starter_message &&
      channel.starter_message.id === target.message_id &&
      channel.starter_message.origin_domain === target.message_domain
    ) {
      rememberThread({
        ...channel,
        starter_message: applyReactionClear(channel.starter_message, emoji)
      });
    }
  }

  async function clearMessageReactions(message: Message, emoji?: string) {
    if (
      !channel ||
      channel.archived ||
      !channelHasPermission(channel, Permission.MANAGE_MESSAGES)
    ) {
      throw new Error($t('ui_you_need_manage_messages_permission_to_clear__203214b3'));
    }
    await api(reactionClearPath(entityRef(channel), entityRef(message), emoji), {
      method: 'DELETE'
    });
    reconcileClearedReactions(
      { message_id: message.id, message_domain: message.origin_domain },
      emoji
    );
  }

  function jumpToPinnedMessage(message: Message) {
    pinsOpen = false;
    jumpToMessageReference(entityRef(message));
  }

  function jumpToMessageReference(reference: string | Message) {
    const target = typeof reference === 'string' ? reference : entityRef(reference);
    const element = document.getElementById(`message-${target}`);
    if (element) {
      element.scrollIntoView({ block: 'center', behavior: 'smooth' });
      return;
    }
    const url = new URL(window.location.href);
    url.searchParams.set('around', target);
    window.location.assign(url);
  }

  function jumpToReply(message: Message) {
    const target = messageReferenceTarget(message);
    if (!target) return;
    const reference = entityRef(target);
    if (
      guild &&
      target.channel_id &&
      target.channel_domain &&
      !matchesEntityRef(
        channelId,
        {
          id: target.channel_id,
          origin_domain: target.channel_domain
        },
        localDomain
      )
    ) {
      const destination = guildChannelPath(guild, {
        id: target.channel_id,
        origin_domain: target.channel_domain
      });
      window.location.assign(`${destination}?${new URLSearchParams({ around: reference })}`);
      return;
    }
    jumpToMessageReference(reference);
  }

  function finishEditing() {
    const draft = composerDraftBeforeEdit;
    editingMessage = null;
    composerDraftBeforeEdit = null;
    content = draft?.content ?? '';
    composerCursor = Math.min(draft?.cursor ?? content.length, content.length);
    void tick().then(() => {
      composerInput?.focus();
      composerInput?.setSelectionRange(composerCursor, composerCursor);
    });
  }

  async function deleteMessage(message: Message) {
    const generation = loadGeneration;
    const routeChannel = channelId;
    try {
      await api(
        `/channels/${encodeURIComponent(routeChannel)}/messages/${encodeURIComponent(entityRef(message))}`,
        { method: 'DELETE' }
      );
      if (generation !== loadGeneration || routeChannel !== channelId) return;
      evictDeletedMessages(new SvelteSet([entityKey(message)]));
      setMessages(
        messages.map((item) =>
          entityKey(item) === entityKey(message) ? tombstoneMessage(item) : item
        )
      );
      if (editingMessage && entityKey(editingMessage) === entityKey(message)) finishEditing();
    } catch (caught) {
      if (generation !== loadGeneration || routeChannel !== channelId) return;
      error = userErrorMessage(caught, $t('ui_could_not_delete_the_message_try_again_82b44f9f'));
    }
  }

  let headerNotificationModalOpen = $state(false);
  let headerPrivacyModalOpen = $state(false);
  let markingGuildHeaderRead = $state(false);

  async function markCurrentGuildRead() {
    if (!guild || markingGuildHeaderRead || !guildHasAnyUnreadOrMention(readStates, guild)) return;
    markingGuildHeaderRead = true;
    try {
      await markConversationsRead({ guild: entityKey(guild) });
    } catch (caught) {
      error = userErrorMessage(caught, $t('guild_mark_read_failed'));
    } finally {
      markingGuildHeaderRead = false;
    }
  }

  async function messageUser(user: UserSummary): Promise<string | void> {
    if (currentUser && entityKey(user) === entityKey(currentUser)) return;
    if (user.profile_resolved === false) return;
    const generation = loadGeneration;
    const routeGuild = guildId;
    const routeChannel = channelId;
    const stillCurrent = () =>
      generation === loadGeneration && routeGuild === guildId && routeChannel === channelId;
    const fromOpenPopover = () => Boolean(profile && entityKey(profile.user) === entityKey(user));
    try {
      const opened = await api<
        import('$lib/chat/types').Channel | { status: 'queued'; operation_id: string }
      >('/users/@me/channels', {
        method: 'POST',
        body: JSON.stringify({ handle: user.handle })
      });
      if (!stillCurrent()) return;
      if ('status' in opened) {
        const queuedMessage = $t('ui_the_direct_message_request_is_queued_with_the_9b04c789');
        if (fromOpenPopover()) return queuedMessage;
        error = queuedMessage;
        return;
      }
      profile = null;
      window.location.assign(directMessagePath(opened));
    } catch (caught) {
      if (!stillCurrent()) return;
      const failureMessage = userErrorMessage(
        caught,
        $t('ui_could_not_open_a_direct_message_try_again_a1c9415b')
      );
      if (fromOpenPopover()) return failureMessage;
      error = failureMessage;
    }
  }

  async function messageAuthor(message: Message) {
    if (message.author) await messageUser(message.author);
  }

  function retryMessage(message: Message) {
    editingMessage = null;
    composerDraftBeforeEdit = null;
    if (message.delivery_status === 'failed') {
      if (message.sticker_items?.length) {
        void send(
          pendingMessageSend(
            null,
            [],
            [],
            crypto.randomUUID(),
            null,
            [],
            false,
            message.sticker_items.map((item) => `${item.id}@${item.origin_domain}`),
            message.sticker_items
          )
        );
        return;
      }
      content =
        message.tts && message.content ? `/tts ${message.content}` : (message.content ?? '');
      composerCursor = content.length;
      if (!content) error = $t('ui_reattach_this_message_s_files_before_sending__604937ac');
      void tick().then(() => composerInput?.focus());
      return;
    }
    let draft = message.client_nonce ? pendingSends.get(message.client_nonce) : undefined;
    if (draft && !draft.attachmentIds.length) {
      const replacements = uploads
        .filter((upload) => upload.status === 'ready' && upload.attachmentId)
        .map((upload) => upload.attachmentId as string);
      if (replacements.length) {
        draft = pendingMessageSend(
          draft.content,
          replacements,
          draft.mentionUserIds,
          draft.clientNonce,
          draft.referencedMessageId,
          draft.encryptedAttachments,
          draft.tts,
          draft.stickerIds,
          draft.stickerItems,
          draft.encryptedAllowedMentions,
          draft.repliedUserRef
        );
        pendingSends.set(draft.clientNonce, draft);
      }
    }
    if (!draft) {
      content =
        message.tts && message.content ? `/tts ${message.content}` : (message.content ?? '');
      composerCursor = content.length;
      if (!content) error = $t('ui_reattach_this_message_s_files_before_retrying_08c69cee');
      void tick().then(() => composerInput?.focus());
      return;
    }
    void send(draft);
  }

  function chooseCompletion(completion: Completion) {
    if (!completionQuery) return;
    if (completion.kind === 'application-command') {
      const commandName = completion.value.replace(/^\//, '');
      if (commandName === 'thread' && canCreateNativeThread) {
        nativeThreadComposer = true;
        selectedApplicationCommand = null;
        commandOptionValues = {};
        content = '';
        composerCursor = 0;
        return;
      }
      const selected = applicationCommandByIdentity(
        usableApplicationCommands,
        completion.applicationCommand
      );
      if (selected) {
        selectApplicationCommand(selected);
        return;
      }
    }
    const cursor = completionQuery.start + completion.value.length + 1;
    content = replaceCompletion(content, completionQuery, completion.value);
    composerCursor = cursor;
    void tick().then(() => {
      composerInput?.focus();
      composerInput?.setSelectionRange(cursor, cursor);
    });
  }

  setContext<MessageActions>(messageActions, {
    get commands() {
      return !busy &&
        !editingMessage &&
        !nativeThreadComposer &&
        !channel?.archived &&
        !content.trim() &&
        !selectedApplicationCommand &&
        channelReady
        ? usableApplicationCommands
        : [];
    },
    start(command, values) {
      if (!this.commands.includes(command)) return;
      selectApplicationCommand(command);
      commandOptionValues = values;
    },
    get channels() {
      return (guild?.channels ?? []).filter((c) =>
        channelHasPermission(c, Permission.VIEW_CHANNEL)
      );
    },
    get canModerate() {
      return Boolean(channel && channelHasPermission(channel, Permission.MANAGE_MESSAGES));
    },
    openChannel(target) {
      if (guild) window.location.assign(guildChannelPath(guild, target));
    },
    pageAvailable(destination) {
      return destination === 'browse' || onboardingPanel?.pageAvailable(destination) === true;
    },
    navigate(destination) {
      if (destination === 'browse') {
        showAllOnboardingChannels = true;
        if (window.matchMedia('(max-width:740px)').matches) void openMobileNavigation();
        else
          void tick().then(() => document.querySelector<HTMLElement>('.channel-tree a')?.focus());
      } else onboardingPanel?.openPage(destination);
    }
  });
  function selectApplicationCommand(command: ApplicationCommand) {
    if (
      !applicationCommandAllowedByChannelPermissions(
        command,
        canUseApplicationCommands,
        canSendUserContextCommands
      )
    )
      return;
    selectedApplicationCommand = command;
    nativeThreadComposer = false;
    commandOptionValues = {};
    content = '';
    composerCursor = 0;
    error = '';
    gifPickerOpen = false;
    emojiPickerOpen = false;
  }

  function cancelCommandComposer() {
    nativeThreadComposer = false;
    selectedApplicationCommand = null;
    commandOptionValues = {};
    content = '';
    composerCursor = 0;
    void tick().then(() => composerInput?.focus());
  }

  async function createPollMessage(poll: PollCreatePayload) {
    const target = channel;
    if (!target || !canCreatePoll) {
      throw new Error($t('ui_polls_are_unavailable_in_this_channel_0068e074'));
    }
    const generation = loadGeneration;
    const client =
      target.encryption_mode === 'e2ee'
        ? (e2eeClient ?? (currentUser ? await initializeE2EE(currentUser) : null))
        : null;
    const encrypted = client
      ? await client.encryptMessage(target, '', { rich: { poll: { ...poll } } })
      : null;
    if (target.encryption_mode === 'e2ee' && !encrypted) {
      throw new Error($t('ui_encryption_is_unavailable_on_this_device_cc08d0c6'));
    }
    const saved = await postInConversation((acknowledgement) =>
      api<Message>(`/channels/${encodeURIComponent(entityRef(target))}/messages`, {
        method: 'POST',
        body: JSON.stringify(encrypted ? { e2ee: encrypted } : { poll, ...acknowledgement })
      })
    );
    if (generation !== loadGeneration) return;
    const verified = client
      ? (await decryptConversationMessages(client, target, [saved]))[0]
      : saved;
    if (!verified || (client && !verified.poll)) {
      throw new Error($t('ui_the_encrypted_poll_could_not_be_verified_loca_d68383d9'));
    }
    reconcile(verified);
    pollDialogOpen = false;
    if (target.rate_limit_per_user > 0 && !canBypassSlowmode)
      startSlowmode(target.rate_limit_per_user * 1000);
    await acknowledge(verified);
  }

  function requestForward(message: Message) {
    const unavailable = forwardUnavailableReason(message);
    if (unavailable) {
      error = unavailable;
      return;
    }
    forwardingMessage = message;
  }

  async function submitForward(targets: Channel[], note: string) {
    const source = forwardingMessage;
    if (!source) return;
    const sourceChannel = channel;
    if (!sourceChannel) return;
    if (!currentUser) throw new Error($t('ui_your_forwarding_identity_is_unavailable_8571701f'));
    const requiresEncryption = targets.some((target) => target.encryption_mode === 'e2ee');
    const client = requiresEncryption
      ? (e2eeClient ?? (currentUser ? await initializeE2EE(currentUser) : null))
      : e2eeClient;
    if (requiresEncryption && !client) {
      throw new Error($t('ui_encryption_is_unavailable_for_a_selected_dest_e5fed7d6'));
    }
    if (client && !e2eeClient) e2eeClient = client;
    const result = await executePreparedForward({
      source,
      sourceChannel,
      destinations: targets,
      requesterRef: entityRef(currentUser),
      note,
      e2eeClient: client
    });
    if (!result.forwards.length) {
      throw new Error($t('ui_the_message_could_not_be_forwarded_to_any_sel_93c4be17'));
    }
    if (channel) {
      for (const forwarded of result.forwards) {
        if (forwarded.destination_channel_ref !== entityRef(channel)) continue;
        reconcile(forwarded.message);
        await acknowledge(forwarded.message);
      }
    }
    forwardingMessage = null;
    commandNotice = result.failures.length
      ? `Forwarded to ${result.forwards.length} destination${result.forwards.length === 1 ? '' : 's'}; ${result.failures.length} failed.`
      : `Message forwarded to ${result.forwards.length} destination${result.forwards.length === 1 ? '' : 's'}.`;
  }

  async function publishMessage(message: Message) {
    const targetChannel = channel;
    if (!targetChannel || !canPublishMessage(message) || publishingMessageRef) return;
    const generation = loadGeneration;
    const messageRef = entityRef(message);
    publishingMessageRef = messageRef;
    error = '';
    commandNotice = '';
    try {
      const published = await publishAnnouncementMessage(targetChannel, message);
      if (generation !== loadGeneration || !matchesEntityRef(channelId, targetChannel, localDomain))
        return;
      reconcile(published);
      commandNotice = $t('ui_message_published_to_this_announcement_channe_d71e0f0e');
    } catch (caught) {
      if (generation !== loadGeneration) return;
      error = userErrorMessage(
        caught,
        $t('ui_could_not_publish_this_message_check_your_ann_3f5812f8')
      );
    } finally {
      if (generation === loadGeneration && publishingMessageRef === messageRef)
        publishingMessageRef = null;
    }
  }

  async function executeContextCommand(command: ApplicationCommand, target: Message | UserSummary) {
    const targetChannel = channel;
    if (!targetChannel) return;
    if (
      !applicationCommandAllowedByChannelPermissions(
        command,
        canUseApplicationCommands,
        canSendUserContextCommands
      )
    ) {
      error = $t('ui_this_guild_installed_command_is_unavailable_i_d1a1b2fe');
      return;
    }
    error = '';
    try {
      await createInteraction(
        await commandInteractionRequestContext(targetChannel, command, currentUser, e2eeClient),
        {
          ...applicationCommandRequestIdentity(command),
          target_ref: entityRef(target)
        }
      );
      if (currentUser) rememberAppContextCommand(entityRef(currentUser), command);
      commandNotice = `${command.name} sent to ${command.application_name}.`;
    } catch (caught) {
      error = userErrorMessage(
        caught,
        $t('ui_the_context_command_could_not_be_delivered_453eca35')
      );
    }
  }

  async function componentInteractionRequest(
    applicationRef: string,
    integrationType?: ApplicationCommand['integration_type'] | null
  ) {
    const targetChannel = channel;
    if (!targetChannel) throw new Error($t('ui_this_channel_is_no_longer_available_d7e0f160'));
    if (!applicationIntegrationAllowedByUsePermission(integrationType, canUseApplicationCommands)) {
      throw new Error($t('ui_this_guild_installed_app_control_is_unavailab_a3e70a0f'));
    }
    if (targetChannel.encryption_mode !== 'e2ee') {
      return { channelRef: entityRef(targetChannel), applicationRef };
    }
    const authority = installationEligibleApplicationCommands.find(
      (command) =>
        command.application_ref === applicationRef &&
        (!integrationType || command.integration_type === integrationType)
    );
    if (!authority) {
      throw new Error($t('ui_refresh_this_channel_before_using_this_encryp_caa8a64d'));
    }
    return commandInteractionRequestContext(targetChannel, authority, currentUser, e2eeClient);
  }

  async function autocompleteCommandOption(
    option: ApplicationCommandOption,
    value: string,
    generation: number,
    path: string
  ) {
    const selected = selectedApplicationCommand;
    const targetChannel = channel;
    if (
      !selected ||
      !targetChannel ||
      !option.autocomplete ||
      !applicationCommandAllowedByChannelPermissions(
        selected,
        canUseApplicationCommands,
        canSendUserContextCommands
      )
    )
      return [];
    const options = commandOptionPayload(selected, {
      ...commandOptionValues,
      [path]: value
    });
    const attachmentIds = commandAttachmentOptionIds(selected, {
      ...commandOptionValues,
      [path]: value
    });
    return requestCommandAutocomplete(
      await commandInteractionRequestContext(targetChannel, selected, currentUser, e2eeClient),
      {
        ...applicationCommandRequestIdentity(selected),
        interaction_type: 'autocomplete',
        options,
        focused_option: path,
        autocomplete_generation: generation
      },
      targetChannel.encryption_mode === 'e2ee'
        ? interactionFileEncryptionIntent(attachmentIds, uploads)
        : {}
    );
  }

  async function jumpHistory(reference: string | null) {
    manualUnreadPaused = false;
    if (!channel || jumpingHistory || loadingEarlier || loadingLater) return;
    const targetChannel = channel;
    const generation = loadGeneration;
    jumpingHistory = true;
    const finishCounts = trackHistoryCounts();
    try {
      const page = await loadMessageHistory(entityRef(targetChannel), reference);
      let history = page.messages;
      if (generation !== loadGeneration) return;
      if (targetChannel.encryption_mode === 'e2ee' && e2eeClient)
        history = await decryptConversationMessages(e2eeClient, targetChannel, history);
      if (generation !== loadGeneration) return;
      historyTarget = reference;
      checkpointRetry = null;
      missedCheckpoint = false;
      initialSavedPosition = null;
      if (reference === null && activeReadingKey) {
        saveReadingPosition(activeReadingKey, bottomReadingPosition());
      }
      timelineAtBottom = false;
      const boundary = guildHistoryBoundary(history, Boolean(reference));
      hasEarlier = boundary.hasEarlier;
      historyGap = boundary.unavailable;
      laterHistoryGap = false;
      hasLater = page.hasLater;
      setMessages(history.sort(compareMessages));
      historyRevision += 1;
    } catch (caught) {
      if (generation !== loadGeneration) return;
      if (
        historyGap &&
        caught instanceof ApiError &&
        caught.code === 'FEDERATED_GUILD_HISTORY_UNAVAILABLE'
      )
        return;
      error = userErrorMessage(caught, 'Could not load message history. Try again.');
    } finally {
      finishCounts(messages);
      if (generation === loadGeneration) jumpingHistory = false;
    }
  }

  function acknowledgeVisible(key: string) {
    if (document.querySelector('dialog[open]')) return;
    if (manualUnreadPaused) return;
    if (
      !channelReady ||
      jumpingHistory ||
      document.visibilityState !== 'visible' ||
      !document.hasFocus()
    )
      return;
    const message = messages.find((item) => `message:${entityKey(item)}` === key);
    if (!message || message.id.startsWith('pending-')) return;
    const state = currentReadState;
    if (
      state?.read_message_id &&
      state.read_message_domain &&
      compareEntityRefs(message, {
        id: state.read_message_id,
        origin_domain: state.read_message_domain
      }) <= 0
    )
      return;
    void acknowledge(message);
  }

  function timelineBottomChanged(value: boolean) {
    timelineAtBottom = value;
    if (value) acknowledgeLatestIfVisible();
  }

  function handleReadingPositionChange(
    position: SavedReadingPosition,
    key: string | null,
    revision: number | null = null
  ) {
    if (
      !key ||
      (key === activeReadingKey &&
        (!channelReady || jumpingHistory || (revision !== null && revision !== historyRevision)))
    )
      return;
    saveReadingPosition(key, position);
  }
</script>

{#if reportTarget}
  <ContentReportDialog
    title={$t('report_forum_post')}
    name={reportTarget.name}
    target={{ type: 'forum_post', ref: reportTarget.ref }}
    onClose={(submitted) => {
      if (submitted && reportTarget) {
        reportedRef = reportTarget.ref;
        saveNotice = $t('report_submitted');
      }
      reportTarget = null;
    }}
  />
{/if}

<Toast message={saveNotice} onDismiss={() => (saveNotice = '')} />

<!-- eslint-disable svelte/no-navigation-without-resolve -- route helpers resolve the typed template before substituting encoded parameters -->

<svelte:head
  ><title
    >{$t('ui_value0_kaede_chat_4bf52868', { value0: String(channel?.name ?? 'Channel') })}</title
  ></svelte:head
>
<svelte:window
  onclick={(event) => {
    closeChannelMenu(false);
    closeVoiceMemberMenu();
    if (guildNameMenu?.open && !guildNameMenu.contains(event.target as Node)) {
      guildNameMenu.open = false;
    }
  }}
  onkeydown={(event) => {
    if (guildNameMenu?.open && event.key === 'Escape') {
      event.preventDefault();
      guildNameMenu.open = false;
      guildNameMenu.querySelector<HTMLElement>('summary')?.focus();
      return;
    }
    if (announcementFollowOpen && event.key === 'Escape') {
      event.preventDefault();
      announcementFollowOpen = false;
      return;
    }
    if (moderationDialog && event.key === 'Escape') {
      event.preventDefault();
      closeModerationDialog();
      return;
    }
    if (channelDeleteTarget) {
      channelDeleteDialogKeydown(event);
      return;
    }
    if (channelDialogOpen) {
      channelDialogKeydown(event);
      return;
    }
    if (channelMenu) {
      channelMenuKeydown(event);
      return;
    }
    if (mobileNavigationOpen) {
      mobileNavigationKeydown(event);
      return;
    }
  }}
/>

<InCallSettings onOpen={() => closeMobileNavigation(false)} />

{#if mobileNavigationOpen}
  <button
    class="mobile-sidebar-backdrop"
    type="button"
    aria-label={$t('ui_close_guild_navigation_67d820aa')}
    onclick={() => closeMobileNavigation()}
  ></button>
{/if}

{#snippet voiceMembers(target: Channel)}
  {#if isVoiceLikeChannel(target)}
    {@const voiceKey = entityKey(target)}
    {#if occupantsFor(target).length}
      <div class="voice-channel-members" aria-label={`People in ${target.name}`}>
        {#each occupantsFor(target) as occupant (occupant.identity)}
          {@const voiceMember = memberFor(occupant.user_id, occupant.user_domain)}
          {#if voiceMember}
            <button
              type="button"
              draggable={canMoveVoiceMember(voiceMember.user, target) && !voiceModerationBusy}
              title={`${userDisplayName(voiceMember.user)}${occupant.self_mute || occupant.server_mute ? $t('ui_muted_6467192d') : ''}`}
              ondragstart={(event) =>
                voiceMemberDragStart(event, occupant, voiceMember.user, target)}
              ondragend={voiceMemberDragEnd}
              oncontextmenu={(event) =>
                openVoiceMemberMenu(event, occupant, voiceMember.user, target)}
              onclick={(event) => openProfile(voiceMember.user, event)}
              onpointerenter={(event) => {
                if (event.pointerType !== 'touch') hoveredVoiceMember = occupant.identity;
              }}
              onpointerleave={() => {
                hoveredVoiceMember = null;
              }}
            >
              <span class="voice-member-avatar">
                {#if voiceMember.user.avatar_hash}
                  <AnimatedAssetImage
                    src={assetUrl(voiceMember.user.avatar_hash, 'thumbnail_128', voiceMember.user)}
                    kind="member-avatar"
                    hovered={hoveredVoiceMember === occupant.identity}
                  />
                {:else}
                  {(voiceMember.nickname ?? userDisplayName(voiceMember.user))
                    .slice(0, 1)
                    .toUpperCase()}
                {/if}
                <i class={`presence-dot presence-${presenceFor(voiceMember.user)}`}></i>
              </span>
              <span>{voiceMember.nickname ?? userDisplayName(voiceMember.user)}</span>
              {#if occupant.self_mute || occupant.server_mute}<Icon
                  name="microphone-off"
                  size={13}
                />{/if}
              {#if occupant.self_deaf || occupant.server_deaf}<span
                  class="voice-state-icon"
                  aria-label={$t('ui_deafened_38f36f42')}
                  title={$t('ui_deafened_38f36f42')}><Icon name="headphones-off" size={13} /></span
                >{/if}
            </button>
          {/if}
        {/each}
      </div>
    {/if}
    {#if voiceOccupancyErrors[voiceKey]}
      <div class="voice-roster-health" role="status">
        <span title={voiceOccupancyErrors[voiceKey]}>{voiceOccupancyErrors[voiceKey]}</span>
        <button
          type="button"
          disabled={voiceOccupancyLoading[voiceKey]}
          onclick={() => void loadVoiceOccupancy([target], loadGeneration)}
        >
          {voiceOccupancyLoading[voiceKey] ? $t('ui_retrying_a16c8b1c') : $t('ui_retry_942087cc')}
        </button>
      </div>
    {/if}
  {/if}
{/snippet}

{#snippet applicationCommandFields(command: ApplicationCommand)}
  <CommandOptionComposer
    commandName={command.name}
    commandDisplayName={localizedCommandName(command)}
    applicationName={command.application_name}
    options={command.options ?? []}
    values={commandOptionValues}
    guildRef={guild ? entityRef(guild) : null}
    roles={guild?.roles ?? []}
    channels={guild?.channels ?? []}
    attachments={uploads.flatMap((upload) =>
      upload.status === 'ready' && upload.attachmentId
        ? [
            {
              id: upload.attachmentId,
              label: upload.file.name,
              filename: upload.file.name,
              contentType: upload.file.type
            }
          ]
        : []
    )}
    disabled={busy}
    onValueChange={(name, value) =>
      (commandOptionValues = { ...commandOptionValues, [name]: value })}
    onAttachmentFiles={(option, path, files) =>
      void queueFiles(files, {
        path,
        fileTypes: option.file_types,
        command
      })}
    onAutocomplete={autocompleteCommandOption}
    onSubmit={() => void send()}
    onCancel={cancelCommandComposer}
  />
{/snippet}

<main class:member-roster-visible={memberRosterOpen} class="chat-app">
  <GuildRail
    {guilds}
    homeHref={resolve('home')}
    {homeUnreadCount}
    guildHref={(target) =>
      channel && guild && entityKey(target) === entityKey(guild)
        ? guildChannelPath(guild, channel)
        : guildLandingPath(target, draftAccount)}
    mentionCount={(item) => guildMentionCount(readStates, item)}
    hasUnread={(item) => guildHasUnread(readStates, item, browserNotifications.isGuildMuted(item))}
    canMarkRead={(item) => guildHasAnyUnreadOrMention(readStates, item)}
    activeGuildKey={guild ? entityKey(guild) : null}
  />
  <aside
    bind:this={mobileNavigationDrawer}
    class:mobile-open={mobileNavigationOpen}
    class="channel-sidebar"
    id="guild-channel-navigation"
    role={mobileNavigationOpen ? 'dialog' : undefined}
    aria-modal={mobileNavigationOpen ? 'true' : undefined}
    aria-label={$t('ui_guild_navigation_ba0cdc58')}
  >
    <header>
      {#if guildBannerUrl}
        {#key guildBannerUrl}
          <img
            class="guild-sidebar-banner"
            src={guildBannerUrl}
            alt=""
            onerror={(event) => event.currentTarget.setAttribute('hidden', '')}
          />
        {/key}
      {/if}
      <div class="sidebar-heading">
        <div>
          <p>{$t('ui_guild_298ffc49')}</p>
          {#if guild}
            <details bind:this={guildNameMenu} class="guild-name-menu">
              <summary>
                <span>{guild.name}</span>
                <Icon name="chevron-down" size={16} />
              </summary>
              <div class="guild-name-menu-panel">
                <button
                  type="button"
                  disabled={markingGuildHeaderRead ||
                    !guildHasAnyUnreadOrMention(readStates, guild)}
                  onclick={(event) => {
                    event.currentTarget.closest('details')?.removeAttribute('open');
                    void markCurrentGuildRead();
                  }}
                >
                  <Icon name="check" size={17} />{$t('chat_mark_server_read')}
                </button>
                <button
                  type="button"
                  onclick={(event) => {
                    event.currentTarget.closest('details')?.removeAttribute('open');
                    headerNotificationModalOpen = true;
                  }}
                >
                  <Icon name="bell" size={17} />{$t('guild_notification_settings_action')}
                </button>
                <button
                  type="button"
                  onclick={(event) => {
                    event.currentTarget.closest('details')?.removeAttribute('open');
                    headerPrivacyModalOpen = true;
                  }}
                >
                  <Icon name="lock" size={17} />{$t('guild_privacy_settings_action')}
                </button>
                {#if canCreateScheduledEvents}
                  <button
                    type="button"
                    onclick={(event) => {
                      event.currentTarget.closest('details')?.removeAttribute('open');
                      void openScheduledEvents(true);
                    }}
                  >
                    <Icon name="clock" size={17} />{$t('ui_create_event_7a9f7d42')}
                  </button>
                {/if}
                <a
                  href={resolveApplicationDirectoryPath(
                    directoryEntryPath(`${page.url.pathname}${page.url.search}${page.url.hash}`)
                  )}
                  onclick={(event) => {
                    event.currentTarget.closest('details')?.removeAttribute('open');
                    closeMobileNavigation(false);
                  }}
                >
                  <Icon name="sparkles" size={17} />{$t('ui_app_directory_a9c3e633')}
                </a>
                <a
                  href={guildSettingsPath(guild)}
                  onclick={(event) => {
                    event.currentTarget.closest('details')?.removeAttribute('open');
                    closeMobileNavigation(false);
                  }}
                >
                  <Icon name="settings" size={17} />{$t('ui_server_settings_f2c21feb')}
                </a>
                {#if canViewGuildAuditLog(guild, currentUser)}
                  <a
                    href={guildAuditLogPath(guild)}
                    onclick={(event) => {
                      event.currentTarget.closest('details')?.removeAttribute('open');
                      closeMobileNavigation(false);
                    }}
                  >
                    <Icon name="shield" size={17} />{$t('ui_audit_log_e4d36f9a')}
                  </a>
                {/if}
                {#if canLeaveGuild}
                  <button
                    class="leave-guild"
                    type="button"
                    disabled={leavingGuild}
                    onclick={leaveGuild}
                  >
                    <Icon name="logout" size={17} />
                    {leavingGuild ? $t('ui_leaving_guild') : $t('ui_leave_guild_92d9a021')}
                  </button>
                {/if}
              </div>
            </details>
          {:else}
            <h2>{$t('ui_loading_ba3bbbe1')}</h2>
          {/if}
          {#if canCreateCurrentChannelInvite}
            <button
              class="guild-quick-invite"
              type="button"
              onclick={(event) => openQuickInvite(event.currentTarget)}
            >
              <Icon name="plus" size={13} strokeWidth={2.2} />{$t('ui_invite_people_27bf0f2d')}
            </button>
          {/if}
        </div>
        <div class="mobile-sidebar-tools">
          <button
            bind:this={mobileNavigationClose}
            class="mobile-sidebar-close"
            type="button"
            aria-label={$t('ui_close_guild_navigation_67d820aa')}
            onclick={() => closeMobileNavigation()}
          >
            <svg
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="2"
              stroke-linecap="round"
              aria-hidden="true"
            >
              <path d="m6 6 12 12M18 6 6 18" />
            </svg>
          </button>
        </div>
      </div>
    </header>
    <button class="guild-events-entry" type="button" onclick={() => void openScheduledEvents()}>
      <Icon name="clock" size={18} />
      <span>{$t('ui_events_8d14f6e7')}</span>
    </button>
    <div class="sidebar-section-heading">
      <h2>{$t('ui_channels_4c8906cf')}</h2>
      {#if canManageChannels}
        <button
          type="button"
          aria-label={$t('ui_create_channel_f0f88317')}
          title={$t('ui_create_channel_f0f88317')}
          onclick={(event) => {
            event.stopPropagation();
            openChannelDialog(0, null, null, event.currentTarget);
          }}>+</button
        >
      {/if}
    </div>
    <p class="visually-hidden" role="status" aria-live="polite" aria-atomic="true">
      {channelOrderStatus}
    </p>
    <nav
      class="channel-tree"
      aria-label={$t('ui_channels_4c8906cf')}
      aria-busy={reorderingChannels}
      oncontextmenu={(event) => showChannelMenu(event, null)}
    >
      {#if guild}<GuildOnboarding
          bind:this={onboardingPanel}
          {guild}
          onChannels={(values) => (onboardingChannels = values)}
          onComplete={() => recoverCurrentRoute()}
        />
        {#if onboardingChannels?.length}<label class="show-all-channels"
            ><input type="checkbox" bind:checked={showAllOnboardingChannels} />Show all channels</label
          >{/if}{/if}
      {#each channelGroups as group (group.key)}
        {#if group.category}
          <section class="channel-category">
            <div
              class:dragging={draggedChannelKey === entityKey(group.category)}
              class:drag-over={dragOverChannelKey === entityKey(group.category) &&
                dragOverChannelPlacement === 'inside'}
              class:drop-before={dragOverChannelKey === entityKey(group.category) &&
                dragOverChannelPlacement === 'before'}
              class:drop-after={dragOverChannelKey === entityKey(group.category) &&
                dragOverChannelPlacement === 'after'}
              class="channel-category-heading"
              role="group"
              draggable={canStartChannelMove(group.category)}
              ondragstart={(event) => channelDragStart(event, group.category!)}
              ondragend={channelDragEnd}
              ondragover={(event) => channelDragOver(event, group.category)}
              ondragleave={(event) => channelDragLeave(event, entityKey(group.category!))}
              ondrop={(event) => channelDrop(event, group.category)}
              oncontextmenu={(event) => showChannelMenu(event, group.category)}
            >
              <button
                class="category-toggle"
                type="button"
                aria-expanded={!collapsedCategories.has(entityKey(group.category))}
                aria-label={`${collapsedCategories.has(entityKey(group.category)) ? $t('ui_expand_07548c2c') : $t('ui_collapse_be6eb1fc')} ${group.category.name}`}
                onkeydown={(event) => showChannelMenuFromKeyboard(event, group.category)}
                onclick={(event) => {
                  event.stopPropagation();
                  toggleCategory(group.category!);
                }}
              >
                <span>{group.category.name}</span>
                <svg viewBox="0 0 16 16" aria-hidden="true"><path d="m5 3 5 5-5 5" /></svg>
              </button>
              <button
                class="channel-row-actions"
                type="button"
                aria-label={`Actions for ${group.category.name}`}
                aria-haspopup="menu"
                aria-controls="channel-context-menu"
                aria-expanded={channelMenu?.channel
                  ? entityKey(channelMenu.channel) === entityKey(group.category)
                  : false}
                onclick={(event) => {
                  event.stopPropagation();
                  openChannelMenu(group.category, event.currentTarget);
                }}
              >
                <Icon name="more" size={18} />
              </button>
              {#if canManageChannels}
                <button
                  class="category-add"
                  type="button"
                  aria-label={`Create a channel in ${group.category.name}`}
                  title={$t('ui_create_channel_f0f88317')}
                  onclick={(event) => {
                    event.stopPropagation();
                    openChannelDialog(0, group.category, null, event.currentTarget);
                  }}>+</button
                >
              {/if}
            </div>
            {#if !collapsedCategories.has(entityKey(group.category))}
              <div class="category-channels">
                {#each group.channels as item (entityKey(item))}
                  {@const unread = channelUnreadPresentation(unreadFor(item))}
                  <div class="channel-row">
                    <a
                      class:active={matchesEntityRef(channelId, item, localDomain)}
                      class:channel-unread={unread.unread}
                      class:channel-unread-dot={unread.showUnreadDot}
                      class:dragging={draggedChannelKey === entityKey(item)}
                      class:drag-over={voiceDropChannelKey === entityKey(item)}
                      class:drop-before={dragOverChannelKey === entityKey(item) &&
                        dragOverChannelPlacement === 'before'}
                      class:drop-after={dragOverChannelKey === entityKey(item) &&
                        dragOverChannelPlacement === 'after'}
                      draggable={canStartChannelMove(item)}
                      href={guild ? guildChannelPath(guild, item) : resolve('home')}
                      aria-haspopup="menu"
                      aria-current={matchesEntityRef(channelId, item, localDomain)
                        ? 'page'
                        : undefined}
                      ondragstart={(event) => channelDragStart(event, item)}
                      ondragend={channelDragEnd}
                      ondragover={(event) => channelDragOver(event, item)}
                      ondragleave={(event) => channelDragLeave(event, entityKey(item))}
                      ondrop={(event) => channelDrop(event, item)}
                      oncontextmenu={(event) => showChannelMenu(event, item)}
                      onkeydown={(event) => showChannelMenuFromKeyboard(event, item)}
                      onclick={() => closeMobileNavigation(false)}
                    >
                      <span>
                        <Icon
                          name={isVoiceLikeChannel(item)
                            ? item.type === 13
                              ? 'microphone'
                              : 'volume'
                            : item.type === 5
                              ? 'bell'
                              : item.type === TRACKER_CHANNEL_TYPE
                                ? 'kanban'
                                : item.type === 15
                                  ? 'forum'
                                  : 'hash'}
                          size={16}
                        />
                        {item.name}
                      </span>
                      {#if unread.mentionCount > 0}
                        <small class="unread-badge">{compactBadgeCount(unread.mentionCount)}</small>
                      {/if}
                    </a>
                    <button
                      class="channel-row-actions"
                      type="button"
                      aria-label={`Actions for ${item.name}`}
                      aria-haspopup="menu"
                      aria-controls="channel-context-menu"
                      aria-expanded={channelMenu?.channel
                        ? entityKey(channelMenu.channel) === entityKey(item)
                        : false}
                      onclick={(event) => {
                        event.stopPropagation();
                        openChannelMenu(item, event.currentTarget);
                      }}
                    >
                      <Icon name="more" size={18} />
                    </button>
                  </div>
                  {@render voiceMembers(item)}
                  {#if guild && isThreadParentChannel(item)}
                    <div class="active-thread-list">
                      {#each activeThreadsForParent(guild.channels ?? [], item) as activeThread (entityKey(activeThread))}
                        <a
                          class:active={matchesEntityRef(channelId, activeThread, localDomain)}
                          href={guildChannelPath(guild, activeThread)}
                          aria-current={matchesEntityRef(channelId, activeThread, localDomain)
                            ? 'page'
                            : undefined}
                          onclick={() => closeMobileNavigation(false)}
                          ><span aria-hidden="true">└</span><Icon
                            name="message"
                            size={14}
                          />{activeThread.name}</a
                        >
                      {/each}
                    </div>
                  {/if}
                {/each}
              </div>
            {/if}
          </section>
        {:else}
          <div
            class:drag-over={dragOverChannelKey === 'ungrouped'}
            class:empty-drop-zone={group.channels.length === 0 && draggingRegularChannel}
            class="uncategorized-channels"
            role="group"
            ondragover={(event) => channelDragOver(event, null)}
            ondragleave={(event) => channelDragLeave(event, 'ungrouped')}
            ondrop={(event) => channelDrop(event, null)}
          >
            {#if group.channels.length === 0 && draggingRegularChannel}
              <span class="uncategorized-drop-hint">Drop here to remove from category</span>
            {/if}
            {#each group.channels as item (entityKey(item))}
              {@const unread = channelUnreadPresentation(unreadFor(item))}
              <div class="channel-row">
                <a
                  class:active={matchesEntityRef(channelId, item, localDomain)}
                  class:channel-unread={unread.unread}
                  class:channel-unread-dot={unread.showUnreadDot}
                  class:dragging={draggedChannelKey === entityKey(item)}
                  class:drag-over={voiceDropChannelKey === entityKey(item)}
                  class:drop-before={dragOverChannelKey === entityKey(item) &&
                    dragOverChannelPlacement === 'before'}
                  class:drop-after={dragOverChannelKey === entityKey(item) &&
                    dragOverChannelPlacement === 'after'}
                  draggable={canStartChannelMove(item)}
                  href={guild ? guildChannelPath(guild, item) : resolve('home')}
                  aria-haspopup="menu"
                  aria-current={matchesEntityRef(channelId, item, localDomain) ? 'page' : undefined}
                  ondragstart={(event) => channelDragStart(event, item)}
                  ondragend={channelDragEnd}
                  ondragover={(event) => channelDragOver(event, item)}
                  ondragleave={(event) => channelDragLeave(event, entityKey(item))}
                  ondrop={(event) => channelDrop(event, item)}
                  oncontextmenu={(event) => showChannelMenu(event, item)}
                  onkeydown={(event) => showChannelMenuFromKeyboard(event, item)}
                  onclick={() => closeMobileNavigation(false)}
                >
                  <span>
                    <Icon
                      name={isVoiceLikeChannel(item)
                        ? item.type === 13
                          ? 'microphone'
                          : 'volume'
                        : item.type === 5
                          ? 'bell'
                          : item.type === TRACKER_CHANNEL_TYPE
                            ? 'kanban'
                            : item.type === 15
                              ? 'forum'
                              : 'hash'}
                      size={16}
                    />
                    {item.name}
                  </span>
                  {#if unread.mentionCount > 0}
                    <small class="unread-badge">{compactBadgeCount(unread.mentionCount)}</small>
                  {/if}
                </a>
                <button
                  class="channel-row-actions"
                  type="button"
                  aria-label={`Actions for ${item.name}`}
                  aria-haspopup="menu"
                  aria-controls="channel-context-menu"
                  aria-expanded={channelMenu?.channel
                    ? entityKey(channelMenu.channel) === entityKey(item)
                    : false}
                  onclick={(event) => {
                    event.stopPropagation();
                    openChannelMenu(item, event.currentTarget);
                  }}
                >
                  <Icon name="more" size={18} />
                </button>
              </div>
              {@render voiceMembers(item)}
              {#if guild && isThreadParentChannel(item)}
                <div class="active-thread-list">
                  {#each activeThreadsForParent(guild.channels ?? [], item) as activeThread (entityKey(activeThread))}
                    <a
                      class:active={matchesEntityRef(channelId, activeThread, localDomain)}
                      href={guildChannelPath(guild, activeThread)}
                      aria-current={matchesEntityRef(channelId, activeThread, localDomain)
                        ? 'page'
                        : undefined}
                      onclick={() => closeMobileNavigation(false)}
                      ><span aria-hidden="true">└</span><Icon
                        name="message"
                        size={14}
                      />{activeThread.name}</a
                    >
                  {/each}
                </div>
              {/if}
            {/each}
          </div>
        {/if}
      {/each}
    </nav>
    <div class="sidebar-user-dock">
      <AccountPanel
        user={currentUser}
        presence={presencePreference}
        onPresenceChange={(value) => {
          presencePreference = value;
        }}
      />
      <a
        class="icon-button"
        href={resolve('settings')}
        aria-label={$t('ui_user_settings_2b363e87')}
      >
        <Icon name="settings" size={18} />
      </a>
    </div>
  </aside>
  <section
    class:guild-voice-pane={isVoiceLikeChannel(channel)}
    class:forum-thread-pane={Boolean(forumParent && channel && isThreadChannel(channel))}
    class:tracker-pane={channel?.type === TRACKER_CHANNEL_TYPE}
    class:sync-paused={guild?.sync_status === 'quota_paused'}
    class:has-status-warning={Boolean(replicaSyncWarning || historySyncWarning || timeoutGuidance)}
    class="message-pane"
  >
    {#if channel?.type !== TRACKER_CHANNEL_TYPE}
      <header class:guild-voice-header={isVoiceLikeChannel(channel)} class="channel-header">
        <div class="channel-header-primary">
          <button
            bind:this={mobileNavigationToggle}
            class="mobile-sidebar-toggle"
            type="button"
            aria-label={mobileNavigationOpen
              ? $t('ui_close_guild_navigation_67d820aa')
              : $t('ui_open_guild_navigation_5f6c9c31')}
            aria-controls="guild-channel-navigation"
            aria-expanded={mobileNavigationOpen}
            onclick={toggleMobileNavigation}
          >
            <svg
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="2"
              stroke-linecap="round"
              aria-hidden="true"
            >
              <path d="M4 7h16M4 12h16M4 17h16" />
            </svg>
          </button>
          <div class="channel-title">
            <span class="channel-mark" aria-hidden="true">
              {#if isVoiceLikeChannel(headerChannel)}
                <Icon name={headerChannel.type === 13 ? 'microphone' : 'volume'} size={18} />
              {:else if headerChannel?.type === 5}
                <Icon name="bell" size={18} />
              {:else if headerChannel?.type === TRACKER_CHANNEL_TYPE}
                <Icon name="kanban" size={18} />
              {:else if isForumChannel(headerChannel)}
                <Icon name="forum" size={18} />
              {:else if isThreadChannel(headerChannel)}
                <Icon name="message" size={18} />
              {:else}
                #
              {/if}
            </span>
            <div>
              <strong>{headerChannel?.name ?? $t('ui_channel_ce4683e7')}</strong>
              {#if headerChannel?.topic && !isThreadChannel(headerChannel)}<span
                  >{headerChannel.topic}</span
                >{/if}
            </div>
          </div>
        </div>
        <div class="channel-header-actions">
          {#if canFollowAnnouncements}
            <button
              class="icon-button announcement-follow-button"
              type="button"
              aria-haspopup="dialog"
              aria-expanded={announcementFollowOpen}
              aria-label={$t('ui_follow_announcement_channel_d4bae827')}
              title={$t('ui_follow_announcement_channel_d4bae827')}
              onclick={() => (announcementFollowOpen = true)}
            >
              <Icon name="bell" size={18} /><span>{$t('ui_follow_641d1ef6')}</span>
            </button>
          {/if}
          {#if !proxyOnly && canReadMessageHistory && !isVoiceLikeChannel(channel) && channel?.type !== 4}
            <button
              class:active={pinsOpen}
              class="icon-button"
              type="button"
              aria-label={pinsOpen
                ? $t('ui_hide_pinned_messages_9ee082b6')
                : $t('ui_show_pinned_messages_26b577c8')}
              aria-pressed={pinsOpen}
              title={$t('ui_pinned_messages_4c0dbc8c')}
              onclick={togglePins}>📌</button
            >
          {/if}
          {#if guild && threadDirectoryParent}
            <ThreadsPanel
              bind:open={threadDirectoryOpen}
              {guild}
              parent={threadDirectoryParent}
              activeThreads={threadDirectoryActive}
              archivedThreads={threadDirectoryArchived}
              loading={threadDirectoryLoading}
              loadingMore={threadDirectoryLoadingMore}
              activeHasMore={threadDirectoryActiveHasMore}
              archivedHasMore={threadDirectoryArchivedHasMore}
              busy={threadDirectoryBusy}
              canCreatePublic={canCreateDirectoryPublicThread}
              canCreatePrivate={canCreateDirectoryPrivateThread}
              canSendStarter={canSendDirectoryStarter}
              onOpen={openThreadDirectory}
              onLoadMore={loadMoreThreadDirectory}
              onCreate={createDirectoryThread}
            />
          {/if}
          {#if channel?.encryption_mode === 'e2ee'}
            <button
              class="icon-button active e2ee-status-button"
              type="button"
              aria-label={channel.encryption_state === 'active'
                ? $t('ui_end_to_end_encryption_is_on_view_safety_numbe_89af26f4')
                : channel.encryption_state === 'rekeying'
                  ? $t('ui_rekey_needed_74d26182')
                  : $t('ui_encryption_82f4e719')}
              title={$t('ui_end_to_end_encrypted_identities_unverified_un_c09c94c1')}
              onclick={showEncryptionInfo}
            >
              <Icon name="lock" size={18} />
              <span
                >{channel.encryption_state === 'active'
                  ? $t('ui_encrypted_f45aef6e')
                  : channel.encryption_state === 'rekeying'
                    ? $t('ui_rekey_needed_74d26182')
                    : $t('ui_encryption_82f4e719')}</span
              >
            </button>
          {/if}
          {#if !proxyOnly && canReadMessageHistory && !isForumChannel(channel) && channel?.type !== TRACKER_CHANNEL_TYPE}
            <MessageSearch
              customEmojis={pickerEmojis}
              bind:open={messageSearchOpen}
              scope="guild"
              scopeRef={guild ? entityRef(guild) : guildId}
              accountRef={currentUser ? entityRef(currentUser) : null}
              {channel}
              channels={(guild?.channels ?? []).filter(
                (item) =>
                  item.type !== 4 &&
                  channelHasPermission(item, Permission.VIEW_CHANNEL) &&
                  channelHasPermission(item, Permission.READ_MESSAGE_HISTORY)
              )}
              users={messageSearchUsers}
              placement="header"
            />
          {/if}
          <button
            class:active={memberRosterOpen}
            class="icon-button member-roster-toggle"
            type="button"
            aria-label={memberRosterOpen
              ? $t('ui_hide_member_list_367ab366')
              : $t('ui_show_member_list_466240e0')}
            aria-pressed={memberRosterOpen}
            title={memberRosterOpen
              ? $t('ui_hide_member_list_367ab366')
              : $t('ui_show_member_list_466240e0')}
            onclick={toggleMemberRoster}
          >
            <Icon name="users" size={19} />
          </button>
        </div>
      </header>
    {/if}
    {#if readStateWarning}
      <div class="read-state-warning" role="status">
        <span>{readStateWarning}</span>
        <button type="button" onclick={() => void readAcknowledgements.retryNow()}
          >{$t('ui_retry_now_5148c3e2')}</button
        >
      </div>
    {/if}
    {#if replicaSyncWarning || historySyncWarning || timeoutGuidance}
      <div class="status-warnings">
        {#if replicaSyncWarning}
          <div class="sync-warning" role={replicaSyncWarning.severity}>
            <strong>{replicaSyncWarning.title}</strong>
            <span>{replicaSyncWarning.message}</span>
          </div>
        {:else if historySyncWarning}
          <div class="sync-warning" role={historySyncWarning.severity}>
            <strong>{historySyncWarning.title}</strong>
            <span>{historySyncWarning.message}</span>
          </div>
        {/if}
        {#if timeoutGuidance}
          <div class="timeout-warning" role="status">
            <strong>{timeoutGuidance.title}</strong>
            <span>{timeoutGuidance.message}</span>
            {#if selfModerationWarning}<small>{selfModerationWarning}</small>{/if}
          </div>
        {/if}
      </div>
    {/if}
    {#if channel?.type === TRACKER_CHANNEL_TYPE}
      {#if channel}
        {#key entityRef(channel)}
          <TaskTrackerView
            customEmojis={pickerEmojis}
            {channel}
            {members}
            {currentUser}
            {memberRosterOpen}
            onOpenNavigation={(button) => {
              mobileNavigationToggle = button;
              toggleMobileNavigation();
            }}
            onToggleMembers={toggleMemberRoster}
          />
        {/key}
      {/if}
    {:else if isVoiceLikeChannel(channel)}
      <div class="guild-voice-content">
        {#key entityRef(channel)}
          <VoiceDock
            channelRef={entityRef(channel)}
            permissions={channel.permissions ?? '0'}
            occupants={occupantsFor(channel)}
            startedAt={voiceStartedAt}
          />
        {/key}
      </div>
    {:else if channel && guild && isForumChannel(channel)}
      <ForumView
        {guild}
        forum={channel}
        posts={forumPosts}
        bind:atTop={forumAtTop}
        loading={forumLoading}
        loadingMore={forumLoadingMore}
        hasMore={forumHasMore}
        error={forumError}
        canCreate={canCreateForumPost}
        canManageTags={channelHasPermission(channel, MANAGE_THREADS)}
        customEmojis={pickerEmojis}
        busy={forumPostBusy}
        uploads={forumUploads}
        publicStatus={publicForumStatus}
        onCreate={(draft) => createForumPost(channel, draft)}
        onFiltersChange={(filters) => reloadForumPosts(channel, filters)}
        onLoadMore={() => loadMoreForumPosts(channel)}
        onFiles={canAttachForumFiles ? (files) => queueForumFiles(channel, files) : undefined}
        onRemoveUpload={removeForumUpload}
        onSpoilerUpload={forumUploadQueue.setSpoiler}
      />
    {:else}
      <div
        class:forum-thread-split={Boolean(
          guild && forumParent && channel && isThreadChannel(channel)
        )}
        class="conversation-layout"
      >
        {#if guild && forumParent && channel && isThreadChannel(channel)}
          <ForumView
            {guild}
            forum={forumParent}
            posts={forumPosts}
            bind:atTop={forumAtTop}
            loading={forumLoading}
            loadingMore={forumLoadingMore}
            hasMore={forumHasMore}
            error={forumError}
            canCreate={channelHasPermission(forumParent, Permission.SEND_MESSAGES)}
            canManageTags={channelHasPermission(forumParent, MANAGE_THREADS)}
            customEmojis={pickerEmojis}
            busy={forumPostBusy}
            uploads={forumUploads}
            compact
            publicStatus={publicForumStatus}
            onCreate={(draft) => createForumPost(forumParent, draft)}
            onFiltersChange={(filters) => reloadForumPosts(forumParent, filters)}
            onLoadMore={() => loadMoreForumPosts(forumParent)}
            onFiles={canAttachForumFiles
              ? (files) => queueForumFiles(forumParent, files)
              : undefined}
            onRemoveUpload={removeForumUpload}
            onSpoilerUpload={forumUploadQueue.setSpoiler}
          />
        {/if}
        <div
          class:has-thread-header={Boolean(channel && isThreadChannel(channel))}
          class="thread-conversation"
        >
          {#if guild && channel && isThreadChannel(channel)}
            {@const reportPost = () => {
              reportTarget = { ref: entityKey(channel), name: channel.name ?? '' };
            }}
            {#if forumParent}
              <ReportMenu
                bind:this={postMenu}
                contextOnly
                label={$t('forum_post_menu', { name: channel.name ?? $t('ui_post_a5554622') })}
                action={reportedRef === entityKey(channel)
                  ? $t('report_submitted')
                  : $t('report_forum_post')}
                disabled={reportedRef === entityKey(channel)}
                onReport={reportPost}
              />
            {/if}
            <ThreadHeader
              onPostContextMenu={(event) => postMenu?.open(event)}
              reported={reportedRef === entityKey(channel)}
              onReport={reportPost}
              {guild}
              thread={channel}
              parent={parentChannel}
              joined={currentThreadJoined}
              notificationLevel={currentThreadNotificationLevel}
              canEdit={canEditCurrentThread}
              canManage={canManageThreads}
              canInviteMembers={canInviteThreadMembers}
              canRemoveMembers={canRemoveThreadMembers}
              canEnableEncryption={canEnableThreadEncryption}
              canRekeyEncryption={canRekeyThreadEncryption}
              busy={threadActionBusy}
              encryptionStatus={threadEncryptionStatus}
              {threadMembers}
              guildMembers={members}
              availableTags={forumParent?.available_tags ?? []}
              isPublic={publicTopicStatus?.topic_public === true}
              customEmojis={pickerEmojis}
              onMembership={changeThreadMembership}
              onNotifications={changeThreadNotifications}
              onRename={(name) => patchCurrentThread({ name })}
              onEncryption={updateCurrentThreadEncryption}
              onInvitable={(invitable) => void patchCurrentThread({ invitable })}
              onArchive={(archived) =>
                void patchCurrentThread(
                  !archived && channel.locked && canManageThreads
                    ? { archived, locked: false }
                    : { archived }
                )}
              onLock={(locked) =>
                void patchCurrentThread(
                  locked && forumParent
                    ? { archived: true, locked }
                    : !locked && channel.archived
                      ? { archived: false, locked }
                      : { locked }
                )}
              onMemberChange={changeThreadMember}
              onPin={(pinned) => void patchCurrentThread({ pinned })}
              onTagsChange={(applied_tag_ids) => void patchCurrentThread({ applied_tag_ids })}
              onDelete={deleteCurrentThread}
            />
          {/if}
          <div
            class="message-list"
            aria-live="polite"
            role="log"
            aria-label={`Messages in ${channel?.name ?? 'channel'}`}
          >
            {#if error}<p class="form-error message-error" role="alert">{error}</p>{/if}
            {#snippet emptyTimeline()}
              {#if channelReady && channel && !threadTimelineStarter && !historyGap}
                <section class="channel-welcome">
                  <span class="welcome-mark" aria-hidden="true">#</span>
                  <h2>{$t('ui_welcome_to_value0_fd743f07', { value0: String(channel.name) })}</h2>
                  <p>
                    {canReadMessageHistory
                      ? $t('ui_this_is_the_beginning_of_the_conversation_a0c25674')
                      : $t('ui_message_history_is_unavailable_new_messages_w_ebc46da2')}
                  </p>
                </section>
              {/if}
            {/snippet}
            {#snippet threadStarterHeader()}
              {#if forumParent && channel && isThreadChannel(channel)}
                <section
                  oncontextmenu={(event) => postMenu?.open(event)}
                  class="forum-post-intro"
                  aria-labelledby="forum-post-title"
                >
                  <span class="forum-post-intro-mark" aria-hidden="true">
                    <Icon name="message" size={30} />
                  </span>
                  <h1 id="forum-post-title">{channel.name}</h1>
                  {#if forumAppliedTags.length}
                    <div class="forum-post-tag-list" aria-label={$t('ui_post_tags_cfa09b7e')}>
                      {#each forumAppliedTags as tag (tag.id)}
                        <span>
                          <ForumTagEmoji
                            {tag}
                            guildId={forumParent.guild_id}
                            guildDomain={forumParent.guild_domain}
                            customEmojis={pickerEmojis}
                          />
                          {tag.name}
                        </span>
                      {/each}
                    </div>
                  {/if}
                </section>
              {/if}
              {#if threadTimelineStarter}
                <div
                  class="thread-starter-reference"
                  aria-label={$t('ui_original_message_that_started_this_thread_65730a9f')}
                >
                  <MessageRow
                    onMarkUnread={markMessageUnread}
                    onMarkRead={currentReadState?.unread ? markVisibleConversationRead : undefined}
                    {markingRead}
                    replyTarget={replyingMessage !== null &&
                      entityKey(replyingMessage) === entityKey(threadTimelineStarter)}
                    message={threadTimelineStarter}
                    authorColor={threadTimelineStarter.author
                      ? memberRoleColor(
                          memberFor(
                            threadTimelineStarter.author_id,
                            threadTimelineStarter.author_domain
                          ),
                          guild?.roles ?? []
                        )
                      : undefined}
                    authorIconRole={threadTimelineStarter.author
                      ? highestIconRole(
                          memberFor(
                            threadTimelineStarter.author_id,
                            threadTimelineStarter.author_domain
                          ),
                          guild?.roles ?? []
                        )
                      : undefined}
                    mentionUsers={entities.users.values}
                    mentionRoles={guild?.roles ?? []}
                    componentChannels={guild?.channels ?? []}
                    knownChannels={guilds.flatMap((item) => item.channels ?? [])}
                    componentGuildRef={guild ? entityRef(guild) : null}
                    presence={threadTimelineStarter.author
                      ? presenceFor(threadTimelineStarter.author)
                      : 'offline'}
                    canReact={Boolean(forumParent && canAddReactions)}
                    canReactToExisting={Boolean(forumParent && channel && !channel.archived)}
                    showPostFooter={Boolean(forumParent)}
                    postFollowing={currentThreadJoined}
                    postFollowDisabled={threadActionBusy || Boolean(channel?.archived)}
                    onPostFollow={forumParent ? changeThreadMembership : undefined}
                    customEmojis={pickerEmojis}
                    reactionUserKey={currentUser ? entityKey(currentUser) : ''}
                    onToggleReaction={forumParent && channel && !channel.archived
                      ? toggleMessageReaction
                      : undefined}
                    actionsEnabled={false}
                    timestampFormat="date-time"
                    domIdPrefix="thread-starter"
                    onViewProfile={threadTimelineStarter.author ? openMessageProfile : undefined}
                  />
                </div>
              {/if}
            {/snippet}
            {#key `${channelId}:${historyRevision}`}
              <VirtualMessageList
                items={timeline}
                empty={emptyTimeline}
                header={threadStarterHeader}
                earlierWarning={historyGap ? historyUnavailable : undefined}
                laterWarning={laterHistoryGap ? historyUnavailable : undefined}
                {hasEarlier}
                loadingEarlier={loadingEarlier || jumpingHistory}
                {hasLater}
                {loadingLater}
                onLoadEarlier={loadEarlier}
                onLoadLater={() => loadLater()}
                targetKey={targetTimelineKey}
                positionKey={activeReadingKey}
                positionRevision={historyRevision}
                savedPosition={historyTarget ? null : initialSavedPosition}
                onPositionChange={handleReadingPositionChange}
                onRead={acknowledgeVisible}
                canJumpToRead={Boolean(visitReadRef) &&
                  visitUnreadCount !== 0 &&
                  currentReadState?.unread !== false}
                unreadCount={visitUnreadCount}
                unreadSince={visitUnreadSince ?? currentReadState?.first_unread_at}
                {markingRead}
                onMarkRead={markVisibleConversationRead}
                forceJumpToLatest={manualUnreadPaused}
                onJumpToRead={() => visitReadRef && jumpHistory(entityRef(visitReadRef))}
                onJumpToLatest={() => jumpHistory(null)}
                {jumpingHistory}
                onBottomChange={timelineBottomChanged}
                label={`Messages in ${channel?.name ?? 'channel'}`}
              >
                {#snippet renderItem(item)}
                  {#if item.kind === 'ephemeral'}
                    <EphemeralInteractionTray
                      channelRef={channel ? entityRef(channel) : ''}
                      responseRef={item.responseRef}
                    />
                  {:else if item.kind === 'day'}
                    <div class="timeline-divider" role="separator"><span>{item.label}</span></div>
                  {:else if item.kind === 'new'}
                    <div class="timeline-divider new" role="separator">
                      <span>{item.label}</span>
                    </div>
                  {:else}
                    <MessageRow
                      onMarkUnread={markMessageUnread}
                      onMarkRead={currentReadState?.unread
                        ? markVisibleConversationRead
                        : undefined}
                      {markingRead}
                      replyTarget={replyingMessage !== null &&
                        entityKey(replyingMessage) === entityKey(item.message)}
                      message={item.message}
                      compact={item.compact}
                      authorColor={item.message.author
                        ? memberRoleColor(
                            memberFor(item.message.author_id, item.message.author_domain),
                            guild?.roles ?? []
                          )
                        : undefined}
                      authorIconRole={item.message.author
                        ? highestIconRole(
                            memberFor(item.message.author_id, item.message.author_domain),
                            guild?.roles ?? []
                          )
                        : undefined}
                      mentionUsers={entities.users.values}
                      mentionRoles={guild?.roles ?? []}
                      componentChannels={guild?.channels ?? []}
                      knownChannels={guilds.flatMap((item) => item.channels ?? [])}
                      componentGuildRef={guild ? entityRef(guild) : null}
                      referencedMessage={referencedMessage(item.message)}
                      pinned={pinnedMessages.some(
                        (pinned) => entityKey(pinned) === entityKey(item.message)
                      )}
                      presence={item.message.author ? presenceFor(item.message.author) : 'offline'}
                      canEdit={!proxyOnly &&
                        !channel?.archived &&
                        (!channel?.locked || canManageThreads) &&
                        item.message.author_id === currentUser?.id &&
                        item.message.author_domain === currentUser?.origin_domain}
                      canDelete={!proxyOnly &&
                        ((item.message.author_id === currentUser?.id &&
                          item.message.author_domain === currentUser?.origin_domain) ||
                          Boolean(
                            channel && channelHasPermission(channel, Permission.MANAGE_MESSAGES)
                          )) &&
                        (!channel?.archived || !channel?.locked || canManageThreads)}
                      onEdit={startEditing}
                      onDelete={deleteMessage}
                      onMessageAuthor={item.message.author &&
                      item.message.author.profile_resolved !== false &&
                      (item.message.author_id !== currentUser?.id ||
                        item.message.author_domain !== currentUser?.origin_domain)
                        ? messageAuthor
                        : undefined}
                      onRetry={retryMessage}
                      onViewProfile={openMessageProfile}
                      onReply={!proxyOnly && canSendMessages && !timeoutGuidance
                        ? startReply
                        : undefined}
                      onForward={!proxyOnly &&
                      forwardDestinations.length &&
                      forwardUnavailableReason(item.message) === null
                        ? requestForward
                        : undefined}
                      forwardUnavailableReason={forwardUnavailableReason(item.message)}
                      onPublish={!proxyOnly && canPublishMessage(item.message)
                        ? publishMessage
                        : undefined}
                      publishing={publishingMessageRef === entityRef(item.message)}
                      applicationCommands={usableApplicationCommands}
                      contextCommandAccountRef={currentUser ? entityRef(currentUser) : null}
                      onApplicationCommand={usableApplicationCommands.length
                        ? executeContextCommand
                        : undefined}
                      resolveInteractionRequest={(applicationRef) =>
                        componentInteractionRequest(
                          applicationRef,
                          item.message.interaction_integration_type ??
                            item.message.interaction_metadata?.integration_type
                        )}
                      onCreateThread={!proxyOnly &&
                      canCreatePublicThreads &&
                      item.message.message_type === 0 &&
                      !item.message.id.startsWith('pending-')
                        ? requestThreadForMessage
                        : undefined}
                      onOpenThread={openProjectedThread}
                      onOpenThreads={showThreadDirectory}
                      canReact={!proxyOnly && canAddReactions}
                      canReactToExisting={!proxyOnly && Boolean(channel && !channel.archived)}
                      showPostFooter={Boolean(
                        forumParent &&
                        forumStarterMessage &&
                        entityKey(item.message) === entityKey(forumStarterMessage)
                      )}
                      postFollowing={currentThreadJoined}
                      postFollowDisabled={threadActionBusy || Boolean(channel?.archived)}
                      onPostFollow={forumParent &&
                      forumStarterMessage &&
                      entityKey(item.message) === entityKey(forumStarterMessage)
                        ? changeThreadMembership
                        : undefined}
                      customEmojis={pickerEmojis}
                      reactionUserKey={currentUser ? entityKey(currentUser) : ''}
                      onToggleReaction={!proxyOnly && !channel?.archived
                        ? toggleMessageReaction
                        : undefined}
                      canManageReactions={!proxyOnly &&
                        Boolean(
                          channel &&
                          !channel.archived &&
                          channelHasPermission(channel, Permission.MANAGE_MESSAGES)
                        )}
                      onClearReactions={!proxyOnly &&
                      channel &&
                      !channel.archived &&
                      channelHasPermission(channel, Permission.MANAGE_MESSAGES)
                        ? clearMessageReactions
                        : undefined}
                      onJumpToReference={jumpToReply}
                      onTogglePin={!proxyOnly && canPinMessages ? togglePinnedMessage : undefined}
                      canClosePoll={!proxyOnly &&
                        Boolean(
                          item.message.poll &&
                          item.message.author_id === currentUser?.id &&
                          item.message.author_domain === currentUser?.origin_domain
                        )}
                      onMessageUpdate={reconcile}
                      moderationActions={item.message.author
                        ? moderationActionsFor(item.message.author)
                        : []}
                      onModerate={requestModeration}
                    />
                  {/if}
                {/snippet}
              </VirtualMessageList>
            {/key}
          </div>
          <footer class="composer-wrap">
            <span class="typing-line">{typing}</span>
            {#key publicTopicRef}
              <PublicForumNotice
                status={publicTopicStatus}
                topic
                onPublishOlder={() => publicPosting.publishOlder(publicTopicRef)}
              />
            {/key}
            {#if replyingMessage}
              <div class="reply-banner">
                <span>
                  {$t('ui_replying_to_2e89f01d')}
                  <strong>{userDisplayName(replyingMessage.author)}</strong>
                </span>
                <div class="reply-banner-actions">
                  {#if replyingMessage.author && (replyingMessage.author.id !== currentUser?.id || replyingMessage.author.origin_domain !== currentUser?.origin_domain)}
                    <label class="reply-notify-toggle">
                      <input type="checkbox" bind:checked={replyNotify} />
                      {$t('ui_notify_author_ef5cb6ae')}
                    </label>
                  {/if}
                  <button
                    type="button"
                    onclick={cancelReply}
                    aria-label={$t('ui_cancel_reply_2355f731')}>×</button
                  >
                </div>
              </div>
            {/if}
            {#if editingMessage}
              <div class="editing-banner">
                <span
                  >{$t('ui_editing_message_7dbfd44a')}
                  <small>{$t('ui_your_draft_and_attachments_are_saved_88ba9911')}</small>
                  {#if publicTopicStatus?.topic_public}
                    <small>{$t('public_forum_edit_reminder')}</small>
                  {/if}</span
                >
                <button type="button" onclick={finishEditing}>{$t('ui_cancel_19766ed6')}</button>
              </div>
            {/if}
            {#if proxyOnly && canSendMessages && channel?.encryption_mode !== 'e2ee'}
              <small class="proxy-notice">{$t('proxyDraftNotice')}</small>
              <form
                class="composer proxy-composer"
                onsubmit={(event) => {
                  event.preventDefault();
                  void sendProxyText();
                }}
              >
                <div class="draft-field">
                  <textarea
                    rows="1"
                    autocomplete="off"
                    spellcheck="false"
                    use:autosizeTextarea={{ value: proxyText, maxHeight: 180 }}
                    bind:value={proxyText}
                    oninput={() => (proxyNonce = undefined)}
                    aria-label={`Message ${channel?.name ?? 'channel'}`}
                    placeholder={`Message #${channel?.name ?? 'channel'}`}
                    disabled={!channelReady || busy || Boolean(timeoutGuidance)}
                    onkeydown={(event) => {
                      if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
                        event.preventDefault();
                        void sendProxyText();
                      }
                    }}></textarea>
                </div>
                <small class="composer-count" class:over-limit={messageCount(proxyText).overLimit}>
                  {slowmodeRemaining > 0 ? `${slowmodeRemaining}s` : messageCount(proxyText).label}
                </small>
                <button
                  class="send-button"
                  aria-label={$t('ui_send_message_93a26b1e')}
                  disabled={!channelReady ||
                    busy ||
                    !proxyText.trim() ||
                    Boolean(timeoutGuidance) ||
                    slowmodeRemaining > 0 ||
                    messageCount(proxyText).overLimit}
                >
                  <svg viewBox="0 0 24 24" aria-hidden="true"
                    ><path d="m4 4 17 8-17 8 3-7 8-1-8-1z" /></svg
                  >
                </button>
              </form>
            {:else if proxyOnly}
              <div class="composer composer-disabled" role="note">
                {$t('proxyReadOnly')}
              </div>
            {:else}
              <ComposerAutocomplete
                bind:this={autocomplete}
                query={completionQuery?.query ?? ''}
                options={completionOptions}
                listboxId="guild-message-suggestions"
                onActiveIndexChange={(index) => (completionActive = index)}
                onOpenChange={(open) => (completionOpen = open)}
                onSelect={chooseCompletion}
              />
              {#if canSendMessages || canCreateNativeThread || editingMessage || usableApplicationCommands.length}
                <form
                  class="composer"
                  ondragover={(event) => event.preventDefault()}
                  ondrop={composerDrop}
                  onsubmit={(event) => {
                    event.preventDefault();
                    send();
                  }}
                >
                  {#if uploads.length && !editingMessage}
                    <UploadPreviewTray
                      {uploads}
                      onRemove={removeUpload}
                      onSpoiler={uploadQueue.setSpoiler}
                      disabled={busy}
                    />
                  {/if}
                  <input
                    class="visually-hidden"
                    bind:this={fileInput}
                    type="file"
                    multiple
                    onchange={(event) => {
                      const target = event.currentTarget;
                      if (target.files) void queueFiles(target.files);
                      target.value = '';
                      composerInput?.focus();
                    }}
                  />
                  <ComposerActionMenu
                    canAttach={canAttachFiles &&
                      !editingMessage &&
                      !nativeThreadComposer &&
                      !selectedApplicationCommand}
                    canPoll={canCreatePoll &&
                      !editingMessage &&
                      !nativeThreadComposer &&
                      !selectedApplicationCommand}
                    disabled={busy ||
                      !channelReady ||
                      !channel ||
                      Boolean(editingMessage || nativeThreadComposer || selectedApplicationCommand)}
                    onAttach={() => fileInput?.click()}
                    onPoll={() => {
                      gifPickerOpen = false;
                      emojiPickerOpen = false;
                      pollDialogOpen = true;
                    }}
                  />
                  {#if nativeThreadComposer}
                    <CommandOptionComposer
                      commandName="thread"
                      options={nativeThreadOptions}
                      values={commandOptionValues}
                      disabled={busy}
                      onValueChange={(name, value) =>
                        (commandOptionValues = { ...commandOptionValues, [name]: value })}
                      onSubmit={() => void send()}
                      onCancel={cancelCommandComposer}
                    />
                  {:else if selectedApplicationCommand}
                    {@render applicationCommandFields(selectedApplicationCommand)}
                  {:else}
                    <div class="draft-field">
                      <textarea
                        use:draftFormatting={content}
                        use:autosizeTextarea={{ value: content, maxHeight: 180 }}
                        bind:this={composerInput}
                        bind:value={content}
                        oninput={composerChanged}
                        onselect={syncComposerCursor}
                        onclick={syncComposerCursor}
                        onkeyup={syncComposerCursor}
                        onkeydown={composerKeydown}
                        onpaste={composerPaste}
                        disabled={!channelReady || !channel}
                        role="combobox"
                        aria-autocomplete="list"
                        aria-expanded={completionOpen}
                        aria-controls={completionOpen ? 'guild-message-suggestions' : undefined}
                        aria-activedescendant={completionOpen
                          ? `guild-message-suggestions-option-${completionActive}`
                          : undefined}
                        aria-label={`Message ${channel?.name ?? 'channel'}`}
                        placeholder={canSendMessages
                          ? `Message #${channel?.name ?? 'channel'}`
                          : usableApplicationCommands.length
                            ? $t('ui_use_to_choose_an_app_command_e83ca31e')
                            : $t('ui_use_thread_to_create_a_thread_3987e965')}
                        aria-invalid={count.overLimit}
                        rows="1"></textarea>
                    </div>
                    <FormattingMenu input={composerInput} />
                  {/if}
                  {#if (gifPickerAvailable || gifConfigurationError) && !editingMessage && !nativeThreadComposer && !selectedApplicationCommand}
                    <button
                      bind:this={gifTrigger}
                      class="gif-button"
                      class:active={gifPickerOpen}
                      type="button"
                      disabled={busy ||
                        !channelReady ||
                        !channel ||
                        !canSendMessages ||
                        !gifPickerAvailable}
                      aria-label={gifPickerAvailable
                        ? $t('ui_choose_a_gif_261f5249')
                        : $t('ui_gif_availability_could_not_be_checked_5290ae44')}
                      title={gifPickerAvailable
                        ? $t('ui_choose_a_gif_261f5249')
                        : gifConfigurationError}
                      aria-expanded={gifPickerOpen}
                      onclick={() => {
                        gifPickerOpen = !gifPickerOpen;
                        emojiPickerOpen = false;
                      }}>{$t('ui_gif_76c664ef')}</button
                    >
                  {/if}
                  {#if !editingMessage && !nativeThreadComposer && !selectedApplicationCommand}
                    <button
                      bind:this={emojiTrigger}
                      class="emoji-button"
                      class:active={emojiPickerOpen}
                      type="button"
                      disabled={busy || !channelReady || !channel || !canSendMessages}
                      aria-label={$t('ui_choose_an_emoji_or_sticker_b4c5df44')}
                      title={$t('ui_emoji_and_stickers_d4c7b8e2')}
                      aria-expanded={emojiPickerOpen}
                      onclick={() => {
                        emojiPickerOpen = !emojiPickerOpen;
                        gifPickerOpen = false;
                      }}>☺</button
                    >
                  {/if}
                  {#if nativeThreadComposer || selectedApplicationCommand}
                    <small class="composer-count"></small>
                  {:else if slowmodeRemaining > 0 && !count.overLimit}
                    <small
                      class="slowmode-indicator"
                      role="status"
                      title={$t('ui_slow_mode_is_active_25db08b6')}>⏱ {slowmodeRemaining}s</small
                    >
                  {:else}
                    <small class="composer-count" class:over-limit={count.overLimit}
                      >{count.label}</small
                    >
                  {/if}
                  <button
                    class="send-button"
                    disabled={busy ||
                      count.overLimit ||
                      (slowmodeRemaining > 0 &&
                        !nativeThreadComposer &&
                        !selectedApplicationCommand &&
                        !/^\/thread(?:\s|$)/i.test(content.trim())) ||
                      !channelReady ||
                      !channel ||
                      (!canSendMessages &&
                        !nativeThreadComposer &&
                        !selectedApplicationCommand &&
                        !/^\/thread(?:\s|$)/i.test(content.trim())) ||
                      uploads.some((item) => item.status === 'uploading') ||
                      (nativeThreadComposer
                        ? typeof commandOptionValues.name !== 'string' ||
                          !commandOptionValues.name.trim() ||
                          typeof commandOptionValues.message !== 'string' ||
                          !commandOptionValues.message.trim()
                        : selectedApplicationCommand
                          ? !commandOptionsComplete(selectedApplicationCommand, commandOptionValues)
                          : editingMessage
                            ? !content.trim()
                            : !content.trim() && !uploads.some((item) => item.status === 'ready'))}
                    aria-label={$t('ui_send_message_93a26b1e')}
                    title={$t('ui_send_message_93a26b1e')}
                  >
                    <svg viewBox="0 0 24 24" aria-hidden="true">
                      <path d="m4 4 17 8-17 8 3-7 8-1-8-1z" />
                    </svg>
                  </button>
                </form>
                {#if commandNotice}<p class="composer-feature-warning" role="status">
                    <span>{commandNotice}</span>
                  </p>{/if}
                {#if gifConfigurationError}
                  <p class="composer-feature-warning" role="status">
                    <span>{gifConfigurationError}</span>
                    <button
                      type="button"
                      disabled={gifConfigurationLoading}
                      onclick={() => void refreshGifConfiguration()}
                    >
                      {gifConfigurationLoading
                        ? $t('ui_checking_ec963ffc')
                        : $t('ui_retry_gif_check_b1062c5e')}
                    </button>
                  </p>
                {/if}
                {#if gifPickerOpen}
                  <GifPicker
                    trigger={gifTrigger}
                    browseEnabled={gifPickerEnabled}
                    attachDisabled={busy ||
                      !channelReady ||
                      !channel ||
                      !!editingMessage ||
                      !!selectedApplicationCommand ||
                      !canAttachFiles ||
                      uploads.length >= 10}
                    onAttach={(file) => void queueFiles([file])}
                    onSelect={chooseGif}
                    onClose={() => (gifPickerOpen = false)}
                  />
                {/if}
                {#if emojiPickerOpen}
                  <EmojiPicker
                    trigger={emojiTrigger}
                    customEmojis={pickerEmojis}
                    stickers={pickerStickers}
                    onSelect={chooseEmoji}
                    onStickerSelect={chooseSticker}
                    onClose={() => (emojiPickerOpen = false)}
                  />
                {/if}
              {:else}
                <div class="composer composer-disabled" role="note">
                  <Icon name="lock" size={18} />
                  <span
                    >{channel?.encryption_state === 'rekeying'
                      ? $t('ui_paused_the_member_list_changed_and_requires_f_53f1fd53')
                      : threadRequiresE2EEActivation(channel)
                        ? $t('ui_end_to_end_encryption_must_finish_activating__e8b41782')
                        : channel?.archived
                          ? $t('ui_this_thread_is_archived_9a952b5f')
                          : channel?.locked
                            ? $t('ui_this_post_has_been_locked_only_moderators_can_0fda33ee')
                            : $t('ui_you_do_not_have_permission_to_send_messages_i_9fd7c47b')}</span
                  >
                </div>
              {/if}
            {/if}
          </footer>
          {#if pinsOpen && canReadMessageHistory}
            <PinnedMessagesPanel
              messages={pinnedMessages}
              loading={pinsLoading}
              error={pinsError}
              onClose={() => (pinsOpen = false)}
              onJump={jumpToPinnedMessage}
              onUnpin={canPinMessages
                ? (message) => void togglePinnedMessage(message, false)
                : undefined}
              onRetry={() => void loadPins()}
            />
          {/if}
        </div>
      </div>
    {/if}
  </section>
  {#if memberRosterOpen}
    <GuildMemberRoster
      {members}
      roles={guild?.roles ?? []}
      {presenceFor}
      onProfile={openProfile}
      onMemberMenu={memberMenu.open}
      onClose={toggleMemberRoster}
    />
  {/if}
</main>

{#if threadCreateSource}
  <CreateThreadDialog
    message={threadCreateSource}
    busy={threadCreateBusy}
    error={threadCreateError}
    onCreate={createMessageThread}
    onClose={() => {
      if (!threadCreateBusy) threadCreateSource = null;
    }}
  />
{/if}

{#if pollDialogOpen}
  <CreatePollDialog
    customEmojis={pickerEmojis}
    onCreate={createPollMessage}
    onClose={() => (pollDialogOpen = false)}
  />
{/if}

{#if publicPosting.pending}
  {#key publicPosting.pending}<PublicForumConfirmation posting={publicPosting} />{/key}
{/if}

{#if forwardingMessage}
  <ForwardMessageDialog
    message={forwardingMessage}
    channels={forwardDestinations}
    onForward={submitForward}
    onClose={() => (forwardingMessage = null)}
  />
{/if}

{#if memberMenu.target}
  <DirectMessageContextMenu
    member={memberMenu.target.user}
    x={memberMenu.target.x}
    y={memberMenu.target.y}
    {currentUser}
    onClose={memberMenu.close}
    onViewProfile={(user, position) => {
      profile = { user, ...position };
    }}
    onMessage={messageUser}
    moderationActions={moderationActionsFor(memberMenu.target.user)}
    onModerate={requestModeration}
    onNotice={(message) => (saveNotice = message)}
    onError={(message) => (error = message)}
  />
{/if}

{#if profile}
  <UserProfileCard
    user={profile.user}
    profileContext="guild"
    joinedAt={memberFor(profile.user.id, profile.user.origin_domain)?.joined_at}
    presence={presenceFor(profile.user)}
    x={profile.x}
    y={profile.y}
    isSelf={Boolean(currentUser && entityKey(currentUser) === entityKey(profile.user))}
    onClose={() => (profile = null)}
    onMessage={profile.user.profile_resolved === false ? undefined : messageUser}
    moderationActions={moderationActionsFor(profile.user)}
    onModerate={requestModeration}
    roles={guild?.roles ?? []}
    roleIds={memberFor(profile.user.id, profile.user.origin_domain)?.role_ids ?? []}
    manageableRoles={manageableRolesFor(profile.user)}
    onRoleChange={changeMemberRole}
    applicationCommands={usableApplicationCommands}
    contextCommandAccountRef={currentUser ? entityRef(currentUser) : null}
    onApplicationCommand={usableApplicationCommands.length ? executeContextCommand : undefined}
  />
{/if}

<GuildNotificationModal
  guild={headerNotificationModalOpen ? guild : null}
  onClose={() => (headerNotificationModalOpen = false)}
/>
<GuildPrivacyModal
  guild={headerPrivacyModalOpen ? guild : null}
  onClose={() => (headerPrivacyModalOpen = false)}
/>

{#if eventsOpen && guild && currentUser}
  <div use:portal class="channel-dialog-layer">
    <button
      class="channel-dialog-backdrop"
      type="button"
      aria-label={$t('ui_close_scheduled_events_3ec4b194')}
      onclick={() => (eventsOpen = false)}
    ></button>
    <div
      class="channel-dialog guild-events-dialog"
      role="dialog"
      aria-modal="true"
      aria-labelledby="guild-events-dialog-title"
    >
      <header>
        <div>
          <p>{guild.name}</p>
          <h2 id="guild-events-dialog-title">{$t('ui_events_8d14f6e7')}</h2>
        </div>
        <button
          type="button"
          aria-label={$t('ui_close_7d9eb7ac')}
          onclick={() => (eventsOpen = false)}>×</button
        >
      </header>
      <div class="guild-events-dialog-body">
        {#if scheduledEventsLoading}
          <p role="status">{$t('ui_loading_events_f5b89b70')}</p>
        {:else if scheduledEventsError}
          <div class="form-error" role="alert">
            <p>{scheduledEventsError}</p>
            <button type="button" onclick={() => void openScheduledEvents()}
              >{$t('ui_try_again_d8b8392e')}</button
            >
          </div>
        {:else}
          <GuildScheduledEvents
            guildRef={entityRef(guild)}
            channels={guild.channels ?? []}
            {currentUser}
            canCreate={canCreateScheduledEvents}
            canCreateExternal={canCreateExternalEvents}
            canManageExternal={canManageExternalEvents}
            events={scheduledEvents}
            startCreating={createEventOnOpen}
            onEventsChange={(value) => (scheduledEvents = value)}
          />
        {/if}
      </div>
    </div>
  </div>
{/if}

{#if moderationDialog}
  <div
    use:portal
    class="channel-dialog-layer"
    role="presentation"
    oncontextmenu={(event) => {
      event.preventDefault();
      event.stopPropagation();
    }}
  >
    <button
      class="channel-dialog-backdrop"
      type="button"
      aria-label={$t('ui_cancel_moderation_action_1747fc6b')}
      onclick={cancelModerationDialog}
    ></button>
    <div
      class="channel-dialog confirmation-dialog"
      role="alertdialog"
      tabindex="-1"
      aria-modal="true"
      aria-labelledby="moderation-dialog-title"
      aria-busy={moderationBusy}
      onkeydown={moderationDialogKeydown}
    >
      <header>
        <div>
          <p>{$t('ui_member_moderation_0e542933')}</p>
          <h2 id="moderation-dialog-title">
            {moderationDialog.action === 'timeout'
              ? $t('ui_timeout_70594d93')
              : moderationDialog.action === 'kick'
                ? $t('ui_kick_37ca3cfb')
                : $t('ui_ban_520ed297')}
            {userDisplayName(moderationDialog.user)}?
          </h2>
        </div>
      </header>
      <form
        onsubmit={(event) => {
          event.preventDefault();
          void confirmModeration();
        }}
      >
        {#if moderationDialog.action !== 'kick'}
          <label class="channel-dialog-field">
            {$t('ui_duration_4fc52a3c')}
            <select bind:value={moderationDuration} disabled={moderationBusy}>
              {#if moderationDialog.action === 'timeout'}
                <option value="3600">{$t('ui_1_hour_f8b8883f')}</option>
                <option value="86400">{$t('ui_1_day_fa665d95')}</option>
                <option value="604800">{$t('ui_7_days_7f920bb6')}</option>
                <option value="2419200">{$t('ui_28_days_56a795b7')}</option>
              {:else}
                <option value="86400">{$t('ui_1_day_fa665d95')}</option>
                <option value="604800">{$t('ui_7_days_7f920bb6')}</option>
                <option value="2592000">{$t('ui_30_days_ffd72805')}</option>
              {/if}
              <option value="permanent">{$t('ui_permanent_455a9549')}</option>
            </select>
          </label>
        {/if}
        <label class="channel-dialog-field">
          {$t('ui_reason_f81ab834')}
          <span class="field-optional">{$t('ui_optional_59be7133')}</span>
          <textarea bind:value={moderationReason} maxlength="512" rows="3" disabled={moderationBusy}
          ></textarea>
        </label>
        {#if moderationError}<p class="form-error" role="alert">{moderationError}</p>{/if}
        <footer>
          <button class="secondary-button" type="button" onclick={cancelModerationDialog}
            >{$t('ui_cancel_19766ed6')}</button
          >
          <button class="danger-button" type="submit" disabled={moderationBusy}>
            {moderationBusy ? $t('ui_applying_3329a9bb') : $t('ui_confirm_eebdd24a')}
          </button>
        </footer>
      </form>
    </div>
  </div>
{/if}

{#if voiceMemberMenu}
  <div
    use:portal
    bind:this={voiceMemberMenuElement}
    class="channel-context-menu voice-member-context-menu"
    role="menu"
    tabindex="-1"
    aria-label={`Voice actions for ${userDisplayName(voiceMemberMenu.user)}`}
    oncontextmenu={(event) => {
      event.preventDefault();
      event.stopPropagation();
    }}
  >
    <button
      type="button"
      role="menuitem"
      tabindex="-1"
      onclick={() => viewVoiceMemberProfile(voiceMemberMenu!)}
    >
      <span>{$t('ui_view_profile_d4788f25')}</span>
    </button>
    {#if canMoveVoiceMember(voiceMemberMenu.user, voiceMemberMenu.source)}
      <button
        class="danger-item menu-separator"
        type="button"
        role="menuitem"
        tabindex="-1"
        disabled={voiceModerationBusy}
        onclick={() => void disconnectVoiceMember(voiceMemberMenu!)}
      >
        <span>{$t('ui_disconnect_from_voice_c6f23d4d')}</span>
      </button>
    {/if}
  </div>
{/if}

{#if channelMenu}
  <div
    use:portal
    bind:this={channelMenuElement}
    id="channel-context-menu"
    class="channel-context-menu"
    role="menu"
    tabindex="-1"
    aria-label={channelMenu.channel
      ? $t('ui_channel_actions_d8b6908b')
      : $t('ui_channel_list_actions_166294b9')}
    oncontextmenu={(event) => {
      event.preventDefault();
      event.stopPropagation();
    }}
    aria-busy={reorderingChannels}
  >
    {#if channelMenu.channel}
      {@const target = channelMenu.channel}
      {@const targetKind =
        target.type === 4 ? $t('ui_category_292c06f0') : $t('ui_channel_ce4683e7')}
      {@const canEditChannel = channelHasPermission(target, Permission.MANAGE_CHANNELS)}
      {@const canEditPermissions = channelHasPermission(target, Permission.MANAGE_ROLES)}
      {@const canManageChannelWebhooks =
        [0, 5, 15].includes(target.type) &&
        target.encryption_mode !== 'e2ee' &&
        channelHasPermission(target, Permission.MANAGE_WEBHOOKS)}
      {@const canCreateChannelInvite =
        target.type !== 4 && channelHasPermission(target, Permission.CREATE_INVITE)}
      {@const settingsPanel = canEditChannel
        ? 'overview'
        : canEditPermissions
          ? 'permissions'
          : canManageChannelWebhooks
            ? 'integrations'
            : 'invites'}
      {#if target.type !== 4 && guild}
        <a
          role="menuitem"
          tabindex="-1"
          href={guildChannelPath(guild, target)}
          onclick={() => closeChannelMenu(false)}
        >
          <span>{$t('ui_open_channel_c1d7ae27')}</span>
        </a>
      {/if}
      {@const readState = unreadFor(target)}
      {#if target.type !== 4 && (readState?.unread || canMarkUnread(readState)) && channelHasPermission(target, Permission.VIEW_CHANNEL) && channelHasPermission(target, Permission.READ_MESSAGE_HISTORY)}
        <button
          type="button"
          role="menuitem"
          tabindex="-1"
          disabled={markingRead}
          onclick={() => setChannelUnread(target, !readState?.unread)}
        >
          <span>{readState?.unread ? $t('chat_mark_read') : $t('chat_mark_unread')}</span>
        </button>
      {/if}
      {#if canManageChannels && target.type === 4}
        <button
          type="button"
          role="menuitem"
          tabindex="-1"
          onclick={(event) => openChannelDialog(0, target, null, event.currentTarget)}
        >
          <span>{$t('ui_create_channel_f0f88317')}</span>
        </button>
      {/if}
      {#if guild && (canEditChannel || canEditPermissions || canManageChannelWebhooks || canCreateChannelInvite)}
        <a
          class="menu-separator"
          role="menuitem"
          tabindex="-1"
          href={channelSettingsPath(guild, target, settingsPanel)}
          onclick={() => closeChannelMenu(false)}
        >
          <span
            >{canEditChannel || canEditPermissions
              ? $t('ui_edit_464c4ffd')
              : $t('ui_manage_5a234448')}
            {targetKind}</span
          >
        </a>
      {/if}
      {#if canEditChannel}
        {#if canManageChannels}
          <button
            type="button"
            role="menuitem"
            tabindex="-1"
            disabled={!canMoveChannel(target, -1)}
            onclick={() => moveChannelByStep(target, -1)}
          >
            <span>{$t('ui_move_up_c66feb5e')}</span>
          </button>
          <button
            type="button"
            role="menuitem"
            tabindex="-1"
            disabled={!canMoveChannel(target, 1)}
            onclick={() => moveChannelByStep(target, 1)}
          >
            <span>{$t('ui_move_down_40bb50da')}</span>
          </button>
        {/if}
        <button
          class="danger-item"
          type="button"
          role="menuitem"
          tabindex="-1"
          onclick={() => requestChannelDeletion(target)}
        >
          <span
            >{$t('ui_delete_value0_8782b778', {
              value0: targetKind
            })}</span
          >
        </button>
      {/if}
      {#if target.type !== 4 && guild}
        <button
          class="menu-separator"
          type="button"
          role="menuitem"
          tabindex="-1"
          onclick={(event) => copyChannelValue(absoluteChannelLink(target), event)}
        >
          <span>{$t('ui_copy_channel_link_8c2d08a0')}</span>
        </button>
      {/if}
      {#if developerMode.enabled}
        <button
          class:menu-separator={target.type === 4}
          type="button"
          role="menuitem"
          tabindex="-1"
          onclick={(event) => copyChannelValue(entityRef(target), event)}
        >
          <span
            >{$t('ui_copy_value0_id_e3110f2d', {
              value0: targetKind
            })}</span
          >
        </button>
      {/if}
    {:else if canManageChannels}
      <button
        type="button"
        role="menuitem"
        tabindex="-1"
        onclick={(event) => openChannelDialog(0, null, null, event.currentTarget)}
      >
        <span>{$t('ui_create_channel_f0f88317')}</span>
      </button>
      <button
        type="button"
        role="menuitem"
        tabindex="-1"
        onclick={(event) => openChannelDialog(4, null, null, event.currentTarget)}
      >
        <span>{$t('ui_create_category_12748aa5')}</span>
      </button>
    {/if}
  </div>
{/if}

{#if announcementFollowOpen && channel && canFollowAnnouncements}
  <div use:portal class="channel-dialog-layer">
    <button
      class="channel-dialog-backdrop"
      type="button"
      aria-label={$t('ui_close_follow_announcement_dialog_b0923785')}
      onclick={() => (announcementFollowOpen = false)}
    ></button>
    <div
      class="channel-dialog announcement-follow-dialog"
      role="dialog"
      aria-modal="true"
      aria-labelledby="announcement-follow-dialog-title"
    >
      <header>
        <div>
          <p>{$t('ui_announcement_channel_c75895c9')}</p>
          <h2 id="announcement-follow-dialog-title">{$t('ui_follow_updates_2fea7c08')}</h2>
        </div>
        <button
          type="button"
          aria-label={$t('ui_close_7d9eb7ac')}
          onclick={() => (announcementFollowOpen = false)}>×</button
        >
      </header>
      <div class="quick-invite-content">
        <AnnouncementFollowers sourceChannel={channel} {guilds} canRead mode="create" />
      </div>
    </div>
  </div>
{/if}

{#if inviteDialogOpen && guild && channel}
  <GuildInviteDialog {guild} {channel} sender={currentUser} onClose={closeQuickInvite} />
{/if}

{#if channelDeleteTarget}
  <div class="channel-dialog-layer">
    <button
      class="channel-dialog-backdrop"
      type="button"
      aria-label={$t('ui_cancel_channel_deletion_a0523eb6')}
      disabled={channelDeleteBusy}
      onclick={() => closeChannelDeleteDialog()}
    ></button>
    <div
      bind:this={channelDeleteDialog}
      class="channel-dialog confirmation-dialog"
      role="alertdialog"
      aria-modal="true"
      aria-labelledby="channel-delete-title"
      aria-describedby="channel-delete-description"
      aria-busy={channelDeleteBusy}
    >
      <header>
        <div>
          <p>{$t('ui_permanent_action_583317a2')}</p>
          <h2 id="channel-delete-title">
            {$t('ui_delete_value0_3d83de39', {
              value0: String(channelDeleteTarget.type === 4 ? 'category' : 'channel')
            })}
          </h2>
        </div>
      </header>
      <div class="confirmation-copy">
        <p id="channel-delete-description">
          <strong>“{channelDeleteTarget.name ?? $t('ui_untitled_f59ab8d1')}”</strong>
          {$t('ui_will_be_permanently_removed_value0_3fe9717e', {
            value0: String(
              channelDeleteTarget.type === 4
                ? ' The category must be empty before it can be deleted.'
                : channelDeleteTarget.type === TRACKER_CHANNEL_TYPE
                  ? ' Its statuses and tasks will be deleted with it.'
                  : ' A channel containing messages cannot be deleted.'
            )
          })}
        </p>
        {#if error}<p class="form-error" role="alert">{error}</p>{/if}
      </div>
      <footer>
        <button
          bind:this={channelDeleteCancel}
          class="secondary-button"
          type="button"
          disabled={channelDeleteBusy}
          onclick={() => closeChannelDeleteDialog()}>{$t('ui_cancel_19766ed6')}</button
        >
        <button
          class="danger-button"
          type="button"
          disabled={channelDeleteBusy}
          onclick={() => void removeChannel(channelDeleteTarget!)}
        >
          {channelDeleteBusy
            ? $t('ui_deleting_43b5894c')
            : `Delete ${channelDeleteTarget.type === 4 ? 'category' : 'channel'}`}
        </button>
      </footer>
    </div>
  </div>
{/if}

{#if channelDialogOpen}
  <div class="channel-dialog-layer">
    <button
      class="channel-dialog-backdrop"
      type="button"
      aria-label={$t('ui_close_channel_dialog_14686388')}
      onclick={() => closeChannelDialog()}
    ></button>
    <div
      bind:this={channelDialogElement}
      class="channel-dialog"
      role="dialog"
      aria-modal="true"
      aria-labelledby="channel-dialog-title"
      aria-busy={channelDialogBusy}
    >
      <header>
        <div>
          <p>{channelDialogTarget ? $t('ui_edit_464c4ffd') : $t('ui_create_4759498a')}</p>
          <h2 id="channel-dialog-title">
            {channelDialogTarget
              ? channelDialogTarget.type === 4
                ? $t('ui_edit_category_21610dd6')
                : $t('ui_edit_channel_2f3450aa')
              : channelDialogType === 4
                ? $t('ui_create_category_12748aa5')
                : $t('ui_create_channel_f0f88317')}
          </h2>
        </div>
        <button
          type="button"
          aria-label={$t('ui_close_7d9eb7ac')}
          disabled={channelDialogBusy}
          onclick={() => closeChannelDialog()}>×</button
        >
      </header>
      <form
        onsubmit={(event) => {
          event.preventDefault();
          void saveChannelDialog();
        }}
      >
        {#if !channelDialogTarget}
          <fieldset>
            <legend>{$t('ui_channel_type_33b2179a')}</legend>
            <label>
              <input type="radio" bind:group={channelDialogType} value={0} />
              <span
                ><strong>{$t('ui_text_71988c4d')}</strong><small
                  >{$t('ui_messages_images_and_files_8ccebe85')}</small
                ></span
              >
            </label>
            <label>
              <input type="radio" bind:group={channelDialogType} value={2} />
              <span
                ><strong>{$t('ui_voice_87bf2bc0')}</strong><small
                  >{$t('ui_voice_and_video_conversations_5005f918')}</small
                ></span
              >
            </label>
            <label>
              <input type="radio" bind:group={channelDialogType} value={13} />
              <span
                ><strong>{$t('ui_stage_de838855')}</strong><small
                  >{$t('ui_host_an_audience_with_speakers_f9737faa')}</small
                ></span
              >
            </label>
            <label>
              <input type="radio" bind:group={channelDialogType} value={4} />
              <span
                ><strong>{$t('ui_category_292c06f0')}</strong><small
                  >{$t('ui_organize_related_channels_7272e3fb')}</small
                ></span
              >
            </label>
            <label>
              <input type="radio" bind:group={channelDialogType} value={5} />
              <span
                ><strong>{$t('ui_announcement_028cd1c8')}</strong><small
                  >{$t('ui_broadcast_important_updates_e867a3d9')}</small
                ></span
              >
            </label>
            <label>
              <input type="radio" bind:group={channelDialogType} value={15} />
              <span
                ><strong>{$t('ui_forum_4da7bd42')}</strong><small
                  >{$t('ui_organized_posts_and_discussions_d2aa87db')}</small
                ></span
              >
            </label>
            <label>
              <input type="radio" bind:group={channelDialogType} value={TRACKER_CHANNEL_TYPE} />
              <span
                ><strong>{$t('ui_task_tracker_b7794464')}</strong><small
                  >{$t('ui_plan_and_assign_work_on_a_shared_board_6be4142e')}</small
                ></span
              >
            </label>
          </fieldset>
        {/if}
        <label class="channel-dialog-field">
          {channelDialogType === 4
            ? $t('ui_category_name_73ddd937')
            : $t('ui_channel_name_2fe4a2e8')}
          <input
            bind:this={channelDialogInput}
            bind:value={channelDialogName}
            minlength="1"
            maxlength="100"
            autocomplete="off"
            required
          />
        </label>
        {#if !channelDialogTarget && channelDialogType === TRACKER_CHANNEL_TYPE}
          <label class="channel-dialog-field">
            {$t('ui_task_key_prefix_f14da226')}
            <small>{$t('ui_optional_defaults_from_the_channel_name_c6556bb7')}</small>
            <input
              bind:value={channelDialogTrackerPrefix}
              minlength="2"
              maxlength="10"
              pattern="[A-Za-z][A-Za-z0-9]*"
              placeholder={$t('ui_e_g_raid_ec75a5bf')}
              autocomplete="off"
            />
          </label>
        {/if}
        {#if channelDialogType !== 4}
          <label class="channel-dialog-field">
            {$t('ui_category_292c06f0')}
            <select bind:value={channelDialogParent}>
              <option value="">{$t('ui_no_category_b91b9cac')}</option>
              {#each channelParentOptions(channelDialogTarget) as category (entityKey(category))}
                <option value={entityKey(category)}>{category.name}</option>
              {/each}
            </select>
          </label>
        {/if}
        {#if channelDialogError}
          <p class="form-error" role="alert">{channelDialogError}</p>
        {/if}
        <footer>
          <button
            class="quiet-button"
            type="button"
            disabled={channelDialogBusy}
            onclick={() => closeChannelDialog()}>{$t('ui_cancel_19766ed6')}</button
          >
          <button
            class="primary-button"
            disabled={channelDialogBusy || !channelDialogDirty || !channelDialogName.trim()}
          >
            {channelDialogBusy
              ? $t('ui_saving_23e39291')
              : channelDialogTarget
                ? $t('ui_save_changes_dd0ae7a5')
                : channelDialogType === 4
                  ? $t('ui_create_category_12748aa5')
                  : $t('ui_create_channel_f0f88317')}
          </button>
        </footer>
      </form>
    </div>
  </div>
{/if}
