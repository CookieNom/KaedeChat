<script lang="ts">
  import PreviewMarkdown from './PreviewMarkdown.svelte';
  import { chatEntities } from '$lib/stores/entities.svelte';
  import { t } from '$lib/ui/locale';

  import type { Message } from '$lib/chat/types';
  import { verifiedMessageContent } from '$lib/chat/reconcile';
  import { entityRef } from '$lib/chat/refs';
  import { preferredLocale } from '$lib/ui/locale';
  import { userDisplayName } from '$lib/chat/users';
  import { shouldAllowNativeContextMenu } from '$lib/ui/context-menu';
  import ContextMenu, { type ContextMenuItem } from './ContextMenu.svelte';

  let {
    messages,
    loading = false,
    error = '',
    onClose,
    onJump,
    onUnpin,
    onRetry
  }: {
    messages: Message[];
    loading?: boolean;
    error?: string;
    onClose: () => void;
    onJump: (message: Message) => void;
    onUnpin?: (message: Message) => void;
    onRetry?: () => void;
  } = $props();

  let pinnedContextMenu = $state<{ message: Message; x: number; y: number } | null>(null);

  function messageText(message: Message): string {
    if (message.deleted_at || (message.e2ee && message.e2ee_verified !== true)) return '';
    return verifiedMessageContent(message) ?? '';
  }

  const pinnedContextMenuItems = $derived.by((): ContextMenuItem[] => {
    if (!pinnedContextMenu) return [];
    const message = pinnedContextMenu.message;
    const text = messageText(message);
    const items: ContextMenuItem[] = [
      {
        id: 'jump-pinned-message',
        label: 'Jump to Message',
        icon: 'message',
        onSelect: () => onJump(message)
      }
    ];
    if (text) {
      items.push({
        id: 'copy-pinned-message',
        label: 'Copy Message Text',
        icon: 'copy',
        onSelect: () => {
          void navigator.clipboard?.writeText(text);
        }
      });
    }
    if (onUnpin) {
      items.push(
        { kind: 'separator', id: 'sep-unpin' },
        {
          id: 'unpin-message',
          label: $t('ui_unpin_message_be8d20ff'),
          icon: 'trash',
          danger: true,
          onSelect: () => onUnpin?.(message)
        }
      );
    }
    return items;
  });

  function openPinnedContextMenu(event: MouseEvent, message: Message) {
    if (shouldAllowNativeContextMenu(event.target)) return;
    event.preventDefault();
    event.stopPropagation();
    pinnedContextMenu = { message, x: event.clientX, y: event.clientY };
  }
</script>

<aside class="pinned-messages-panel" aria-label={$t('ui_pinned_messages_4c0dbc8c')}>
  <header>
    <span aria-hidden="true">📌</span>
    <div>
      <strong>{$t('ui_pinned_messages_4c0dbc8c')}</strong>
      <small
        >{$t('ui_value0_saved_in_this_conversation_7f904862', {
          value0: String(messages.length)
        })}</small
      >
    </div>
    <button type="button" aria-label={$t('ui_close_pinned_messages_633d86f4')} onclick={onClose}
      >×</button
    >
  </header>
  <div class="pinned-message-list">
    {#if loading}
      <p>{$t('ui_loading_pinned_messages_f839bbf2')}</p>
    {:else if error}
      <div role="alert">
        <p class="form-error">{error}</p>
        {#if onRetry}<button type="button" onclick={onRetry}>{$t('ui_try_again_d8b8392e')}</button
          >{/if}
      </div>
    {:else if !messages.length}
      <div class="pinned-empty">
        <span aria-hidden="true">📌</span>
        <strong>{$t('ui_no_pinned_messages_yet_2ccc2323')}</strong>
        <p>{$t('ui_pinned_messages_stay_easy_to_find_here_a8a94032')}</p>
      </div>
    {:else}
      {#each messages.filter((message) => !chatEntities.isMessageBlocked(message)) as message (entityRef(message))}
        <div
          class="pinned-message-card"
          role="group"
          oncontextmenu={(event) => openPinnedContextMenu(event, message)}
        >
          <button class="pinned-message-jump" type="button" onclick={() => onJump(message)}>
            <span class="pinned-message-avatar" aria-hidden="true"
              >{message.author?.profile_resolved === false
                ? '•'
                : (message.author?.username.slice(0, 1).toUpperCase() ?? '•')}</span
            >
            <span>
              <strong
                >{message.author
                  ? userDisplayName(message.author)
                  : $t('ui_unknown_author_d5edd2d1')}</strong
              >
              <time datetime={message.created_at}
                >{new Date(message.created_at).toLocaleString(preferredLocale(), {
                  dateStyle: 'medium',
                  timeStyle: 'short'
                })}</time
              >
              <span class="pinned-message-content"
                ><PreviewMarkdown
                  content={message.deleted_at
                    ? $t('ui_message_removed_e82a13c0')
                    : message.e2ee && message.e2ee_verified !== true
                      ? $t('ui_can_t_decrypt_this_message_on_this_device_77848735')
                      : verifiedMessageContent(message) || $t('ui_attachment_040d2b36')}
                /></span
              >
            </span>
          </button>
          {#if onUnpin}
            <button
              class="pinned-message-unpin"
              type="button"
              aria-label={$t('ui_unpin_message_be8d20ff')}
              title={$t('ui_unpin_message_be8d20ff')}
              onclick={() => onUnpin?.(message)}>×</button
            >
          {/if}
        </div>
      {/each}
    {/if}
  </div>
</aside>

{#if pinnedContextMenu}
  <ContextMenu
    x={pinnedContextMenu.x}
    y={pinnedContextMenu.y}
    label="Pinned message menu"
    items={pinnedContextMenuItems}
    onClose={() => (pinnedContextMenu = null)}
  />
{/if}
