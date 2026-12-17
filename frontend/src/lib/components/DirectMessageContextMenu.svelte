<script lang="ts">
  import { userErrorMessage } from '$lib/api/client';
  import { dmTitle, isGroupDm } from '$lib/chat/direct-messages';
  import {
    isRelationshipMutating,
    changeRelationship
  } from '$lib/chat/relationship-actions.svelte';
  import type { GuildModerationAction } from '$lib/chat/moderation';
  import { entityRef, sameEntity } from '$lib/chat/refs';
  import type { Channel, Relationship, UserSummary } from '$lib/chat/types';
  import {
    isApplicationUser,
    isSystemUser,
    userDisplayName,
    userPublicHandle
  } from '$lib/chat/users';
  import { directMessagePath } from '$lib/navigation/routes';
  import { chatEntities } from '$lib/stores/entities.svelte';
  import { t } from '$lib/ui/locale';
  import ContextMenu, { type ContextMenuItem } from './ContextMenu.svelte';

  let {
    channel,
    member,
    onMessage,
    moderationActions = [],
    onModerate,
    x,
    y,
    currentUser = null,
    relationships = chatEntities.relationships.values,
    isActiveConversation = false,
    isUnread = false,
    markingRead = false,
    onClose,
    onOpenConversation,
    onViewProfile,
    onMarkRead,
    onMarkUnread,
    onLeaveGroup,
    groupBusy = false,
    onRelationshipsChanged,
    onNotice,
    onError
  }: {
    channel?: Channel;
    member?: UserSummary;
    onMessage?: (user: UserSummary) => void;
    moderationActions?: GuildModerationAction[];
    onModerate?: (user: UserSummary, action: GuildModerationAction['id']) => void;
    x: number;
    y: number;
    currentUser?: UserSummary | null;
    relationships?: Relationship[];
    isActiveConversation?: boolean;
    isUnread?: boolean;
    markingRead?: boolean;
    onClose: (restoreFocus?: boolean) => void;
    onOpenConversation?: (channel: Channel) => void;
    onViewProfile: (user: UserSummary, position: { x: number; y: number }) => void;
    onLeaveGroup?: (channel: Channel) => Promise<void>;
    groupBusy?: boolean;
    onMarkUnread?: (channel: Channel) => void | Promise<void>;
    onMarkRead?: (channel: Channel) => void | Promise<void>;
    onRelationshipsChanged?: (relationships: Relationship[]) => void;
    onNotice?: (message: string) => void;
    onError?: (message: string) => void;
  } = $props();

  const recipient = $derived(
    member ?? (channel && !isGroupDm(channel) ? channel.recipients?.[0] : null)
  );
  const publicHandle = $derived(recipient ? userPublicHandle(recipient) : null);
  const isSelf = $derived(Boolean(recipient && currentUser && sameEntity(currentUser, recipient)));
  const supportsRelationships = $derived(Boolean(recipient && !isSelf && !isSystemUser(recipient)));
  const relationship = $derived(
    recipient ? relationships.find((item) => sameEntity(item.user, recipient)) : undefined
  );
  const relationshipType = $derived(relationship?.type ?? 'none');
  const relationshipBusy = $derived(isRelationshipMutating(recipient));

  async function copyToClipboard(text: string, successMessage: string) {
    try {
      if (!navigator.clipboard?.writeText) {
        throw new Error('Clipboard unavailable');
      }
      await navigator.clipboard.writeText(text);
      onNotice?.(successMessage);
    } catch {
      onError?.($t('dm_clipboard_denied'));
    }
  }

  async function handleFriendChange(target: UserSummary, action: 'add' | 'accept' | 'remove') {
    try {
      const updated = await changeRelationship(target, action);
      if (!updated) return;
      onRelationshipsChanged?.(updated);
      onNotice?.(
        action === 'add'
          ? $t('ui_friend_request_sent_e05e1bac')
          : action === 'accept'
            ? $t('friend_request_accepted')
            : $t('dm_friend_removed')
      );
    } catch (caught) {
      onError?.(
        userErrorMessage(caught, $t('ui_could_not_update_this_relationship_try_again_6b69ab67'))
      );
    }
  }

  async function handleToggleBlock(target: UserSummary, blocked: boolean) {
    try {
      const updated = await changeRelationship(target, blocked ? 'block' : 'unblock');
      if (!updated) return;
      onRelationshipsChanged?.(updated);
      onNotice?.(blocked ? $t('dm_user_blocked') : $t('dm_user_unblocked'));
    } catch (caught) {
      onError?.(userErrorMessage(caught, $t('profile_block_failed')));
    }
  }

  const items = $derived.by((): ContextMenuItem[] => {
    const entries: ContextMenuItem[] = [];
    const targetChannel = channel;
    const targetRecipient = recipient;
    const menuX = x;
    const menuY = y;

    if (targetRecipient) {
      entries.push({
        id: 'view-profile',
        label: $t('ui_view_profile_d4788f25'),
        icon: 'user',
        onSelect: () => {
          onViewProfile(targetRecipient, { x: menuX, y: menuY });
        }
      });
    }

    if (
      member &&
      supportsRelationships &&
      publicHandle &&
      relationshipType !== 'blocked' &&
      onMessage
    ) {
      const message = onMessage;
      const user = member;
      entries.push({
        id: 'message',
        label: $t('ui_message_2f77668a'),
        icon: 'message',
        onSelect: () => message(user)
      });
    }

    if (targetChannel && !isActiveConversation && onOpenConversation) {
      const open = onOpenConversation;
      entries.push({
        id: 'open-dm',
        label: $t('dm_open_conversation'),
        icon: 'message',
        onSelect: () => {
          open(targetChannel);
        }
      });
    }

    const changeReadState = isUnread ? onMarkRead : onMarkUnread;
    if (targetChannel && changeReadState) {
      entries.push({
        id: isUnread ? 'mark-read' : 'mark-unread',
        label: isUnread ? $t('chat_mark_read') : $t('chat_mark_unread'),
        icon: isUnread ? 'check' : 'mail',
        disabled: markingRead,
        onSelect: () => changeReadState(targetChannel)
      });
    }

    if (publicHandle) {
      entries.push({
        id: 'copy-username',
        label: $t('ui_copy_username_7ba3cdab'),
        icon: 'copy',
        onSelect: () =>
          copyToClipboard(`@${publicHandle.replace(/^@/, '')}`, $t('dm_username_copied'))
      });
    }

    if (member) {
      const ref = entityRef(member);
      entries.push({
        id: 'copy-user-id',
        label: $t('profile_copy_user_id'),
        icon: 'copy',
        onSelect: () => copyToClipboard(ref, $t('profile_user_id_copied'))
      });
    }

    if (targetChannel) {
      const href = directMessagePath(targetChannel);
      entries.push({
        id: 'copy-dm-link',
        label: $t('dm_copy_link'),
        icon: 'copy',
        onSelect: () =>
          copyToClipboard(new URL(href, window.location.origin).href, $t('dm_link_copied'))
      });
    }

    if (targetChannel && isGroupDm(targetChannel) && onLeaveGroup) {
      const leave = onLeaveGroup;
      entries.push({ kind: 'separator', id: 'sep-leave' });
      entries.push({
        id: 'leave-group',
        label: $t('ui_leave_group_3475393d'),
        icon: 'logout',
        danger: true,
        disabled: groupBusy,
        subtitle: groupBusy ? $t('ui_updating_dfe40efe') : undefined,
        onSelect: () => leave(targetChannel)
      });
    }

    if (supportsRelationships && targetRecipient) {
      entries.push({ kind: 'separator', id: 'sep-relationship' });
      if (targetRecipient.profile_resolved === false) {
        entries.push({
          id: 'block-user',
          label: $t('profile_block'),
          icon: 'shield',
          danger: true,
          disabled: true,
          subtitle: $t('ui_profile_unavailable_158e5a22'),
          onSelect: () => undefined
        });
      } else {
        if (relationshipType === 'friend') {
          entries.push({
            id: 'remove-friend',
            label: $t('dm_remove_friend'),
            icon: 'x',
            danger: true,
            disabled: relationshipBusy,
            subtitle: relationshipBusy ? $t('ui_updating_dfe40efe') : undefined,
            onSelect: () => handleFriendChange(targetRecipient, 'remove')
          });
        } else if (publicHandle && !isApplicationUser(targetRecipient)) {
          if (relationshipType === 'none') {
            entries.push({
              id: 'add-friend',
              label: $t('profile_add_friend'),
              icon: 'user-plus',
              disabled: relationshipBusy,
              subtitle: relationshipBusy ? $t('ui_updating_dfe40efe') : undefined,
              onSelect: () => handleFriendChange(targetRecipient, 'add')
            });
          } else if (relationshipType === 'pending_in') {
            entries.push({
              id: 'accept-request',
              label: $t('profile_accept_request'),
              icon: 'check',
              disabled: relationshipBusy,
              subtitle: relationshipBusy ? $t('ui_updating_dfe40efe') : undefined,
              onSelect: () => handleFriendChange(targetRecipient, 'accept')
            });
          } else if (relationshipType === 'pending_out') {
            entries.push({
              id: 'request-sent',
              label: $t('profile_request_sent'),
              icon: 'user-clock',
              disabled: true,
              onSelect: () => undefined
            });
          }
        }
        const isBlocked = relationshipType === 'blocked';
        entries.push({
          id: isBlocked ? 'unblock-user' : 'block-user',
          label: isBlocked ? $t('ui_unblock_712da631') : $t('profile_block'),
          icon: 'shield',
          danger: !isBlocked,
          disabled: relationshipBusy,
          subtitle: relationshipBusy ? $t('ui_updating_dfe40efe') : undefined,
          onSelect: () => handleToggleBlock(targetRecipient, !isBlocked)
        });
      }
    }

    if (member && onModerate && moderationActions.length) {
      const moderate = onModerate;
      const user = member;
      entries.push({ kind: 'separator', id: 'sep-moderation' });
      for (const { id } of moderationActions) {
        entries.push({
          id,
          label:
            id === 'timeout'
              ? $t('ui_timeout_70594d93')
              : id === 'kick'
                ? $t('ui_kick_37ca3cfb')
                : $t('ui_ban_520ed297'),
          icon: id === 'timeout' ? 'user-clock' : id === 'kick' ? 'user-minus' : 'shield',
          danger: true,
          onSelect: () => moderate(user, id)
        });
      }
    }
    return entries;
  });
</script>

<ContextMenu
  {x}
  {y}
  label={channel
    ? $t('dm_context_menu_label', { name: dmTitle(channel) })
    : member
      ? userDisplayName(member)
      : ''}
  {items}
  {onClose}
/>
