<script module lang="ts">
  let activeMessageMenu: ((restoreFocus: boolean) => void) | null = null;

  function claimMessageMenu(close: (restoreFocus: boolean) => void) {
    if (activeMessageMenu !== close) activeMessageMenu?.(false);
    activeMessageMenu = close;
  }

  function releaseMessageMenu(close: (restoreFocus: boolean) => void) {
    if (activeMessageMenu === close) activeMessageMenu = null;
  }
</script>

<script lang="ts">
  import PreviewMarkdown from './PreviewMarkdown.svelte';
  import { visibleMessageText } from '$lib/chat/chatSyntax';
  import { classifyMessageMention, hasReplyReference } from '$lib/chat/mentions';
  import { chatEntities } from '$lib/stores/entities.svelte';
  import { verifiedMessageContent } from '$lib/chat/reconcile';
  import { protectMessage } from '$lib/chat/content-safety.svelte';
  import { t } from '$lib/ui/locale';
  import { desktopDiagnostics } from '$lib/platform/diagnostics.svelte';

  import GroupMembershipNotice from './GroupMembershipNotice.svelte';
  import AnimatedAssetImage from './AnimatedAssetImage.svelte';
  import AttachmentSpoiler from './AttachmentSpoiler.svelte';
  import { api, userErrorMessage } from '$lib/api/client';
  import type { ApplicationCommand } from '$lib/chat/application-commands';
  import {
    messageAppContextCommands,
    type AppContextCommandEntry
  } from '$lib/chat/context-commands';
  import type { InteractionRequestContext } from '$lib/chat/interaction-responses.svelte';
  import type {
    Attachment,
    Channel,
    Message,
    PresenceStatus,
    Role,
    StickerItem,
    UserSummary
  } from '$lib/chat/types';
  import type { CustomEmojiOption } from '$lib/chat/emojis';
  import {
    isSystemUser,
    SYSTEM_AVATAR_URL,
    isApplicationUser,
    userDisplayName,
    userPublicHandle
  } from '$lib/chat/users';
  import { entityRef } from '$lib/chat/refs';
  import { inviteReferencesInMessage } from '$lib/chat/invites';
  import { visibleInviteContent } from '$lib/chat/markdown';
  import { interactionAttributionText } from '$lib/chat/interaction-metadata';
  import { messagePollResult } from '$lib/chat/rich-content';
  import { botInvitesInMessage } from '$lib/chat/bot-invites';
  import { directoryProductLinksInMessage } from '$lib/chat/application-product-links';
  import {
    channelFollowSystemMessageText,
    isPublishedAnnouncement,
    MESSAGE_FLAG_IS_CROSSPOST
  } from '$lib/chat/announcements';
  import { canFavoriteUpload, uploadedGifs } from '$lib/chat/uploaded-gifs.svelte';
  import { gifFavoriteForUrl, isGifFavorite, klipyGifUrl, toggleGifFavorite } from '$lib/chat/gifs';
  import { previewableLink } from '$lib/chat/links';
  import {
    messageHasOwnReaction,
    reactionToggleState,
    recentReactions,
    rememberReaction
  } from '$lib/chat/reactions';
  import { MESSAGE_FLAG_IS_VOICE_MESSAGE } from '$lib/chat/voice-messages';
  import { stageSystemMessageText } from '$lib/chat/stage-messages';
  import { stickerFromToken, stickerUrl } from '$lib/chat/stickers';
  import { placeContextMenu } from '$lib/ui/context-menu';
  import { DISMISS_FLOATING_LAYERS_EVENT, dismissFloatingLayers } from '$lib/ui/floating-layers';
  import { portal } from '$lib/ui/portal';
  import { developerMode } from '$lib/ui/developer-mode.svelte';
  import { preferredLocale } from '$lib/ui/locale';
  import { assetUrl } from '$lib/media/assets';
  import { downloadEncryptedFile, type EncryptedFileManifest } from '$lib/e2ee/media';
  import {
    attachmentMediaPath,
    authenticatedMedia,
    copyAuthenticatedImage,
    downloadAuthenticatedMedia
  } from '$lib/media/authenticated';
  import { onDestroy, tick } from 'svelte';
  import Markdown from './Markdown.svelte';
  import MessageInvite from './MessageInvite.svelte';
  import DirectoryApplicationEmbed from './DirectoryApplicationEmbed.svelte';
  import LinkPreview from './LinkPreview.svelte';
  import ForwardedMessage from './ForwardedMessage.svelte';
  import MessageComponents from './MessageComponents.svelte';
  import MessagePoll from './MessagePoll.svelte';
  import MessagePollResult from './MessagePollResult.svelte';
  import RichEmbed from './RichEmbed.svelte';
  import MediaViewer from './MediaViewer.svelte';
  import { videoCopy } from '$lib/media/video-copy';
  import VideoPlayer from './VideoPlayer.svelte';
  import ReactionEmoji from './ReactionEmoji.svelte';
  import ReactionPicker from './ReactionPicker.svelte';
  import ReactionViewer from './ReactionViewer.svelte';
  import ReportMessageDialog from './ReportMessageDialog.svelte';
  import Toast from './Toast.svelte';
  import VoiceMessagePlayer from './VoiceMessagePlayer.svelte';
  import EncryptedMediaPreview from './EncryptedMediaPreview.svelte';
  import EncryptedVoiceMessagePlayer from './EncryptedVoiceMessagePlayer.svelte';
  import AppContextCommandMenu from './AppContextCommandMenu.svelte';

  let {
    message,
    compact = false,
    replyTarget = false,
    canEdit = false,
    canDelete = false,
    presence = 'offline',
    authorColor,
    authorIconRole,
    mentionUsers = [],
    mentionRoles = [],
    componentChannels = [],
    knownChannels = componentChannels,
    componentGuildRef = null,
    referencedMessage = null,
    pinned = false,
    onEdit,
    canReact = false,
    canReactToExisting = false,
    showPostFooter = false,
    postFollowing = false,
    postFollowDisabled = false,
    onPostFollow,
    customEmojis = [],
    reactionUserKey = '',
    onToggleReaction,
    canManageReactions = false,
    onClearReactions,
    onDelete,
    onMessageAuthor,
    onRetry,
    onViewProfile,
    onMarkUnread,
    onMarkRead,
    markingRead = false,
    onReply,
    onForward,
    forwardUnavailableReason = null,
    onPublish,
    publishing = false,
    applicationCommands = [],
    contextCommandAccountRef = null,
    onApplicationCommand,
    resolveInteractionRequest,
    onCreateThread,
    onOpenThread,
    onOpenThreads,
    onJumpToReference,
    onTogglePin,
    canClosePoll = false,
    onMessageUpdate,
    moderationActions = [],
    onModerate,
    domIdPrefix = 'message',
    actionsEnabled = true,
    timestampFormat = 'time'
  }: {
    message: Message;
    compact?: boolean;
    replyTarget?: boolean;
    canEdit?: boolean;
    canDelete?: boolean;
    presence?: PresenceStatus;
    authorColor?: string;
    authorIconRole?: Role;
    mentionUsers?: UserSummary[];
    mentionRoles?: Role[];
    componentChannels?: Channel[];
    knownChannels?: Channel[];
    componentGuildRef?: string | null;
    referencedMessage?: Message | null;
    pinned?: boolean;
    onEdit?: (message: Message) => void;
    onDelete?: (message: Message) => void;
    canReact?: boolean;
    canReactToExisting?: boolean;
    showPostFooter?: boolean;
    postFollowing?: boolean;
    postFollowDisabled?: boolean;
    onPostFollow?: (following: boolean) => Promise<void> | void;
    customEmojis?: CustomEmojiOption[];
    reactionUserKey?: string;
    onToggleReaction?: (message: Message, emoji: string, remove: boolean) => void;
    canManageReactions?: boolean;
    onClearReactions?: (message: Message, emoji?: string) => Promise<void> | void;
    onMessageAuthor?: (message: Message) => void;
    onRetry?: (message: Message) => void;
    onViewProfile?: (message: Message, event: MouseEvent) => void;
    onMarkUnread?: (message: Message) => void;
    onMarkRead?: () => Promise<unknown> | unknown;
    markingRead?: boolean;
    onReply?: (message: Message) => void;
    onForward?: (message: Message) => void;
    forwardUnavailableReason?: string | null;
    onPublish?: (message: Message) => void;
    publishing?: boolean;
    applicationCommands?: ApplicationCommand[];
    contextCommandAccountRef?: string | null;
    onApplicationCommand?: (command: ApplicationCommand, target: Message | UserSummary) => void;
    resolveInteractionRequest?: (applicationRef: string) => Promise<InteractionRequestContext>;
    onCreateThread?: (message: Message) => void;
    onOpenThread?: (thread: Channel) => void;
    onOpenThreads?: () => void;
    onJumpToReference?: (message: Message) => void;
    onTogglePin?: (message: Message, pinned: boolean, skipConfirmation: boolean) => void;
    canClosePoll?: boolean;
    onMessageUpdate?: (message: Message) => void;
    moderationActions?: Array<{ id: 'kick' | 'timeout' | 'ban'; label: string }>;
    onModerate?: (user: UserSummary, action: 'kick' | 'timeout' | 'ban') => void;
    domIdPrefix?: string;
    actionsEnabled?: boolean;
    timestampFormat?: 'time' | 'date-time';
  } = $props();

  let menuOpen = $state(false);
  let menuElement = $state<HTMLElement | null>(null);
  let rowElement = $state<HTMLElement | null>(null);
  let rowHovered = $state(false);
  let menuTrigger: HTMLElement | null = null;
  let menuAnchorX = 0;
  let menuAnchorY = 0;
  let deleting = $state(false);
  let pinBusy = $state(false);
  let confirmingDelete = $state(false);
  let deleteConfirmationButton = $state<HTMLButtonElement | null>(null);
  let feedback = $state('');
  let bookmarked = $state(false);
  let bookmarkBusy = $state(false);
  let bookmarkError = $state('');
  async function loadBookmark() {
    if (bookmarkBusy) return;
    bookmarkBusy = true;
    bookmarkError = '';
    try {
      const status = await api<{ bookmarked: boolean }>(
        `/users/@me/inbox/bookmarks/${encodeURIComponent(entityRef(message))}`
      );
      bookmarked = status.bookmarked;
    } catch (error) {
      bookmarkError = userErrorMessage(error, 'Could not load bookmark. Reopen the menu to retry.');
    } finally {
      bookmarkBusy = false;
    }
  }
  async function toggleBookmark() {
    if (bookmarkBusy || bookmarkError) return;
    bookmarkBusy = true;
    try {
      await api(`/users/@me/inbox/bookmarks/${encodeURIComponent(entityRef(message))}`, {
        method: bookmarked ? 'DELETE' : 'PUT'
      });
      bookmarked = !bookmarked;
      closeMenu();
    } catch (error) {
      bookmarkError = userErrorMessage(
        error,
        'Could not update bookmark. Reopen the menu to retry.'
      );
    } finally {
      bookmarkBusy = false;
    }
  }

  let reportNotice = $state('');
  let mediaViewer = $state<Attachment | null>(null);
  let reactionPickerOpen = $state(false);
  let reactionViewerOpen = $state(false);
  let reportDialogOpen = $state(false);
  let attachmentReport = $state<{
    message: Message;
    attachment: Attachment;
    label: string;
    manifest?: EncryptedFileManifest;
  } | null>(null);
  let contextAttachment = $state<{
    attachment: Attachment;
    label: string;
    manifest?: EncryptedFileManifest;
  } | null>(null);
  const appContextCommands = $derived(messageAppContextCommands(applicationCommands, message));
  let reactionViewerInitialEmoji = $state<string | undefined>(undefined);
  let reactionViewerReturnFocus: HTMLElement | null = null;
  let storedReactions = $derived(recentReactions(reactionUserKey, Infinity));
  // Recents are shared between rooms. Custom reactions must still be available
  // in this room after server membership or emoji role changes.
  const recentReactionValues = $derived(
    storedReactions
      .filter(
        (value) => !value.startsWith('<') || customEmojis.some((emoji) => emoji.value === value)
      )
      .slice(0, 4)
  );
  const hoverQuickReactions = $derived(recentReactionValues.slice(0, 3));
  const hoverCanReact = $derived(Boolean(canReact && onToggleReaction));
  const hoverHasMessageActions = $derived(
    Boolean(onReply || onForward || forwardUnavailableReason)
  );
  function refreshRecentReactions() {
    storedReactions = recentReactions(reactionUserKey, Infinity);
  }
  let reactionBusy = $state(false);
  let mediaFailures = $state<Record<string, string>>({});
  let mediaAttempts = $state<Record<string, number>>({});
  let attachmentActionError = $state('');
  let menuListenersActive = false;
  let reactionPickerOnly = false;
  const closeExclusiveMenu = (restoreFocus: boolean) => closeMenu(restoreFocus);
  const reference = $derived(referencedMessage ?? message.referenced_message ?? null);
  const resolvedReference = $derived(chatEntities.isMessageBlocked(reference) ? null : reference);
  const presentedMessage = $derived(
    protectMessage(message.message_type === 21 && resolvedReference ? resolvedReference : message)
  );
  const safetyRestricted = $derived(
    Boolean(
      presentedMessage.safety_state ||
      presentedMessage.safety_hidden ||
      presentedMessage.safety_unavailable
    )
  );
  const joinNotice = $derived(
    message.message_type === 7 &&
      !message.e2ee &&
      !message.deleted_at &&
      !safetyRestricted &&
      !presentedMessage.content_unavailable
  );
  const waved = $derived(messageHasOwnReaction(message, '👋'));
  const waves = $derived(message.reaction_counts?.['👋'] ?? 0);
  const canWave = $derived(
    onToggleReaction &&
      (waved || canReact || (canReactToExisting && waves > 0)) &&
      reactionUserKey !== entityRef({ id: message.author_id, origin_domain: message.author_domain })
  );
  const reactionEntries = $derived(
    Object.entries(message.reaction_counts ?? {}).filter(([emoji]) => !joinNotice || emoji !== '👋')
  );
  const stageSystemNotice = $derived([27, 28, 29, 31].includes(message.message_type));
  const pinSystemNotice = $derived(message.message_type === 6);
  const channelFollowSystemNotice = $derived(message.message_type === 12);
  const groupSystemNotice = $derived(
    joinNotice || [3, 4, 5, 6, 12, 18].includes(message.message_type) || stageSystemNotice
  );
  const threadCreatedNotice = $derived(message.message_type === 18);
  const pinnableMessage = $derived([0, 19, 20, 23].includes(message.message_type));
  $effect(() => {
    if (safetyRestricted) {
      mediaViewer = null;
      contextAttachment = null;
      menuOpen = false;
    }
  });
  const pollResult = $derived(messagePollResult(presentedMessage, resolvedReference));
  const richPresentationVerified = $derived(
    !presentedMessage.e2ee || presentedMessage.e2ee_verified === true
  );
  const isAnnouncementCopy = $derived(
    Boolean(Number(presentedMessage.flags ?? 0) & MESSAGE_FLAG_IS_CROSSPOST)
  );
  const hasForwardedSnapshot = $derived(
    Boolean(presentedMessage.message_snapshots?.length) ||
      Boolean(presentedMessage.forwarded_message_ref && !isAnnouncementCopy)
  );
  const renderedContent = $derived(verifiedMessageContent(presentedMessage));

  function replyReferencePreview(reference: Message): string {
    if (reference.deleted_at) return 'Message removed';
    if (reference.content_unavailable) return 'Original message unavailable';
    if (reference.e2ee && reference.e2ee_verified !== true) {
      return 'Encrypted message unavailable';
    }
    return (reference.e2ee ? reference.decrypted_content : reference.content) || 'Attachment';
  }

  function threadLastMessagePreview(last: Message): string {
    if (last.deleted_at) return 'Message removed';
    if (last.content_unavailable) return 'Message unavailable';
    if (last.e2ee && last.e2ee_verified !== true) return $t('ui_encrypted_message_4cc7138f');
    const text = (last.e2ee ? last.decrypted_content : last.content)?.trim();
    if (text) return text;
    const count = last.attachments?.length ?? 0;
    if (count === 1) return 'Attachment';
    if (count > 1) return `${count} attachments`;
    return $t('ui_open_thread_a901aa25');
  }

  function formatThreadRelativeTime(value: string): string {
    const timestamp = Date.parse(value);
    if (!Number.isFinite(timestamp)) return '';
    const seconds = Math.max(0, Math.floor((Date.now() - timestamp) / 1000));
    if (seconds < 60) return 'just now';
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return `${minutes}m ago`;
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return `${hours}h ago`;
    const days = Math.floor(hours / 24);
    if (days < 30) return `${days}d ago`;
    return new Date(timestamp).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
  }
  const stageSystemText = $derived(
    stageSystemMessageText(message.message_type, authorName(), renderedContent)
  );
  const channelFollowSystemText = $derived(
    channelFollowSystemMessageText(message, knownChannels, authorName())
  );
  const mentioned = $derived(classifyMessageMention(message, chatEntities.currentUser).isDirect);
  const hasMessageReference = $derived(hasReplyReference(message));
  const replyAuthorMentioned = $derived(
    resolvedReference &&
      classifyMessageMention(message, {
        id: resolvedReference.author_id,
        origin_domain: resolvedReference.author_domain
      }).isDirect
  );
  const interactionAttribution = $derived(interactionAttributionText(message));

  const editAvailable = $derived(
    !safetyRestricted &&
      !groupSystemNotice &&
      canEdit &&
      !message.poll &&
      !(message.flags & MESSAGE_FLAG_IS_VOICE_MESSAGE) &&
      ![6, 12, 46].includes(message.message_type) &&
      (!message.e2ee || message.e2ee_verified === true) &&
      !message.deleted_at &&
      !message.pending &&
      !message.queued
  );
  const deleteAvailable = $derived(
    !safetyRestricted &&
      !message.safety_locked &&
      (!groupSystemNotice || channelFollowSystemNotice) &&
      Boolean(onDelete) &&
      canDelete &&
      !message.deleted_at &&
      !message.pending &&
      !message.queued
  );
  const publishAvailable = $derived(
    !safetyRestricted &&
      Boolean(onPublish) &&
      !message.deleted_at &&
      !isPublishedAnnouncement(message)
  );
  const menuAvailable = $derived(
    !safetyRestricted &&
      (!groupSystemNotice || channelFollowSystemNotice) &&
      !presentedMessage.content_unavailable &&
      actionsEnabled &&
      !message.pending &&
      !message.queued
  );
  let shiftHeld = $state(false);
  const quickActions = $derived(
    rowHovered &&
      shiftHeld &&
      !menuOpen &&
      menuAvailable &&
      !groupSystemNotice &&
      !message.deleted_at
  );

  $effect(() => {
    if (!rowHovered) return;
    const update = (event: KeyboardEvent) => {
      if (event.key === 'Shift') shiftHeld = event.type === 'keydown';
    };
    const reset = () => (shiftHeld = false);
    window.addEventListener('keydown', update, true);
    window.addEventListener('keyup', update, true);
    window.addEventListener('blur', reset);
    return () => {
      window.removeEventListener('keydown', update, true);
      window.removeEventListener('keyup', update, true);
      window.removeEventListener('blur', reset);
    };
  });

  // Avoid fetching bookmarks for every row crossed while holding Shift.
  let bookmarkWaiting = $state(false);
  $effect(() => {
    if (!quickActions) return;
    bookmarkWaiting = true;
    const timer = setTimeout(() => {
      bookmarkWaiting = false;
      void loadBookmark();
    }, 180);
    return () => clearTimeout(timer);
  });

  const bookmarkLabel = $derived(
    bookmarkBusy || (quickActions && bookmarkWaiting)
      ? $t('chat_loading')
      : bookmarked
        ? $t('chat_remove_bookmark')
        : $t('chat_bookmark_message')
  );

  // Automatic previews may only use plaintext. Encrypted invitations are recognized locally.
  const previewableContent = $derived(
    presentedMessage.e2ee || !renderedContent ? null : visibleMessageText(renderedContent)
  );
  const inviteContent = $derived(
    presentedMessage.e2ee && renderedContent && !(presentedMessage.flags & 4)
      ? visibleInviteContent(renderedContent)
      : previewableContent
  );
  const inviteReferences = $derived(inviteContent ? inviteReferencesInMessage(inviteContent) : []);
  const botInviteReferences = $derived(inviteContent ? botInvitesInMessage(inviteContent) : []);
  const inviteConsentScope = $derived(
    presentedMessage.e2ee
      ? `${entityRef(message)}:${entityRef(presentedMessage)}:${presentedMessage.edited_at ?? ''}:${renderedContent}`
      : null
  );
  const directoryProductReferences = $derived(
    previewableContent ? directoryProductLinksInMessage(previewableContent) : []
  );
  const gifUrl = $derived(klipyGifUrl(previewableContent));
  const legacySticker = $derived(renderedContent ? stickerFromToken(renderedContent) : null);
  const stickerItems = $derived<StickerItem[]>(presentedMessage.sticker_items ?? []);
  let gifFavorited = $derived(gifUrl ? isGifFavorite(gifUrl) : false);
  const linkPreviewUrl = $derived(previewableLink(previewableContent));

  function attachmentKey(attachment: Attachment): string {
    return `${attachment.id}@${attachment.origin_domain}`;
  }

  async function downloadDecryptedAttachment(manifest: EncryptedFileManifest) {
    attachmentActionError = '';
    const matching = message.attachments?.find(
      (item) =>
        item.id === manifest.attachment_id && item.origin_domain === manifest.attachment_domain
    );
    try {
      await downloadEncryptedFile(manifest, matching?.history_media_url);
    } catch (caught) {
      attachmentActionError = userErrorMessage(
        caught,
        $t('ui_could_not_decrypt_this_file_on_this_device_386516e4')
      );
    }
  }

  function failureKey(attachment: Attachment) {
    return attachmentKey(attachment) + (videoCopy(attachment) ? '/h264' : '');
  }

  function markMediaFailed(attachment: Attachment, event: Event) {
    desktopDiagnostics.recordAttachmentIssue(presentedMessage, 'load_failed', attachment);
    const target = event.currentTarget as HTMLImageElement | HTMLVideoElement;
    mediaFailures = {
      ...mediaFailures,
      [failureKey(attachment)]:
        target.dataset.mediaErrorMessage ??
        `Could not load ${attachment.filename}. Check your connection and try again.`
    };
  }

  function retryMedia(attachment: Attachment) {
    const key = attachmentKey(attachment);
    const nextFailures = { ...mediaFailures };
    delete nextFailures[failureKey(attachment)];
    mediaFailures = nextFailures;
    mediaAttempts = { ...mediaAttempts, [key]: (mediaAttempts[key] ?? 0) + 1 };
  }

  async function downloadAttachment(attachment: Attachment) {
    attachmentActionError = '';
    try {
      await downloadAuthenticatedMedia(
        {
          path: attachmentMediaPath(
            attachment.origin_domain,
            attachment.id,
            'original',
            attachment.history_media_url
          ),
          contentType: attachment.content_type
        },
        attachment.filename
      );
    } catch (caught) {
      attachmentActionError = userErrorMessage(
        caught,
        `Could not download ${attachment.filename}. Try again.`
      );
    }
  }

  async function copyImage(attachment: Attachment, event: MouseEvent) {
    event.stopPropagation();
    closeMenu(false);
    feedback = '';
    try {
      await copyAuthenticatedImage({
        path: attachmentMediaPath(
          attachment.origin_domain,
          attachment.id,
          'original',
          attachment.history_media_url
        ),
        contentType: attachment.content_type
      });
      feedback = 'Image copied to clipboard.';
    } catch (caught) {
      feedback = userErrorMessage(
        caught,
        $t('ui_could_not_copy_this_image_on_this_device_9f40ad37')
      );
    }
  }

  function authorName(): string {
    if (message.content_unavailable) return 'Original message';
    return (
      message.webhook?.name ??
      (message.author ? userDisplayName(message.author) : null) ??
      'Unknown author'
    );
  }

  function openProjectedThread(event: MouseEvent) {
    event.stopPropagation();
    if (message.thread) onOpenThread?.(message.thread);
  }

  function openThreadDirectory(event: MouseEvent) {
    event.stopPropagation();
    onOpenThreads?.();
  }

  function visibleTime(): string {
    const createdAt = new Date(message.created_at ?? '');
    if (Number.isNaN(createdAt.getTime())) return '';
    if (timestampFormat === 'date-time') {
      return createdAt.toLocaleString(preferredLocale(), {
        dateStyle: 'medium',
        timeStyle: 'short'
      });
    }
    return createdAt.toLocaleTimeString(preferredLocale(), {
      hour: '2-digit',
      minute: '2-digit'
    });
  }

  function accessibleTime(): string {
    const createdAt = new Date(message.created_at ?? '');
    if (Number.isNaN(createdAt.getTime())) return 'Time unavailable';
    return createdAt.toLocaleString(preferredLocale(), {
      dateStyle: 'long',
      timeStyle: 'short'
    });
  }

  function menuItems(): HTMLElement[] {
    return Array.from(
      menuElement?.querySelectorAll<HTMLElement>('[role="menuitem"]:not([disabled])') ?? []
    );
  }

  function showMenu(
    pointerX: number,
    pointerY: number,
    trigger: HTMLElement | null,
    pickerOnly = false
  ) {
    dismissFloatingLayers();
    claimMessageMenu(closeExclusiveMenu);
    menuAnchorX = pointerX;
    menuAnchorY = pointerY;
    menuTrigger = trigger;
    reactionPickerOpen = pickerOnly;
    reactionPickerOnly = pickerOnly;
    menuOpen = true;
    if (!pickerOnly && !message.deleted_at) void loadBookmark();
    addMenuListeners();
    void tick().then(() => {
      refreshRecentReactions();
      if (!menuOpen || !menuElement) return;
      placeContextMenu(menuElement, pointerX, pointerY);
      if (reactionPickerOpen) menuElement.querySelector<HTMLInputElement>('input')?.focus();
      else menuItems()[0]?.focus();
    });
  }

  function showContextMenu(event: MouseEvent) {
    if (!menuAvailable) return;
    event.preventDefault();
    event.stopPropagation();
    const target = event.currentTarget as HTMLElement;
    const bounds = target.getBoundingClientRect();
    const pointerX = event.clientX || bounds.left + Math.min(bounds.width / 2, 24);
    const pointerY = event.clientY || bounds.top + Math.min(bounds.height / 2, 24);
    const focused = document.activeElement;
    showMenu(
      pointerX,
      pointerY,
      focused instanceof HTMLElement && rowElement?.contains(focused) ? focused : rowElement
    );
  }

  function openContextMenu(event: MouseEvent) {
    contextAttachment = null;
    showContextMenu(event);
  }

  function openAttachmentContextMenu(
    attachment: Attachment,
    label: string,
    event: MouseEvent,
    manifest?: EncryptedFileManifest
  ) {
    contextAttachment = { attachment, label, manifest };
    showContextMenu(event);
  }

  function openKeyboardMenu(event: MouseEvent) {
    event.preventDefault();
    event.stopPropagation();
    contextAttachment = null;
    const trigger = event.currentTarget as HTMLButtonElement;
    const bounds = rowElement?.getBoundingClientRect() ?? trigger.getBoundingClientRect();
    showMenu(bounds.left + Math.min(bounds.width / 2, 32), bounds.top + 24, trigger);
  }

  function editMessage(event: MouseEvent) {
    if (!editAvailable) return;
    event.stopPropagation();
    closeMenu(true);
    onEdit?.(message);
  }

  function replyToMessage(event: MouseEvent) {
    event.stopPropagation();
    closeMenu(false);
    onReply?.(message);
  }

  function forwardMessage(event: MouseEvent) {
    event.stopPropagation();
    closeMenu(false);
    onForward?.(message);
  }

  function runApplicationCommand(entry: AppContextCommandEntry) {
    closeMenu(false);
    onApplicationCommand?.(entry.command, entry.target);
  }

  function createThread(event: MouseEvent) {
    event.stopPropagation();
    closeMenu(false);
    onCreateThread?.(message);
  }

  function jumpToReference(event: MouseEvent) {
    event.preventDefault();
    event.stopPropagation();
    onJumpToReference?.(message);
  }

  async function togglePin(event: MouseEvent) {
    if (pinBusy) return;
    event.stopPropagation();
    closeMenu(false);
    pinBusy = true;
    try {
      await onTogglePin?.(message, !pinned, event.shiftKey);
    } finally {
      pinBusy = false;
    }
  }

  const menuUpload = $derived(
    contextAttachment &&
      !contextAttachment.manifest &&
      canFavoriteUpload(contextAttachment.attachment)
      ? contextAttachment.attachment
      : null
  );

  function favoriteUpload(event: MouseEvent, attachment: Attachment) {
    event.stopPropagation();
    uploadedGifs.toggle({
      id: attachment.id,
      origin_domain: attachment.origin_domain,
      title: attachment.filename
    });
    if (contextAttachment) closeMenu(true);
  }

  function favoriteGif(event: MouseEvent) {
    event.stopPropagation();
    if (!gifUrl) return;
    const result = toggleGifFavorite(gifFavoriteForUrl(gifUrl));
    gifFavorited = result.favorite;
    feedback = result.favorite ? 'GIF added to favorites.' : 'GIF removed from favorites.';
    closeMenu(true);
  }

  async function toggleReaction(value: string, event?: MouseEvent) {
    event?.stopPropagation();
    if (!onToggleReaction || reactionBusy) return;
    const state = reactionToggleState(message, value);
    if (!state || (!state.remove && !canReact && !(canReactToExisting && state.exists))) return;
    reactionBusy = true;
    if (!state.remove) {
      rememberReaction(reactionUserKey, state.emoji);
      refreshRecentReactions();
    }
    closeMenu(reactionPickerOnly);
    try {
      await onToggleReaction(message, state.emoji, state.remove);
    } finally {
      reactionBusy = false;
    }
  }

  function openReactionPicker(event: MouseEvent) {
    event.stopPropagation();
    reactionPickerOnly = false;
    reactionPickerOpen = true;
    void tick().then(() => {
      if (menuOpen && menuElement) {
        placeContextMenu(menuElement, menuAnchorX, menuAnchorY);
        menuElement.querySelector<HTMLInputElement>('input')?.focus();
      }
    });
  }

  function openInlineReactionPicker(event: MouseEvent) {
    event.stopPropagation();
    const trigger = event.currentTarget as HTMLButtonElement;
    const bounds = trigger.getBoundingClientRect();
    showMenu(bounds.left, bounds.bottom, trigger, true);
  }

  function openReactionViewer(event: MouseEvent) {
    event.stopPropagation();
    reactionViewerReturnFocus = menuTrigger ?? rowElement;
    reactionViewerInitialEmoji = Object.keys(message.reaction_counts ?? {})[0];
    closeMenu(false);
    reactionViewerOpen = true;
  }

  function closeReactionViewer() {
    reactionViewerOpen = false;
    const returnFocus = reactionViewerReturnFocus;
    reactionViewerReturnFocus = null;
    if (returnFocus?.isConnected) {
      void tick().then(() => returnFocus.focus());
    }
  }

  function openAttachmentReport(
    attachment: Attachment,
    label: string,
    event?: MouseEvent,
    manifest?: EncryptedFileManifest
  ) {
    event?.stopPropagation();
    attachmentReport = { message: presentedMessage, attachment, label, manifest };
  }

  function reportMessageFromMenu(event: MouseEvent) {
    event.stopPropagation();
    const selected = contextAttachment;
    closeMenu(false);
    if (selected) {
      openAttachmentReport(selected.attachment, selected.label, undefined, selected.manifest);
    } else {
      reportDialogOpen = true;
    }
    contextAttachment = null;
  }

  function reportSubmitted() {
    feedback = 'Report submitted to Trust & Safety.';
    reportNotice = feedback;
  }

  function attachmentForManifest(manifest: EncryptedFileManifest): Attachment | null {
    if (!manifest.attachment_id || !manifest.attachment_domain) return null;
    return (
      presentedMessage.attachments?.find(
        (attachment) =>
          attachment.id === manifest.attachment_id &&
          attachment.origin_domain === manifest.attachment_domain
      ) ?? null
    );
  }

  function requestDelete(event: MouseEvent) {
    if (!deleteAvailable) return;
    event.stopPropagation();
    if (event.shiftKey) return deleteMessage(event);
    confirmingDelete = true;
    void tick().then(() => deleteConfirmationButton?.focus());
  }

  function cancelDelete(event: MouseEvent) {
    event.stopPropagation();
    confirmingDelete = false;
    void tick().then(() =>
      menuItems()
        .find((item) => item.classList.contains('danger-item'))
        ?.focus()
    );
  }

  async function deleteMessage(event: MouseEvent) {
    if (!deleteAvailable || deleting) return;
    event.stopPropagation();
    closeMenu(true);
    deleting = true;
    try {
      await onDelete?.(message);
    } finally {
      deleting = false;
    }
  }

  function messageAuthor(event: MouseEvent) {
    event.stopPropagation();
    closeMenu(true);
    onMessageAuthor?.(message);
  }

  function publishMessage(event: MouseEvent) {
    event.stopPropagation();
    closeMenu(true);
    if (!publishing) onPublish?.(message);
  }

  function viewProfile(event: MouseEvent) {
    event.stopPropagation();
    closeMenu(false);
    onViewProfile?.(message, event);
  }

  function moderateAuthor(action: 'kick' | 'timeout' | 'ban', event: MouseEvent) {
    event.stopPropagation();
    const author = message.author;
    closeMenu(false);
    if (author) onModerate?.(author, action);
  }

  async function copy(value: string, event: MouseEvent) {
    event.stopPropagation();
    closeMenu(true);
    feedback = '';
    await tick();
    try {
      await navigator.clipboard.writeText(value);
      feedback = 'Copied to clipboard.';
    } catch {
      feedback = 'Browser denied clipboard access. Allow clipboard permission and try again.';
    }
  }

  function messageLink(): string {
    return `${window.location.origin}${window.location.pathname}${window.location.search}#message-${entityRef(message)}`;
  }

  function postLink(): string {
    return `${window.location.origin}${window.location.pathname}${window.location.search}`;
  }

  function closeMenu(restoreFocus = true) {
    if (!menuOpen) return;
    menuOpen = false;
    confirmingDelete = false;
    removeMenuListeners();
    releaseMessageMenu(closeExclusiveMenu);
    const trigger = menuTrigger;
    reactionPickerOpen = false;
    reactionPickerOnly = false;
    menuTrigger = null;
    if (restoreFocus && trigger?.isConnected) void tick().then(() => trigger.focus());
  }

  function menuKeydown(event: KeyboardEvent) {
    const items = menuItems();
    if (!items.length) return;
    const current = items.findIndex((item) => item === document.activeElement);
    let next = current;
    if (event.key === 'ArrowDown') next = current < 0 ? 0 : (current + 1) % items.length;
    else if (event.key === 'ArrowUp')
      next = current < 0 ? items.length - 1 : (current - 1 + items.length) % items.length;
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = items.length - 1;
    else if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      closeMenu(true);
      return;
    } else if (event.key === 'Tab') {
      closeMenu(false);
      return;
    } else return;
    event.preventDefault();
    event.stopPropagation();
    items[next]?.focus();
  }

  function windowKeydown(event: KeyboardEvent) {
    if (event.key === 'Escape') closeMenu(true);
  }

  function windowClick(event: MouseEvent) {
    if (!menuElement?.contains(event.target as Node)) closeMenu(false);
  }

  function addMenuListeners() {
    if (menuListenersActive) return;
    menuListenersActive = true;
    window.addEventListener('click', windowClick);
    window.addEventListener('keydown', windowKeydown);
    window.addEventListener('resize', windowResize);
    window.addEventListener('scroll', windowScroll, true);
    window.addEventListener('contextmenu', windowContextMenu);
    window.addEventListener(DISMISS_FLOATING_LAYERS_EVENT, windowDismissFloatingLayers);
  }

  function removeMenuListeners() {
    if (!menuListenersActive) return;
    menuListenersActive = false;
    window.removeEventListener('click', windowClick);
    window.removeEventListener('keydown', windowKeydown);
    window.removeEventListener('resize', windowResize);
    window.removeEventListener('scroll', windowScroll, true);
    window.removeEventListener('contextmenu', windowContextMenu);
    window.removeEventListener(DISMISS_FLOATING_LAYERS_EVENT, windowDismissFloatingLayers);
  }

  function windowResize() {
    closeMenu(true);
  }

  function windowScroll(event: Event) {
    if (menuElement && event.composedPath().includes(menuElement)) return;
    closeMenu(true);
  }

  function windowContextMenu(event: MouseEvent) {
    if (
      !menuElement?.contains(event.target as Node) &&
      !rowElement?.contains(event.target as Node)
    ) {
      closeMenu(false);
    }
  }

  function windowDismissFloatingLayers() {
    closeMenu(false);
  }

  onDestroy(() => {
    removeMenuListeners();
    releaseMessageMenu(closeExclusiveMenu);
  });
</script>

<!-- eslint-disable svelte/no-navigation-without-resolve -- authenticated media URLs are API resources, not Svelte routes -->

{#if !chatEntities.isMessageBlocked(message)}
  <article
    bind:this={rowElement}
    class:sending={message.pending ||
      message.delivery_status === 'pending' ||
      message.delivery_status === 'retrying'}
    class:failed={message.failed || message.delivery_status === 'failed'}
    class:compact
    class:mentioned
    class:reply-target={replyTarget}
    class:group-system-notice={groupSystemNotice}
    class:menu-open={menuOpen}
    class:confirming-delete={confirmingDelete && deleteAvailable && !reactionPickerOpen}
    class="message-row"
    id={`${domIdPrefix}-${entityRef(message)}`}
    oncontextmenu={openContextMenu}
    onpointerenter={(event) => {
      if (event.pointerType !== 'touch') {
        shiftHeld = event.shiftKey;
        rowHovered = true;
        if (hoverCanReact) refreshRecentReactions();
      }
    }}
    onpointerleave={() => (rowHovered = false)}
    onfocusin={() => {
      if (hoverCanReact) refreshRecentReactions();
    }}
  >
    <span class="visually-hidden" role="status" aria-live="polite">{feedback}</span>
    {#if mentioned && hasMessageReference}
      <span class="visually-hidden">{$t('reply_mentioned_you')}</span>
    {/if}
    {#if menuAvailable}
      <button
        class="visually-hidden"
        type="button"
        aria-label={`Open actions for message from ${authorName()} at ${accessibleTime()}`}
        aria-haspopup="menu"
        aria-expanded={menuOpen}
        aria-controls={menuOpen ? `${domIdPrefix}-actions-${entityRef(message)}` : undefined}
        onclick={openKeyboardMenu}
      >
        {$t('ui_message_actions_f532ee1f')}
      </button>
    {/if}
    {#if !groupSystemNotice && (quickActions || hoverCanReact || hoverHasMessageActions) && !message.deleted_at && menuAvailable}
      <div
        class="message-hover-toolbar"
        class:expanded={quickActions}
        aria-label={$t('ui_message_quick_actions_a394f823')}
      >
        {#if quickActions}
          {#if developerMode.enabled}
            <button
              type="button"
              title={$t('ui_copy_message_id_39aa2abb')}
              aria-label={$t('ui_copy_message_id_39aa2abb')}
              onclick={(event) => copy(entityRef(message), event)}
            >
              <svg viewBox="0 0 24 24" aria-hidden="true"
                ><path d="M9 3 7 21m10-18-2 18M3 9h18M2 15h18" /></svg
              >
            </button>
          {/if}
          <button
            type="button"
            title={$t('ui_copy_message_link_abf4d193')}
            aria-label={$t('ui_copy_message_link_abf4d193')}
            onclick={(event) => copy(messageLink(), event)}
          >
            <svg viewBox="0 0 24 24" aria-hidden="true"
              ><path
                d="M10 13a5 5 0 0 0 7.5.5l2-2a5 5 0 0 0-7-7l-1.2 1.2 M14 11a5 5 0 0 0-7.5-.5l-2 2a5 5 0 0 0 7 7l1.2-1.2"
              /></svg
            >
          </button>
          {#if onMarkUnread}
            <button
              type="button"
              title={$t('chat_mark_unread')}
              aria-label={$t('chat_mark_unread')}
              disabled={markingRead}
              onclick={() => onMarkUnread?.(message)}
            >
              <svg viewBox="0 0 24 24" aria-hidden="true"
                ><path
                  d="M20 12a8 8 0 0 1-8 8H3l2-4A8 8 0 0 1 13 4 M22 6a3 3 0 1 1-6 0 3 3 0 1 1 6 0"
                /></svg
              >
            </button>
          {/if}
          <button
            type="button"
            title={bookmarkError || bookmarkLabel}
            aria-label={bookmarkError || bookmarkLabel}
            disabled={bookmarkWaiting || bookmarkBusy || !!bookmarkError}
            aria-pressed={bookmarked}
            onclick={() => void toggleBookmark()}
          >
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 3h12v18l-6-4-6 4V3Z" /></svg>
          </button>
          {#if onTogglePin && pinnableMessage}
            {@const pinLabel = pinned
              ? $t('ui_unpin_message_be8d20ff')
              : $t('ui_pin_message_b936d778')}
            <button
              type="button"
              title={pinLabel}
              aria-label={pinLabel}
              disabled={pinBusy}
              aria-pressed={pinned}
              onclick={togglePin}
            >
              <svg viewBox="0 0 24 24" aria-hidden="true"
                ><path d="m14 3 7 7-3 1-4 4v4l-9-9h4l4-4Z M9 15l-6 6" /></svg
              >
            </button>
          {/if}
        {/if}
        {#if hoverCanReact}
          {#if !quickActions}
            {#each hoverQuickReactions as emoji (emoji)}
              {@const active = messageHasOwnReaction(message, emoji)}
              <button
                class="quick-reaction"
                class:active
                type="button"
                disabled={reactionBusy}
                aria-pressed={active}
                title={`React with ${emoji}`}
                aria-label={`React with ${emoji}`}
                onclick={(event) => void toggleReaction(emoji, event)}
              >
                <ReactionEmoji value={emoji} />
              </button>
            {/each}
          {/if}
          <button
            type="button"
            disabled={reactionBusy}
            title={$t('ui_add_reaction_d97239a6')}
            aria-label={$t('ui_add_reaction_d97239a6')}
            aria-haspopup="menu"
            aria-expanded={menuOpen && reactionPickerOpen}
            aria-controls={menuOpen ? `${domIdPrefix}-actions-${entityRef(message)}` : undefined}
            onclick={openInlineReactionPicker}
          >
            <svg viewBox="0 0 24 24" aria-hidden="true">
              <circle cx="12" cy="12" r="9" />
              <path d="M8 14s1.5 2 4 2 4-2 4-2M9 9h.01M15 9h.01" />
            </svg>
          </button>
        {/if}
        {#if hoverCanReact && hoverHasMessageActions}
          <span class="toolbar-divider" aria-hidden="true"></span>
        {/if}
        {#if onReply}
          <button
            type="button"
            title={$t('ui_reply_c253f451')}
            aria-label={$t('ui_reply_c253f451')}
            onclick={replyToMessage}
          >
            <svg viewBox="0 0 24 24" aria-hidden="true">
              <path d="m9 8-5 4 5 4v-3h4c3.5 0 5.8 1.4 7 4-.2-5.8-3.3-9-9-9H9Z" />
            </svg>
          </button>
        {/if}
        {#if quickActions && editAvailable && onEdit}
          <button
            type="button"
            title={$t('ui_edit_message_9757ccd5')}
            aria-label={$t('ui_edit_message_9757ccd5')}
            onclick={editMessage}
          >
            <svg viewBox="0 0 24 24" aria-hidden="true"
              ><path d="m4 16-.8 4.8L8 20l11-11-4-4L4 16Z M13.5 6.5l4 4" /></svg
            >
          </button>
        {/if}
        {#if onForward || forwardUnavailableReason}
          <button
            type="button"
            title={forwardUnavailableReason ?? $t('ui_forward_f1c65e14')}
            aria-label={forwardUnavailableReason ?? $t('ui_forward_message_c3922b22')}
            disabled={!onForward}
            onclick={onForward ? forwardMessage : undefined}
          >
            <svg viewBox="0 0 24 24" aria-hidden="true">
              <path d="m14 5 6 7-6 7v-4H8a5 5 0 0 0-4 2c.5-5.5 3.3-9 10-9V5Z" />
            </svg>
          </button>
        {/if}
        {#if quickActions && deleteAvailable}
          <button
            type="button"
            title={$t('chat_delete_immediately')}
            aria-label={$t('chat_delete_immediately')}
            class="quick-delete"
            disabled={deleting}
            onclick={(event) => event.shiftKey && deleteMessage(event)}
          >
            <svg viewBox="0 0 24 24" aria-hidden="true"
              ><path d="M4 7h16M9 7V4h6v3m3 0-1 14H7L6 7m4 4v6m4-6v6" /></svg
            >
          </button>
        {/if}
      </div>
    {/if}
    <button
      class="message-avatar"
      class:profile-trigger={Boolean(
        message.author?.profile_resolved !== false &&
        message.author &&
        !message.webhook &&
        onViewProfile
      )}
      type="button"
      disabled={message.author?.profile_resolved === false ||
        !message.author ||
        Boolean(message.webhook) ||
        !onViewProfile}
      aria-label={message.author
        ? `View ${authorName()}'s profile`
        : $t('ui_unknown_author_d5edd2d1')}
      onclick={viewProfile}
    >
      {#if !compact && !message.webhook && isSystemUser(message.author)}
        <img src={SYSTEM_AVATAR_URL} alt="" />
      {:else if !compact && (message.webhook?.avatar_hash || message.author?.avatar_hash)}
        <AnimatedAssetImage
          src={assetUrl(
            message.webhook?.avatar_hash ?? message.author?.avatar_hash ?? '',
            'thumbnail_128',
            message.author?.origin_domain ?? message.origin_domain
          )}
          kind="avatar"
          hovered={rowHovered}
        />
      {:else}
        {compact
          ? ''
          : message.author?.profile_resolved === false
            ? '•'
            : (message.author?.username.slice(0, 1).toUpperCase() ?? '•')}
      {/if}
      {#if !compact && message.author && !message.webhook}
        <i class={`presence-dot presence-${presence}`} aria-hidden="true"></i>
      {/if}
    </button>
    <div class="message-body">
      {#if hasMessageReference}
        <button
          class="message-reply-reference"
          type="button"
          aria-label={$t('ui_jump_to_replied_message_7c430f3e')}
          disabled={!onJumpToReference}
          onclick={jumpToReference}
        >
          {#if resolvedReference}
            {#if resolvedReference.author?.avatar_hash}
              <img
                src={assetUrl(
                  resolvedReference.author.avatar_hash,
                  'thumbnail_128',
                  resolvedReference.author.origin_domain
                )}
                alt=""
                width="16"
                height="16"
              />
            {/if}
            <strong class:tagged={replyAuthorMentioned}
              >{replyAuthorMentioned ? '@' : ''}{resolvedReference.author
                ? userDisplayName(resolvedReference.author)
                : $t('ui_unknown_author_d5edd2d1')}</strong
            >
            <span><PreviewMarkdown content={replyReferencePreview(resolvedReference)} /></span>
          {:else}
            <span>{$t('ui_referenced_message_fe2c9054')}</span>
          {/if}
        </button>
      {/if}
      {#if interactionAttribution}
        <div class="message-interaction-attribution" aria-label={interactionAttribution}>
          <span aria-hidden="true">↳</span>
          <span>{interactionAttribution}</span>
        </div>
      {/if}
      {#if !compact}
        <header>
          {#if message.author && message.author.profile_resolved !== false && !message.webhook && onViewProfile}
            <button
              class="message-author"
              style:color={authorColor}
              type="button"
              onclick={viewProfile}>{authorName()}</button
            >
          {:else}
            <strong style:color={authorColor}>{authorName()}</strong>
          {/if}
          {#if authorIconRole?.icon_hash}
            <img
              class="message-role-icon"
              src={assetUrl(
                authorIconRole.icon_hash,
                'thumbnail_128',
                authorIconRole.origin_domain
              )}
              alt={`${authorIconRole.name} role icon`}
              title={authorIconRole.name}
            />
          {/if}
          {#if message.webhook}<small class="webhook-badge">{$t('ui_webhook_47e276fc')}</small>{/if}
          {#if isSystemUser(message.author)}<small
              class="app-badge"
              title="Official notice from this instance">SYSTEM</small
            >{:else if isApplicationUser(message.author)}<small class="app-badge"
              >{$t('ui_app_b7179fe7')}</small
            >{/if}
          {#if !presentedMessage.content_unavailable}<time
              datetime={message.created_at}
              title={accessibleTime()}>{visibleTime()}</time
            >{/if}
        </header>
      {:else}
        <span class="visually-hidden">{authorName()}, {accessibleTime()}</span>
      {/if}
      {#if presentedMessage.content_unavailable}
        <p class="message-removed">{$t('ui_original_message_is_no_longer_available_eea619a3')}</p>
      {:else if joinNotice}
        <div class="group-system-message join-notice">
          <span aria-hidden="true" class="join-arrow">→</span>
          <span>
            <strong style:color={authorColor}>{authorName()}</strong>
            {$t('welcome_joined')}
            <time datetime={message.created_at} title={accessibleTime()}>{visibleTime()}</time>
          </span>
        </div>
        {#if canWave || waves}
          <div class="message-reactions join-wave">
            <button
              type="button"
              class:active={waved}
              aria-pressed={waved}
              disabled={!canWave || reactionBusy}
              onclick={(event) => void toggleReaction('👋', event)}
            >
              <svg
                width="20"
                height="20"
                viewBox="0 0 24 24"
                aria-hidden="true"
                fill="none"
                stroke="currentColor"
                stroke-width="1.6"
                stroke-linecap="round"
                stroke-linejoin="round"
              >
                <g transform="rotate(-22 12 12)">
                  <path
                    fill="#ffcd79"
                    stroke="#ac6335"
                    stroke-width="1.2"
                    d="M7 13V6a1.5 1.5 0 0 1 3 0v5-7a1.5 1.5 0 0 1 3 0v7-6a1.5 1.5 0 0 1 3 0v7-4a1.5 1.5 0 0 1 3 0v7a7 7 0 0 1-13 3l-3-6a1.6 1.6 0 0 1 2.7-1.6L7 13Z"
                  />
                  <path stroke="#ac6335" stroke-width="1.2" d="M7 13q3 0 3 3" />
                </g>
                <path d="M2 7q0-3 3-5m14 0q3 1 3 4" />
              </svg>
              {#if canWave}{waved ? $t('welcome_waved') : $t('welcome_wave')}{/if}
              {#if waves}<span>{waves}</span>{/if}
            </button>
          </div>
        {/if}
      {:else if stageSystemNotice}
        <div class="group-system-message stage-system-message">
          <span class="group-system-icon" aria-hidden="true">🎙️</span>
          <span>{stageSystemText}</span>
          <time datetime={message.created_at} title={accessibleTime()}>{visibleTime()}</time>
        </div>
      {:else if threadCreatedNotice}
        <div class="group-system-message thread-created-message">
          <span class="group-system-icon" aria-hidden="true">🧵</span>
          <span>
            <strong>{authorName()}</strong>
            {$t('ui_started_a_thread_423d0b20')}
            {#if message.thread && onOpenThread}
              <button type="button" onclick={openProjectedThread}
                >{message.thread.name ?? renderedContent ?? $t('ui_thread_5373c7f8')}</button
              >
            {:else}
              <strong>{message.thread?.name ?? renderedContent ?? $t('ui_thread_5373c7f8')}</strong>
            {/if}.
            {#if onOpenThreads}
              <button type="button" onclick={openThreadDirectory}
                >{$t('ui_see_all_threads_5c483895')}</button
              >
            {/if}
          </span>
          <time datetime={message.created_at} title={accessibleTime()}>{visibleTime()}</time>
        </div>
      {:else if pinSystemNotice}
        <div class="group-system-message pin-system-message">
          <span class="group-system-icon" aria-hidden="true">📌</span>
          <span
            ><strong>{authorName()}</strong>
            {$t('ui_pinned_a_message_to_this_channel_670c145e')}</span
          >
          <time datetime={message.created_at} title={accessibleTime()}>{visibleTime()}</time>
        </div>
      {:else if channelFollowSystemNotice}
        <div class="group-system-message channel-follow-system-message">
          <span class="group-system-icon" aria-hidden="true">📣</span>
          <span>{channelFollowSystemText}</span>
          <time datetime={message.created_at} title={accessibleTime()}>{visibleTime()}</time>
        </div>
      {:else if groupSystemNotice}
        <GroupMembershipNotice
          type={message.message_type}
          content={renderedContent}
          createdAt={message.created_at}
          time={visibleTime()}
          title={accessibleTime()}
        />
      {:else if safetyRestricted}
        <p class="message-removed" role="status">
          {presentedMessage.safety_unavailable
            ? 'This message is currently unavailable.'
            : presentedMessage.safety_hidden
              ? 'Message hidden after your child safety report.'
              : presentedMessage.safety_state === 'pending_review'
                ? 'Message unavailable while the child safety team reviews it.'
                : 'Message removed for child safety.'}
        </p>
      {:else if presentedMessage.deleted_at}
        <p class="message-removed">{$t('ui_message_removed_e82a13c0')}</p>
      {:else if presentedMessage.e2ee && presentedMessage.e2ee_verified !== true}
        <div class="encrypted-message-unavailable" role="status">
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <rect x="5" y="10" width="14" height="10" rx="2" />
            <path d="M8 10V7a4 4 0 0 1 8 0v3" />
          </svg>
          <span>
            <strong>{$t('ui_can_t_decrypt_this_message_on_this_device_77848735')}</strong>
            {$t('ui_verify_or_recover_this_device_s_encryption_ke_fcf8e11d')}
          </span>
        </div>
      {:else if gifUrl}
        <div class="klipy-gif">
          <div class="klipy-gif-wrap">
            <a class="klipy-gif-link" href={gifUrl} target="_blank" rel="noopener noreferrer">
              <img src={gifUrl} alt={$t('ui_gif_shared_from_klipy_b69af59d')} loading="lazy" />
            </a>
            <button
              class:active={gifFavorited}
              class="sent-gif-favorite"
              type="button"
              aria-label={gifFavorited
                ? $t('ui_remove_gif_from_favorites_5a9d9b81')
                : $t('ui_add_gif_to_favorites_11db6fd4')}
              aria-pressed={gifFavorited}
              onclick={favoriteGif}>★</button
            >
          </div>
          <a class="klipy-gif-attribution" href={gifUrl} target="_blank" rel="noopener noreferrer">
            <small>{$t('ui_powered_by_klipy_e4105eb0')}</small>
          </a>
        </div>
      {:else if renderedContent && !legacySticker}
        <Markdown content={renderedContent} {mentionUsers} {mentionRoles} />
        {#key inviteConsentScope}
          {#each inviteReferences as reference (reference)}
            <MessageInvite {reference} requireConsent={Boolean(presentedMessage.e2ee)} />
          {/each}
          {#each botInviteReferences as reference (`${reference.applicationRef}/${reference.templateSlug}`)}
            <MessageInvite {reference} requireConsent={Boolean(presentedMessage.e2ee)} />
          {/each}
        {/key}
        {#each directoryProductReferences as reference (reference.applicationRef)}
          <DirectoryApplicationEmbed {reference} />
        {/each}
        {#if linkPreviewUrl && (presentedMessage.flags & 4) === 0}
          <LinkPreview url={linkPreviewUrl} />
        {/if}
      {/if}
      {#if !presentedMessage.deleted_at && richPresentationVerified && (stickerItems.length || legacySticker)}
        <div class="message-stickers" aria-label={$t('ui_message_stickers_1daee018')}>
          {#each stickerItems as item (`${item.id}@${item.origin_domain}`)}
            <a
              class="message-sticker"
              href={stickerUrl(item.id, item.origin_domain)}
              aria-label={`Sticker: ${item.name}`}
            >
              <img src={stickerUrl(item.id, item.origin_domain)} alt={item.name} loading="lazy" />
            </a>
          {:else}
            {#if legacySticker}
              <a
                class="message-sticker"
                href={stickerUrl(legacySticker.id, legacySticker.domain)}
                aria-label={`Sticker: ${legacySticker.name}`}
              >
                <img
                  src={stickerUrl(legacySticker.id, legacySticker.domain)}
                  alt={legacySticker.name}
                  loading="lazy"
                />
              </a>
            {/if}
          {/each}
        </div>
      {/if}
      {#if !presentedMessage.deleted_at && richPresentationVerified && hasForwardedSnapshot}
        <ForwardedMessage
          message={presentedMessage}
          {mentionUsers}
          {mentionRoles}
          allowExternalMedia={!presentedMessage.e2ee}
          allowEncryptedManifests={Boolean(
            presentedMessage.e2ee && presentedMessage.e2ee_verified === true
          )}
        />
      {/if}
      {#if !presentedMessage.deleted_at && presentedMessage.message_type === 46}
        {#if pollResult}
          <MessagePollResult result={pollResult} />
        {:else}
          <div class="encrypted-message-unavailable" role="status">
            <span
              ><strong>{$t('ui_poll_results_are_unavailable_06974d65')}</strong>
              {$t('ui_the_result_could_not_be_verified_ea97f4c6')}</span
            >
          </div>
        {/if}
      {/if}
      {#if !presentedMessage.deleted_at && richPresentationVerified && presentedMessage.message_type !== 46 && presentedMessage.embeds?.length}
        <div class="message-embeds">
          {#each presentedMessage.embeds as embed, index (`${index}:${embed.title ?? ''}`)}
            <RichEmbed
              {embed}
              attachments={presentedMessage.attachments ?? []}
              {mentionUsers}
              {mentionRoles}
              allowExternalMedia={!presentedMessage.e2ee}
            />
          {/each}
        </div>
      {/if}
      {#if !presentedMessage.deleted_at && richPresentationVerified && presentedMessage.poll}
        <MessagePoll
          poll={presentedMessage.poll}
          channelRef={`${presentedMessage.channel_id}@${presentedMessage.channel_domain}`}
          messageRef={`${presentedMessage.id}@${presentedMessage.origin_domain}`}
          disabled={!actionsEnabled}
          canClose={canClosePoll}
          onUpdated={onMessageUpdate}
        />
      {/if}
      {#if !presentedMessage.deleted_at && richPresentationVerified && presentedMessage.components?.length}
        <MessageComponents
          message={presentedMessage}
          users={mentionUsers}
          roles={mentionRoles}
          channels={componentChannels}
          guildRef={componentGuildRef}
          disabled={!actionsEnabled}
          allowExternalMedia={!presentedMessage.e2ee}
          {resolveInteractionRequest}
        />
      {/if}
      {#if !presentedMessage.deleted_at && richPresentationVerified && presentedMessage.attachments?.length}
        <div class="message-attachments">
          {#each presentedMessage.attachments as attachment (`${attachment.id}@${attachment.origin_domain}`)}
            {#if attachment.encryption_mode !== 'e2ee'}
              <div
                class="attachment-reportable"
                class:media-reportable={attachment.content_type.startsWith('image/') ||
                  attachment.content_type.startsWith('video/')}
                role="group"
                aria-label={$t('ui_attachment_040d2b36')}
                oncontextmenu={(event) =>
                  openAttachmentContextMenu(attachment, attachment.filename, event)}
              >
                <AttachmentSpoiler
                  filename={attachment.filename}
                  identity={`${message.id}@${message.origin_domain}:${attachmentKey(attachment)}`}
                >
                  {#if attachment.scan_status === 'pending'}
                    <span class="attachment-file"
                      >{$t('ui_scanning_value0_e879a8a2', {
                        value0: String(attachment.filename)
                      })}</span
                    >
                  {:else if attachment.scan_status === 'rejected' || attachment.scan_status === 'infected'}
                    <span
                      class="attachment-file"
                      {@attach () =>
                        desktopDiagnostics.recordAttachmentIssue(
                          presentedMessage,
                          'rejected',
                          attachment
                        )}>{$t('ui_attachment_rejected_during_server_processing_8353b663')}</span
                    >
                  {:else if attachment.scan_status === 'failed'}
                    <span
                      class="attachment-file"
                      {@attach () =>
                        desktopDiagnostics.recordAttachmentIssue(
                          presentedMessage,
                          'processing_failed',
                          attachment
                        )}>{$t('ui_attachment_processing_unavailable_675a0424')}</span
                    >
                  {:else if attachment.content_type.startsWith('image/')}
                    {#if mediaFailures[failureKey(attachment)]}
                      <div class="attachment-load-error" role="alert">
                        <span>{mediaFailures[failureKey(attachment)]}</span>
                        <button type="button" onclick={() => retryMedia(attachment)}
                          >{$t('ui_try_again_d8b8392e')}</button
                        >
                      </div>
                    {:else}
                      {#key `${attachmentKey(attachment)}:${mediaAttempts[attachmentKey(attachment)] ?? 0}`}
                        {@const favoriteAllowed = canFavoriteUpload(attachment)}
                        <div class:klipy-gif-wrap={favoriteAllowed}>
                          <!-- eslint-disable-next-line svelte/no-navigation-without-resolve -- authenticated media is served by the API, not a Svelte route -->
                          <button
                            class="attachment-preview-button"
                            type="button"
                            aria-label={`Open ${attachment.filename}`}
                            onclick={() => (mediaViewer = attachment)}
                          >
                            <img
                              use:authenticatedMedia={{
                                path: attachmentMediaPath(
                                  attachment.origin_domain,
                                  attachment.id,
                                  'thumbnail_512',
                                  attachment.history_media_url
                                ),
                                contentType: attachment.content_type
                              }}
                              onerror={(event) => markMediaFailed(attachment, event)}
                              alt={attachment.filename}
                              width={attachment.width && attachment.height
                                ? attachment.width
                                : undefined}
                              height={attachment.width && attachment.height
                                ? attachment.height
                                : undefined}
                            />
                          </button>
                          {#if favoriteAllowed}
                            {@const saved = uploadedGifs.has(attachment)}
                            <button
                              type="button"
                              class="sent-gif-favorite"
                              class:active={saved}
                              aria-pressed={saved}
                              aria-label={saved
                                ? $t('ui_remove_gif_from_favorites_5a9d9b81')
                                : $t('ui_add_gif_to_favorites_11db6fd4')}
                              onclick={(event) => favoriteUpload(event, attachment)}>★</button
                            >
                          {/if}
                        </div>
                      {/key}
                    {/if}
                  {:else if attachment.content_type.startsWith('video/')}
                    {#if mediaFailures[failureKey(attachment)]}
                      <div class="attachment-load-error" role="alert">
                        <span>{mediaFailures[failureKey(attachment)]}</span>
                        <button type="button" onclick={() => retryMedia(attachment)}
                          >{$t('ui_try_again_d8b8392e')}</button
                        >
                      </div>
                    {:else}
                      {#key `${attachmentKey(attachment)}:${mediaAttempts[attachmentKey(attachment)] ?? 0}`}
                        <div class="attachment-video">
                          <VideoPlayer
                            optimized={videoCopy(attachment)}
                            authenticated={{
                              path: attachmentMediaPath(
                                attachment.origin_domain,
                                attachment.id,
                                'original',
                                attachment.history_media_url
                              ),
                              size: attachment.size,
                              contentType: attachment.content_type
                            }}
                            width={attachment.width ?? attachment.variants?.poster?.width ?? null}
                            height={attachment.height ??
                              attachment.variants?.poster?.height ??
                              null}
                            label={attachment.filename}
                            onerror={(event) => markMediaFailed(attachment, event)}
                          />
                          <button type="button" onclick={() => (mediaViewer = attachment)}
                            >{$t('ui_open_viewer_59afcc39')}</button
                          >
                        </div>
                      {/key}
                    {/if}
                  {:else if attachment.content_type.startsWith('audio/')}
                    {#if mediaFailures[failureKey(attachment)]}
                      <div class="attachment-load-error" role="alert">
                        <span>{mediaFailures[failureKey(attachment)]}</span>
                        <button type="button" onclick={() => retryMedia(attachment)}
                          >{$t('ui_try_again_d8b8392e')}</button
                        >
                      </div>
                    {:else}
                      {#key `${attachmentKey(attachment)}:${mediaAttempts[attachmentKey(attachment)] ?? 0}`}
                        <VoiceMessagePlayer
                          {attachment}
                          onError={(event) => markMediaFailed(attachment, event)}
                        />
                      {/key}
                    {/if}
                  {:else}
                    <button
                      type="button"
                      class="attachment-file"
                      onclick={() => void downloadAttachment(attachment)}
                    >
                      📎 {attachment.filename}
                    </button>
                  {/if}
                </AttachmentSpoiler>
              </div>
            {/if}
          {/each}
        </div>
        {#if attachmentActionError}
          <p class="form-error" role="alert">{attachmentActionError}</p>
        {/if}
      {/if}
      {#if !presentedMessage.deleted_at && presentedMessage.e2ee && presentedMessage.e2ee_verified === true && presentedMessage.decrypted_attachments?.length}
        <div class="message-attachments encrypted-attachments">
          {#each presentedMessage.decrypted_attachments as manifest (manifest.file_id)}
            {@const encryptedAttachment = attachmentForManifest(manifest)}
            <div
              class="attachment-reportable"
              role="group"
              aria-label={$t('ui_encrypted_attachment_2e68f4d8')}
              oncontextmenu={(event) =>
                encryptedAttachment &&
                openAttachmentContextMenu(encryptedAttachment, manifest.filename, event, manifest)}
            >
              <AttachmentSpoiler
                filename={manifest.filename}
                identity={`${message.id}@${message.origin_domain}:${manifest.file_id}`}
              >
                {#if manifest.duration_millis !== undefined && manifest.waveform !== undefined}
                  <EncryptedVoiceMessagePlayer
                    {manifest}
                    attachment={encryptedAttachment}
                    onError={(caught) =>
                      (attachmentActionError = userErrorMessage(
                        caught,
                        'Could not decrypt this voice message on this device.'
                      ))}
                  />
                {:else}
                  <button
                    type="button"
                    class="attachment-file"
                    onclick={() => void downloadDecryptedAttachment(manifest)}
                  >
                    {$t('ui_value0_value1_kb_9babfc33', {
                      value0: String(manifest.filename),
                      value1: String(Math.max(1, Math.ceil(manifest.plaintext_size / 1024)))
                    })}
                  </button>
                  {#if encryptedAttachment && /^(image|video)\//.test(manifest.content_type)}
                    {#key manifest.ciphertext_sha256}
                      <EncryptedMediaPreview
                        {manifest}
                        attachment={encryptedAttachment}
                        onError={(caught) =>
                          (attachmentActionError = userErrorMessage(
                            caught,
                            $t('ui_could_not_decrypt_this_file_on_this_device_386516e4')
                          ))}
                      />
                    {/key}
                  {/if}
                {/if}
              </AttachmentSpoiler>
            </div>
          {/each}
        </div>
        {#if attachmentActionError}
          <p class="form-error" role="alert">{attachmentActionError}</p>
        {/if}
      {/if}
      {#if !presentedMessage.content_unavailable && !groupSystemNotice && !safetyRestricted && !presentedMessage.deleted_at && !(presentedMessage.e2ee && presentedMessage.e2ee_verified !== true) && !gifUrl && !(renderedContent && !legacySticker) && !(richPresentationVerified && (stickerItems.length || legacySticker)) && !(richPresentationVerified && hasForwardedSnapshot) && presentedMessage.message_type !== 46 && !(richPresentationVerified && presentedMessage.embeds?.length) && !(richPresentationVerified && presentedMessage.poll) && !(richPresentationVerified && presentedMessage.components?.length) && !(message.thread && !threadCreatedNotice) && !(richPresentationVerified && presentedMessage.attachments?.length) && !(presentedMessage.e2ee && presentedMessage.e2ee_verified === true && presentedMessage.decrypted_attachments?.length) && !message.pending && !message.queued && !message.failed && message.delivery_status !== 'failed' && message.delivery_status !== 'retrying'}
        <p
          class="message-removed"
          role="status"
          {@attach () =>
            desktopDiagnostics.recordAttachmentIssue(presentedMessage, 'empty_message')}
        >
          {$t('ui_attachment_rejected_during_server_processing_8353b663')}
        </p>
      {/if}
      {#if isPublishedAnnouncement(message) || message.edited_at || message.failed || message.delivery_status === 'failed' || message.delivery_status === 'retrying' || message.queued}
        <div class="message-meta-actions">
          {#if isPublishedAnnouncement(message)}<small>{$t('ui_published_9729bcba')}</small>{/if}
          {#if message.edited_at}<small>{$t('ui_edited_de44febe')}</small>{/if}
          {#if message.failed || message.delivery_status === 'failed'}
            <small class="delivery-failed" role="status">
              {message.failure_reason ?? $t('ui_message_not_delivered_fcbc0d08')}
            </small>
          {/if}
          {#if message.delivery_status === 'retrying'}
            <small role="status">
              {message.failure_reason ??
                $t('ui_the_receiving_instance_is_temporarily_at_capa_ba03d730')}
            </small>
          {/if}
          {#if (message.failed || message.delivery_status === 'failed') && onRetry && message.retryable !== false}
            <button type="button" onclick={() => onRetry?.(message)}
              >{$t('ui_retry_942087cc')}</button
            >
          {:else if message.queued}
            <small>{$t('ui_queued_for_the_guild_home_aada1e2c')}</small>
          {/if}
        </div>
      {/if}
    </div>
    {#if !safetyRestricted && !message.deleted_at && (reactionEntries.length || showPostFooter)}
      <div class:post-footer={showPostFooter} class="message-footer-actions">
        <div class="message-reactions" aria-label={$t('ui_message_reactions_db75b1a3')}>
          {#each reactionEntries as [emoji, count] (emoji)}
            <button
              class:active={messageHasOwnReaction(message, emoji)}
              type="button"
              disabled={!onToggleReaction ||
                reactionBusy ||
                (!canReact && !canReactToExisting && !messageHasOwnReaction(message, emoji))}
              aria-label={`${messageHasOwnReaction(message, emoji) ? $t('ui_remove_c3812fc4') : $t('ui_add_9fd728c6')} ${emoji} reaction, ${count}`}
              onclick={(event) => void toggleReaction(emoji, event)}
            >
              <ReactionEmoji value={emoji} /><span>{count}</span>
            </button>
          {/each}
          {#if showPostFooter && canReact && onToggleReaction}
            <button
              class:labeled={!reactionEntries.length}
              class="add-reaction"
              type="button"
              disabled={reactionBusy}
              aria-label={reactionEntries.length
                ? $t('ui_add_reaction_d97239a6')
                : $t('ui_react_to_post_5f4e5260')}
              title={reactionEntries.length
                ? $t('ui_add_reaction_d97239a6')
                : $t('ui_react_to_post_5f4e5260')}
              aria-haspopup="menu"
              aria-expanded={menuOpen && reactionPickerOpen}
              aria-controls={menuOpen ? `${domIdPrefix}-actions-${entityRef(message)}` : undefined}
              onclick={openInlineReactionPicker}
            >
              <svg viewBox="0 0 24 24" aria-hidden="true">
                <circle cx="12" cy="12" r="9" />
                <path d="M8 14s1.5 2 4 2 4-2 4-2M9 9h.01M15 9h.01" />
              </svg>
              {#if !reactionEntries.length}<span>{$t('ui_react_to_post_5f4e5260')}</span>{/if}
            </button>
          {/if}
        </div>
        {#if showPostFooter}
          <div class="post-footer-controls">
            {#if onPostFollow}
              <button
                class="post-follow-action"
                type="button"
                disabled={postFollowDisabled}
                aria-pressed={postFollowing}
                onclick={() => void onPostFollow?.(!postFollowing)}
              >
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9M10 21h4" />
                </svg>
                <span>{postFollowing ? $t('ui_following_344b4271') : $t('ui_follow_641d1ef6')}</span
                >
              </button>
            {/if}
            <button
              class="post-link-action"
              type="button"
              aria-label={$t('ui_copy_post_link_5e22f684')}
              title={$t('ui_copy_post_link_5e22f684')}
              onclick={(event) => void copy(postLink(), event)}
            >
              <svg viewBox="0 0 24 24" aria-hidden="true">
                <path d="M10 13a5 5 0 0 0 7.5.5l2-2a5 5 0 0 0-7-7l-1.2 1.2" />
                <path d="M14 11a5 5 0 0 0-7.5-.5l-2 2a5 5 0 0 0 7 7l1.2-1.2" />
              </svg>
            </button>
          </div>
        {/if}
      </div>
    {/if}
    {#if message.thread && !groupSystemNotice}
      {#if !compact}
        <span class="thread-preview-spine" aria-hidden="true"></span>
      {/if}
      <button
        class="thread-preview-card"
        type="button"
        disabled={!onOpenThread}
        onclick={openProjectedThread}
      >
        <span class="thread-preview-header">
          <strong>{message.thread.name ?? $t('ui_thread_5373c7f8')}</strong>
          <b>
            {message.thread.message_count ?? 0}
            {(message.thread.message_count ?? 0) === 1
              ? $t('ui_message_2f77668a')
              : $t('ui_messages_04d7b483')}
            <span class="thread-preview-chevron" aria-hidden="true">›</span>
          </b>
        </span>
        <span class="thread-preview-latest">
          {#if message.thread.last_message}
            {@const last = message.thread.last_message}
            {@const lastAuthor = last.author}
            {#if lastAuthor?.avatar_hash}
              <img
                class="thread-preview-avatar"
                src={assetUrl(lastAuthor.avatar_hash, 'thumbnail_128', lastAuthor.origin_domain)}
                alt=""
                width="16"
                height="16"
              />
            {:else if lastAuthor}
              <span class="thread-preview-avatar thread-preview-avatar-fallback" aria-hidden="true"
                >{userDisplayName(lastAuthor).slice(0, 1).toUpperCase()}</span
              >
            {/if}
            {#if lastAuthor}
              <strong class="thread-preview-author">{userDisplayName(lastAuthor)}</strong>
            {/if}
            <span class="thread-preview-snippet">
              <PreviewMarkdown content={threadLastMessagePreview(last)} />
            </span>
            {#if last.created_at && Number.isFinite(Date.parse(last.created_at))}
              <time
                class="thread-preview-time"
                datetime={last.created_at}
                title={new Date(last.created_at).toLocaleString()}
                >{formatThreadRelativeTime(last.created_at)}</time
              >
            {/if}
          {:else}
            <span class="thread-preview-snippet thread-preview-empty"
              >{$t('ui_open_thread_a901aa25')}</span
            >
          {/if}
        </span>
      </button>
    {/if}
    {#if menuOpen}
      <div
        use:portal
        bind:this={menuElement}
        id={`${domIdPrefix}-actions-${entityRef(message)}`}
        class="message-context-menu"
        role="menu"
        tabindex="-1"
        aria-label={contextAttachment
          ? `Attachment actions for ${contextAttachment.label}`
          : $t('ui_message_actions_f532ee1f')}
        onkeydown={menuKeydown}
      >
        {#if reactionPickerOpen}
          <ReactionPicker
            {customEmojis}
            onSelect={(value) => void toggleReaction(value)}
            onClose={() => {
              if (reactionPickerOnly) closeMenu(true);
              else reactionPickerOpen = false;
            }}
          />
        {:else}
          {#if !groupSystemNotice}
            {#if canReact && onToggleReaction && !message.deleted_at}
              <div class="quick-reactions" aria-label={$t('ui_recent_reactions_2c92d9b5')}>
                {#each recentReactionValues as emoji (emoji)}
                  <button
                    class:active={messageHasOwnReaction(message, emoji)}
                    type="button"
                    role="menuitem"
                    tabindex="-1"
                    title={`React with ${emoji}`}
                    onclick={(event) => void toggleReaction(emoji, event)}
                    ><ReactionEmoji value={emoji} /></button
                  >
                {/each}
              </div>
              <button type="button" role="menuitem" tabindex="-1" onclick={openReactionPicker}>
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <circle cx="12" cy="12" r="9" />
                  <path d="M8 14s1.5 2 4 2 4-2 4-2M9 9h.01M15 9h.01" />
                </svg>
                <span>{$t('ui_add_reaction_d97239a6')}</span>
              </button>
            {/if}
            {#if Object.keys(message.reaction_counts ?? {}).length > 0}
              <button type="button" role="menuitem" tabindex="-1" onclick={openReactionViewer}>
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <circle cx="9" cy="9" r="3" />
                  <circle cx="17" cy="10" r="2.5" />
                  <path d="M3.5 19c.6-3.2 2.4-5 5.5-5s4.9 1.8 5.5 5M14 15c2.9-.7 5.1.6 6 3" />
                </svg>
                <span>{$t('ui_view_reactions_28a6c34e')}</span>
              </button>
            {/if}
            {#if onMessageAuthor && message.author && !message.deleted_at}
              <button type="button" role="menuitem" tabindex="-1" onclick={messageAuthor}>
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <path d="M20 15a4 4 0 0 1-4 4H8l-4 2V7a4 4 0 0 1 4-4h8a4 4 0 0 1 4 4v8Z" />
                </svg>
                <span
                  >{$t('ui_message_value0_ddd26fd6', {
                    value0: String(userDisplayName(message.author))
                  })}</span
                >
              </button>
            {/if}
            {#if onMarkRead && !message.deleted_at}
              <button
                type="button"
                role="menuitem"
                tabindex="-1"
                disabled={markingRead}
                onclick={() => {
                  closeMenu();
                  void onMarkRead?.();
                }}
              >
                <span>{$t('chat_mark_read')}</span>
              </button>
            {/if}
            {#if onMarkUnread && !message.deleted_at}
              <button
                type="button"
                role="menuitem"
                tabindex="-1"
                disabled={markingRead}
                onclick={() => {
                  closeMenu();
                  onMarkUnread?.(message);
                }}
              >
                <span>{$t('chat_mark_unread')}</span>
              </button>
            {/if}
            {#if onReply && !message.deleted_at}
              <button type="button" role="menuitem" tabindex="-1" onclick={replyToMessage}>
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <path d="m9 8-5 4 5 4v-3h4c3.5 0 5.8 1.4 7 4-.2-5.8-3.3-9-9-9H9Z" />
                </svg>
                <span>{$t('ui_reply_c253f451')}</span>
              </button>
            {/if}
            {#if (onForward || forwardUnavailableReason) && !contextAttachment && !message.deleted_at}
              <button
                type="button"
                role="menuitem"
                tabindex="-1"
                title={forwardUnavailableReason ?? $t('ui_forward_f1c65e14')}
                disabled={!onForward}
                onclick={onForward ? forwardMessage : undefined}
              >
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <path d="m14 5 6 7-6 7v-4H8a5 5 0 0 0-4 2c.5-5.5 3.3-9 10-9V5Z" />
                </svg>
                <span>{$t('ui_forward_f1c65e14')}</span>
              </button>
            {/if}
            {#if publishAvailable && !contextAttachment}
              <button
                type="button"
                role="menuitem"
                tabindex="-1"
                disabled={publishing}
                onclick={publishMessage}
              >
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <path d="M4 13V9l12-5v14L4 13Z" />
                  <path d="M8 14v5h4v-3M19 8c1.3 1 1.3 7 0 8" />
                </svg>
                <span
                  >{publishing
                    ? $t('ui_publishing_582e0f1a')
                    : $t('ui_publish_message_891eaa99')}</span
                >
              </button>
            {/if}
            {#if !contextAttachment && onApplicationCommand && !message.deleted_at}
              <AppContextCommandMenu
                id={`${domIdPrefix}-apps-${entityRef(message)}`}
                entries={appContextCommands}
                accountRef={contextCommandAccountRef}
                onSelect={runApplicationCommand}
                menuItem
              />
            {/if}
            {#if onCreateThread && !message.deleted_at}
              <button type="button" role="menuitem" tabindex="-1" onclick={createThread}>
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <path d="M7 3v12a4 4 0 0 0 4 4h8M3 7h8M15 15l4 4-4 4" />
                </svg>
                <span>{$t('ui_create_thread_4ce9bbfd')}</span>
              </button>
            {/if}
            {#if !message.deleted_at && !contextAttachment}
              <button
                type="button"
                role="menuitem"
                tabindex="-1"
                disabled={bookmarkBusy || !!bookmarkError}
                onclick={() => void toggleBookmark()}
              >
                <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 3h12v18l-6-4-6 4V3Z" /></svg
                >
                <span>{bookmarkLabel}</span>
              </button>
              {#if bookmarkError}<p role="alert" class="bookmark-error">{bookmarkError}</p>{/if}
            {/if}
            {#if onTogglePin && pinnableMessage && !message.deleted_at}
              <button
                type="button"
                role="menuitem"
                tabindex="-1"
                disabled={pinBusy}
                onclick={togglePin}
              >
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <path d="m9 3 6 6-2 2 4 4-2 2-4-4-2 2-6-6 6-6Z" />
                  <path d="m9 15-5 5" />
                </svg>
                <span
                  >{pinned ? $t('ui_unpin_message_be8d20ff') : $t('ui_pin_message_b936d778')}</span
                >
              </button>
            {/if}
            {#if menuUpload || (!contextAttachment && gifUrl)}
              {@const saved = menuUpload ? uploadedGifs.has(menuUpload) : gifFavorited}
              <button
                type="button"
                role="menuitem"
                tabindex="-1"
                onclick={(event) =>
                  menuUpload ? favoriteUpload(event, menuUpload) : favoriteGif(event)}
              >
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <path
                    d="m12 3 2.8 5.7 6.2.9-4.5 4.4 1.1 6.2-5.6-3-5.6 3 1.1-6.2L3 9.6l6.2-.9L12 3Z"
                  />
                </svg>
                <span
                  >{saved
                    ? $t('ui_remove_from_gif_favorites_8c58e715')
                    : $t('ui_add_to_gif_favorites_302aa406')}</span
                >
              </button>
            {/if}
            {#if message.author && message.author.profile_resolved !== false && !message.webhook && onViewProfile}
              <button type="button" role="menuitem" tabindex="-1" onclick={viewProfile}>
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <circle cx="12" cy="8" r="4" />
                  <path d="M4 21a8 8 0 0 1 16 0" />
                </svg>
                <span>{$t('ui_view_profile_d4788f25')}</span>
              </button>
              <button
                type="button"
                role="menuitem"
                tabindex="-1"
                onclick={(event) => {
                  const handle = message.author ? userPublicHandle(message.author) : null;
                  if (handle) void copy(`@${handle}`, event);
                }}
              >
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <path d="M16 8a4 4 0 1 1-4-4c4 0 7 3 7 7v1a3 3 0 0 1-6 0V8" />
                  <path d="M19 19a9 9 0 1 1 2-4" />
                </svg>
                <span>{$t('ui_copy_username_7ba3cdab')}</span>
              </button>
              {#if developerMode.enabled}
                <button
                  type="button"
                  role="menuitem"
                  tabindex="-1"
                  onclick={(event) => copy(`${message.author_id}@${message.author_domain}`, event)}
                >
                  <svg viewBox="0 0 24 24" aria-hidden="true">
                    <path d="M9 3 7 21m10-18-2 18M3 9h18M2 15h18" />
                  </svg>
                  <span>{$t('profile_copy_user_id')}</span>
                </button>
              {/if}
            {/if}
            {#if message.author && moderationActions.length && onModerate}
              {#each moderationActions as action, index (action.id)}
                <button
                  class:menu-separator={index === 0}
                  class:danger-item={action.id === 'kick' || action.id === 'ban'}
                  type="button"
                  role="menuitem"
                  tabindex="-1"
                  onclick={(event) => moderateAuthor(action.id, event)}
                >
                  <svg viewBox="0 0 24 24" aria-hidden="true">
                    {#if action.id === 'timeout'}
                      <circle cx="12" cy="12" r="9" />
                      <path d="M12 7v5l3 2" />
                    {:else}
                      <path d="M12 3 4 6v5c0 5 3.4 8.2 8 10 4.6-1.8 8-5 8-10V6l-8-3Z" />
                    {/if}
                  </svg>
                  <span>{action.label} {userDisplayName(message.author)}</span>
                </button>
              {/each}
            {/if}
            {#if !message.deleted_at && (renderedContent || presentedMessage.attachments?.length || (presentedMessage.e2ee && presentedMessage.e2ee_verified === true && presentedMessage.decrypted_attachments?.length))}
              <button type="button" role="menuitem" tabindex="-1" onclick={reportMessageFromMenu}>
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <path d="M5 21V4m0 1h11l-2 4 2 4H5" />
                </svg>
                <span>{$t('ui_report_message_0a1e3c52')}</span>
              </button>
            {/if}
            {#if contextAttachment?.attachment.content_type.startsWith('image/')}
              <button
                type="button"
                role="menuitem"
                tabindex="-1"
                onclick={(event) => copyImage(contextAttachment!.attachment, event)}
              >
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <rect x="3" y="4" width="18" height="16" rx="2" />
                  <circle cx="9" cy="10" r="2" />
                  <path d="m5 18 4-4 3 3 2-2 5 3" />
                </svg>
                <span>{$t('ui_copy_image_3cb27ae0')}</span>
              </button>
            {/if}
            {#if editAvailable}
              <button
                class:menu-separator={Boolean(onMessageAuthor && message.author)}
                type="button"
                role="menuitem"
                tabindex="-1"
                onclick={editMessage}
              >
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <path d="m4 16-.8 4.8L8 20l11-11-4-4L4 16Z" />
                  <path d="m13.5 6.5 4 4" />
                </svg>
                <span>{$t('ui_edit_message_9757ccd5')}</span>
                <kbd>↑</kbd>
              </button>
            {/if}
          {/if}
          {#if deleteAvailable}
            {#if confirmingDelete}
              <div
                class="message-delete-confirmation"
                role="group"
                aria-label={$t('ui_confirm_deletion_fa57243d')}
              >
                <p>{$t('ui_delete_this_message_8f6e2cda')}</p>
                <div>
                  <button type="button" role="menuitem" tabindex="-1" onclick={cancelDelete}>
                    {$t('ui_cancel_19766ed6')}
                  </button>
                  <button
                    bind:this={deleteConfirmationButton}
                    class="danger-item"
                    type="button"
                    role="menuitem"
                    tabindex="-1"
                    onclick={deleteMessage}
                  >
                    {$t('ui_delete_e2d0a549')}
                  </button>
                </div>
              </div>
            {:else}
              <button
                class="danger-item"
                type="button"
                role="menuitem"
                tabindex="-1"
                disabled={deleting}
                onclick={requestDelete}
              >
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <path d="M4 7h16M9 7V4h6v3m3 0-1 14H7L6 7m4 4v6m4-6v6" />
                </svg>
                <span>{$t('ui_delete_message_87e7176a')}</span>
              </button>
            {/if}
          {/if}
          {#if !groupSystemNotice && renderedContent && !message.deleted_at}
            <button
              class:menu-separator={editAvailable || Boolean(onMessageAuthor)}
              type="button"
              role="menuitem"
              tabindex="-1"
              onclick={(event) => copy(renderedContent ?? '', event)}
            >
              <svg viewBox="0 0 24 24" aria-hidden="true">
                <path d="M8 8h11v12H8z" />
                <path d="M16 8V4H4v12h4" />
              </svg>
              <span>{$t('ui_copy_text_b0ac9cea')}</span>
            </button>
          {/if}
          <button
            type="button"
            role="menuitem"
            tabindex="-1"
            onclick={(event) => copy(messageLink(), event)}
          >
            <svg viewBox="0 0 24 24" aria-hidden="true">
              <path d="M10 13a5 5 0 0 0 7.5.5l2-2a5 5 0 0 0-7-7l-1.2 1.2" />
              <path d="M14 11a5 5 0 0 0-7.5-.5l-2 2a5 5 0 0 0 7 7l1.2-1.2" />
            </svg>
            <span>{$t('ui_copy_message_link_abf4d193')}</span>
          </button>
          {#if developerMode.enabled}
            <button
              type="button"
              role="menuitem"
              tabindex="-1"
              onclick={(event) => copy(entityRef(message), event)}
            >
              <svg viewBox="0 0 24 24" aria-hidden="true">
                <path d="M9 3 7 21m10-18-2 18M3 9h18M2 15h18" />
              </svg>
              <span>{$t('ui_copy_message_id_39aa2abb')}</span>
            </button>
          {/if}
        {/if}
      </div>
    {/if}
  </article>
{/if}
{#if reactionViewerOpen}
  <ReactionViewer
    {message}
    initialEmoji={reactionViewerInitialEmoji}
    canManage={canManageReactions}
    {onClearReactions}
    onClose={closeReactionViewer}
  />
{/if}
{#if reportDialogOpen}
  <ReportMessageDialog
    {message}
    onClose={() => (reportDialogOpen = false)}
    onSubmitted={reportSubmitted}
  />
{/if}
{#if attachmentReport}
  <ReportMessageDialog
    message={attachmentReport.message}
    attachment={attachmentReport.attachment}
    attachmentLabel={attachmentReport.label}
    attachmentManifest={attachmentReport.manifest}
    onClose={() => (attachmentReport = null)}
    onSubmitted={reportSubmitted}
  />
{/if}
{#if reportNotice}
  <div use:portal>
    <Toast message={reportNotice} onDismiss={() => (reportNotice = '')} />
  </div>
{/if}

{#if mediaViewer}
  <MediaViewer
    attachment={presentedMessage.attachments?.find(
      (row) => attachmentKey(row) === attachmentKey(mediaViewer!)
    ) ?? mediaViewer}
    onClose={() => (mediaViewer = null)}
    onReport={() => {
      const attachment = mediaViewer;
      if (!attachment) return;
      mediaViewer = null;
      openAttachmentReport(attachment, attachment.filename);
    }}
  />
{/if}
