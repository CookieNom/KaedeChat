<script lang="ts">
  import UserListAvatar from '$lib/components/UserListAvatar.svelte';
  let saveNotice = $state('');
  import Toast from '$lib/components/Toast.svelte';
  import { t } from '$lib/ui/locale';

  import { entityKey } from '$lib/chat/refs';
  import type { CustomEmojiOption } from '$lib/chat/emojis';
  import { isForumChannel, isPinnedForumPost } from '$lib/chat/threads';
  import type { Channel, ForumTag, Guild, GuildMemberSummary, ThreadMember } from '$lib/chat/types';
  import { userDisplayName } from '$lib/chat/users';
  import { guildChannelPath } from '$lib/navigation/routes';
  import Icon from './Icon.svelte';
  import ForumTagEmoji from './ForumTagEmoji.svelte';

  let {
    guild,
    thread,
    parent,
    joined = false,
    notificationLevel = 'inherit',
    canEdit = false,
    canManage = false,
    canInviteMembers = false,
    canRemoveMembers = false,
    canEnableEncryption = false,
    canRekeyEncryption = false,
    busy = false,
    encryptionStatus = '',
    threadMembers = [],
    guildMembers = [],
    availableTags = [],
    customEmojis = [],
    isPublic = false,
    onMembership,
    onNotifications,
    onRename,
    onEncryption,
    onInvitable,
    onArchive,
    onPostContextMenu,
    onReport,
    reported = false,
    onLock,
    onMemberChange,
    onPin,
    onTagsChange,
    onDelete
  }: {
    guild: Guild;
    thread: Channel;
    parent: Channel | null;
    joined?: boolean;
    notificationLevel?: ThreadMember['notification_level'];
    canEdit?: boolean;
    canManage?: boolean;
    canInviteMembers?: boolean;
    canRemoveMembers?: boolean;
    canEnableEncryption?: boolean;
    canRekeyEncryption?: boolean;
    busy?: boolean;
    encryptionStatus?: string;
    threadMembers?: ThreadMember[];
    guildMembers?: GuildMemberSummary[];
    availableTags?: ForumTag[];
    customEmojis?: CustomEmojiOption[];
    isPublic?: boolean;
    onMembership: (joined: boolean) => Promise<void> | void;
    onNotifications: (
      level: NonNullable<ThreadMember['notification_level']>
    ) => Promise<void> | void;
    onRename: (name: string) => Promise<boolean | void> | boolean | void;
    onEncryption: () => Promise<void> | void;
    onInvitable: (invitable: boolean) => Promise<void> | void;
    onArchive: (archived: boolean) => Promise<void> | void;
    onPostContextMenu?: (event: MouseEvent) => void;
    onReport?: () => void;
    reported?: boolean;
    onLock: (locked: boolean) => Promise<void> | void;
    onMemberChange: (userRef: string, joined: boolean) => Promise<void> | void;
    onPin: (pinned: boolean) => Promise<void> | void;
    onTagsChange: (tagIds: string[]) => Promise<void> | void;
    onDelete: () => Promise<void> | void;
  } = $props();

  let memberQuery = $state('');
  let renameOpen = $state(false);
  let renameName = $state('');
  let threadActionsRoot = $state<HTMLElement | null>(null);
  let threadActionsMenu = $state<HTMLDetailsElement | null>(null);
  const forumPost = $derived(isForumChannel(parent));
  let notificationOptions: Array<{
    value: NonNullable<ThreadMember['notification_level']>;
    label: string;
  }> = $derived([
    { value: 'inherit', label: $t('ui_use_default_230969a6') },
    { value: 'all', label: $t('ui_all_messages_020dc04d') },
    { value: 'mentions', label: $t('ui_only_mentions_c7ccfee6') },
    { value: 'none', label: $t('ui_nothing_67e1bca0') }
  ]);
  const memberKeys = $derived(
    new Set(
      threadMembers.flatMap((member) => {
        if (member.user) return [entityKey(member.user)];
        if (member.user_id && member.user_domain)
          return [`${member.user_id}@${member.user_domain}`];
        return [];
      })
    )
  );
  const visibleGuildMembers = $derived(
    guildMembers
      .filter((member) =>
        userDisplayName(member.user).toLocaleLowerCase().includes(memberQuery.toLocaleLowerCase())
      )
      .slice(0, 50)
  );

  function toggleTag(tagId: string) {
    const current = thread.applied_tag_ids ?? [];
    const next = current.includes(tagId)
      ? current.filter((item) => item !== tagId)
      : current.length < 5
        ? [...current, tagId]
        : current;
    if (next !== current) void onTagsChange(next);
  }

  function startRename() {
    if (!canEdit || thread.archived) return;
    renameName = thread.name ?? '';
    renameOpen = true;
  }

  async function submitRename() {
    const name = renameName.trim();
    if (!name || name === thread.name || busy) return;
    saveNotice = '';
    if ((await onRename(name)) !== false) {
      renameOpen = false;
      saveNotice = 'Name saved.';
    }
  }

  function closeThreadActions(restoreFocus = false) {
    if (!threadActionsMenu?.open) return;
    threadActionsMenu.open = false;
    if (restoreFocus) threadActionsMenu.querySelector<HTMLElement>('summary')?.focus();
  }

  function runThreadAction(action: () => Promise<void> | void) {
    closeThreadActions();
    void action();
  }

  function dismissThreadActions(event: PointerEvent) {
    const target = event.target;
    if (!(target instanceof Node)) return;
    for (const details of threadActionsRoot?.querySelectorAll<HTMLDetailsElement>(
      'details[open]'
    ) ?? []) {
      if (!details.contains(target)) details.open = false;
    }
  }

  function dismissThreadActionsOnEscape(event: KeyboardEvent) {
    const details = threadActionsRoot?.querySelector<HTMLDetailsElement>('details[open]');
    if (!details || event.key !== 'Escape') return;
    event.preventDefault();
    details.open = false;
    details.querySelector<HTMLElement>('summary')?.focus();
  }
</script>

<Toast message={saveNotice} onDismiss={() => (saveNotice = '')} />

<!-- eslint-disable svelte/no-navigation-without-resolve -- guildChannelPath resolves the typed route -->
<svelte:window onpointerdown={dismissThreadActions} onkeydown={dismissThreadActionsOnEscape} />

<div class="thread-detail-header">
  <div class="thread-header">
    <div class="thread-heading" role="group" oncontextmenu={onPostContextMenu}>
      {#if !forumPost}
        <div class="thread-breadcrumb">
          {#if parent}<a href={guildChannelPath(guild, parent)}>{parent.name ?? 'channel'}</a><span
              >›</span
            >{/if}
          <span>{thread.name}</span>
        </div>
      {/if}
      <div class="thread-title">
        <Icon name={forumPost ? 'message' : 'threads'} size={18} />
        <strong>{thread.name}</strong>
        {#if thread.archived}<small>{$t('ui_archived_bdb86505')}</small>{/if}
        {#if thread.locked}<small
            >{forumPost ? $t('ui_closed_c21ead06') : $t('ui_locked_a424e33d')}</small
          >{/if}
      </div>
    </div>
    <div bind:this={threadActionsRoot} class="thread-actions">
      {#if !forumPost}
        <button
          type="button"
          disabled={busy || thread.archived}
          title={thread.archived ? $t('ui_archived_threads_cannot_be_joined_3cb2d207') : undefined}
          onclick={() => void onMembership(!joined)}
        >
          <Icon name={joined ? 'check' : 'bell'} size={16} />
          {joined ? $t('ui_leave_fc6e4a40') : $t('ui_join_fd30fe68')}
        </button>
      {/if}
      {#if !forumPost && joined && !thread.archived}
        <details>
          <summary
            aria-label={$t('ui_thread_notification_settings_e3b90dc8')}
            title={$t('ui_notification_settings_07a063ca')}
          >
            <Icon name="bell" size={17} />
          </summary>
          <div class="notification-popover">
            <strong>{$t('ui_notifications_78801183')}</strong>
            {#each notificationOptions as option (option.value)}
              <button
                class:selected={notificationLevel === option.value}
                type="button"
                disabled={busy}
                onclick={() => void onNotifications(option.value)}
              >
                <span>{option.label}</span>
                {#if notificationLevel === option.value}<Icon name="check" size={15} />{/if}
              </button>
            {/each}
          </div>
        </details>
      {/if}
      {#if !forumPost}
        <details>
          <summary
            ><Icon name="users" size={18} /><span
              >{thread.member_count ?? threadMembers.length}</span
            ></summary
          >
          <div class="member-popover">
            <strong>{$t('ui_thread_members_cdcd834a')}</strong>
            {#if canInviteMembers || canRemoveMembers}<input
                bind:value={memberQuery}
                placeholder={$t('ui_search_members_6497fc6f')}
                aria-label={$t('ui_search_members_6497fc6f')}
              />{/if}
            <div>
              {#each canInviteMembers || canRemoveMembers ? visibleGuildMembers : guildMembers.filter( (member) => memberKeys.has(entityKey(member.user)) ) as member (entityKey(member.user))}
                <label>
                  <UserListAvatar user={member.user} />
                  <span>{userDisplayName(member.user)}</span>
                  {#if canInviteMembers || canRemoveMembers}
                    <input
                      type="checkbox"
                      checked={memberKeys.has(entityKey(member.user))}
                      disabled={busy ||
                        (memberKeys.has(entityKey(member.user))
                          ? !canRemoveMembers
                          : !canInviteMembers)}
                      onchange={(event) =>
                        void onMemberChange(entityKey(member.user), event.currentTarget.checked)}
                    />
                  {/if}
                </label>
              {/each}
            </div>
          </div>
        </details>
      {/if}
      {#if forumPost && availableTags.length}
        <details>
          <summary>{$t('ui_tags_1331275b')}</summary>
          <div class="tag-popover">
            {#each availableTags as tag (tag.id)}
              <label>
                <span>
                  <ForumTagEmoji
                    {tag}
                    guildId={parent?.guild_id ?? thread.guild_id}
                    guildDomain={parent?.guild_domain ?? thread.guild_domain}
                    {customEmojis}
                  />
                  {tag.name}
                </span>
                <input
                  type="checkbox"
                  checked={(thread.applied_tag_ids ?? []).includes(tag.id)}
                  disabled={busy ||
                    thread.archived ||
                    !canEdit ||
                    (tag.moderated && !canManage) ||
                    (!(thread.applied_tag_ids ?? []).includes(tag.id) &&
                      (thread.applied_tag_ids ?? []).length >= 5)}
                  onchange={() => toggleTag(tag.id)}
                />
              </label>
            {/each}
          </div>
        </details>
      {/if}
      {#if (forumPost && onReport) || canEdit || canManage || canEnableEncryption || canRekeyEncryption}
        <details bind:this={threadActionsMenu}>
          <summary aria-label={$t('ui_thread_actions_3f526143')}
            ><Icon name="more" size={19} /></summary
          >
          <div class="thread-menu">
            {#if forumPost && onReport}
              <button type="button" disabled={reported} onclick={() => runThreadAction(onReport)}>
                {reported ? $t('report_submitted') : $t('report_forum_post')}
              </button>
            {/if}
            {#if canEnableEncryption || canRekeyEncryption}
              <button type="button" disabled={busy} onclick={() => runThreadAction(onEncryption)}>
                {canRekeyEncryption
                  ? $t('ui_secure_current_members_638bb60c')
                  : $t('ui_turn_on_end_to_end_encryption_1133faf3')}
              </button>
            {/if}
            {#if canEdit}
              <button
                type="button"
                disabled={busy || thread.archived}
                onclick={() => runThreadAction(startRename)}
              >
                {$t('ui_rename_value0_bb7a240d', { value0: String(forumPost ? 'Post' : 'Thread') })}
              </button>
              <button
                type="button"
                disabled={busy}
                onclick={() => runThreadAction(() => onArchive(!thread.archived))}
              >
                {thread.archived
                  ? `Unarchive ${forumPost ? $t('ui_post_a5554622') : $t('ui_thread_5373c7f8')}`
                  : `Archive ${forumPost ? $t('ui_post_a5554622') : $t('ui_thread_5373c7f8')}`}
              </button>
              {#if thread.type === 12}
                <button
                  type="button"
                  disabled={busy || thread.archived}
                  onclick={() => runThreadAction(() => onInvitable(!thread.invitable))}
                >
                  {thread.invitable
                    ? $t('ui_disable_member_invites_0b717631')
                    : $t('ui_allow_member_invites_4248bf56')}
                </button>
              {/if}
            {/if}
            {#if canManage}
              {#if forumPost}
                <button
                  type="button"
                  disabled={busy || thread.archived}
                  onclick={() => runThreadAction(() => onPin(!isPinnedForumPost(thread)))}
                >
                  {isPinnedForumPost(thread)
                    ? $t('ui_unpin_post_d0d533bb')
                    : $t('ui_pin_post_f4eab505')}
                </button>
              {/if}
              <button
                type="button"
                disabled={busy}
                onclick={() => runThreadAction(() => onLock(!thread.locked))}
              >
                {forumPost
                  ? thread.locked
                    ? $t('ui_reopen_post_754cab40')
                    : $t('ui_close_post_627ad5af')
                  : thread.locked
                    ? $t('ui_unlock_thread_f6cfa58c')
                    : $t('ui_lock_thread_a3a01699')}
              </button>
              <button
                class="danger"
                type="button"
                disabled={busy}
                onclick={() => runThreadAction(onDelete)}
              >
                {$t('ui_delete_value0_8782b778', { value0: String(forumPost ? 'Post' : 'Thread') })}
              </button>
            {/if}
          </div>
        </details>
      {/if}
      {#if forumPost && parent}
        <a
          class="thread-close-action"
          href={guildChannelPath(guild, parent)}
          aria-label={$t('ui_close_post_8ba96933')}
          title={$t('ui_close_post_8ba96933')}
        >
          <Icon name="x" size={19} />
        </a>
      {/if}
    </div>
  </div>
  {#if renameOpen}
    <div class="rename-dialog-layer" role="presentation">
      <button
        class="rename-dialog-backdrop"
        type="button"
        aria-label={$t('ui_close_rename_dialog_48e461c3')}
        disabled={busy}
        onclick={() => (renameOpen = false)}
      ></button>
      <div
        class="rename-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="rename-thread-title"
      >
        <header>
          <h2 id="rename-thread-title">
            {$t('ui_rename_value0_bb7a240d', { value0: String(forumPost ? 'Post' : 'Thread') })}
          </h2>
          <button
            type="button"
            aria-label={$t('ui_close_7d9eb7ac')}
            disabled={busy}
            onclick={() => (renameOpen = false)}>×</button
          >
        </header>
        <form
          onsubmit={(event) => {
            event.preventDefault();
            void submitRename();
          }}
        >
          <label>
            {$t('ui_value0_name_e746c221', { value0: String(forumPost ? 'Post' : 'Thread') })}
            <input bind:value={renameName} maxlength="100" required disabled={busy} />
          </label>
          {#if isPublic}<p>{$t('public_forum_edit_reminder')}</p>{/if}
          <footer>
            <button type="button" disabled={busy} onclick={() => (renameOpen = false)}>
              {$t('ui_cancel_19766ed6')}
            </button>
            <button
              class="primary"
              disabled={busy || !renameName.trim() || renameName.trim() === thread.name}
            >
              {busy ? $t('ui_saving_23e39291') : $t('ui_save_1509f561')}
            </button>
          </footer>
        </form>
      </div>
    </div>
  {/if}
  {#if encryptionStatus}
    <div class="thread-encryption" role="status">
      <Icon name="lock" size={16} />{encryptionStatus}
    </div>
  {/if}
</div>

<style>
  .thread-detail-header {
    display: grid;
    min-width: 0;
  }

  .rename-dialog-layer {
    position: fixed;
    z-index: 1200;
    inset: 0;
    display: grid;
    place-items: center;
    padding: 1rem;
  }

  .rename-dialog-backdrop {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    border: 0;
    background: rgb(0 0 0 / 72%);
  }

  .rename-dialog {
    position: relative;
    width: min(440px, 100%);
    border: 1px solid var(--line);
    border-radius: 14px;
    padding: 1rem;
    background: var(--surface);
    box-shadow: var(--shadow-lg);
  }

  .rename-dialog header,
  .rename-dialog footer {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 1rem;
  }

  .rename-dialog h2 {
    margin: 0;
  }

  .rename-dialog header > button {
    border: 0;
    color: var(--text-muted);
    background: transparent;
    font-size: 1.4rem;
  }

  .rename-dialog form,
  .rename-dialog label {
    display: grid;
    gap: 0.55rem;
  }

  .rename-dialog form {
    margin-top: 1rem;
  }

  .rename-dialog label {
    color: var(--text-soft);
    font-size: 0.75rem;
    font-weight: var(--weight-bold);
  }

  .rename-dialog input {
    min-height: 42px;
    border: 1px solid var(--line);
    border-radius: 8px;
    padding: 0 0.75rem;
    color: var(--text);
    background: var(--surface-subtle);
  }

  .rename-dialog footer {
    justify-content: flex-end;
    margin-top: 0.5rem;
  }

  .rename-dialog footer button {
    min-height: 38px;
    border: 0;
    border-radius: 7px;
    padding: 0.5rem 0.9rem;
    color: var(--text-soft);
    background: transparent;
    font-weight: var(--weight-bold);
  }

  .rename-dialog footer .primary {
    color: var(--on-accent);
    background: var(--accent);
  }

  .thread-header {
    display: flex;
    min-width: 0;
    min-height: 56px;
    align-items: center;
    justify-content: space-between;
    gap: 1rem;
    border-bottom: 1px solid var(--line);
    padding: 0.45rem 0.8rem;
    background: var(--surface);
  }

  .thread-heading {
    min-width: 0;
  }

  .thread-breadcrumb,
  .thread-title,
  .thread-actions {
    display: flex;
    min-width: 0;
    align-items: center;
    gap: 0.4rem;
  }

  .thread-breadcrumb {
    color: var(--text-muted);
    font-size: 0.66rem;
  }

  .thread-breadcrumb a {
    color: inherit;
    text-decoration: none;
  }

  .thread-header:has(.thread-close-action) .thread-actions {
    flex-shrink: 0;
  }

  .thread-title strong {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .thread-title small {
    border-radius: 999px;
    padding: 0.15rem 0.35rem;
    color: var(--text-muted);
    background: var(--surface-subtle);
    font-size: 0.6rem;
  }

  .thread-actions > button,
  .thread-actions > a,
  summary {
    display: inline-flex;
    min-height: 34px;
    align-items: center;
    gap: 0.35rem;
    border: 1px solid var(--line);
    border-radius: 7px;
    padding: 0.4rem 0.55rem;
    color: var(--text-soft);
    background: var(--surface-subtle);
    font-size: 0.72rem;
    font-weight: var(--weight-bold);
    cursor: pointer;
    list-style: none;
    text-decoration: none;
  }

  .thread-actions > a {
    width: 34px;
    justify-content: center;
    padding: 0;
  }

  summary::-webkit-details-marker {
    display: none;
  }

  details {
    position: relative;
  }

  .member-popover,
  .tag-popover,
  .notification-popover,
  .thread-menu {
    position: absolute;
    z-index: 20;
    top: calc(100% + 0.35rem);
    right: 0;
    display: grid;
    width: min(290px, calc(100vw - 2rem));
    gap: 0.55rem;
    border: 1px solid var(--line);
    border-radius: 9px;
    padding: 0.7rem;
    background: var(--surface-raised);
    box-shadow: var(--shadow-md);
  }

  .member-popover > div {
    display: grid;
    max-height: 260px;
    overflow: auto;
  }

  .tag-popover {
    width: 230px;
  }

  .notification-popover {
    width: 210px;
  }

  .notification-popover button {
    display: flex;
    min-height: 34px;
    align-items: center;
    justify-content: space-between;
    border: 0;
    border-radius: 6px;
    padding: 0.4rem 0.5rem;
    color: var(--text-soft);
    background: transparent;
    text-align: left;
  }

  .notification-popover button:hover,
  .notification-popover button.selected {
    background: var(--surface-hover);
  }

  .tag-popover label {
    display: flex;
    min-height: 34px;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem;
    color: var(--text-soft);
    font-size: 0.75rem;
  }

  .member-popover > input {
    min-height: 36px;
    border: 1px solid var(--line);
    border-radius: 7px;
    padding: 0 0.55rem;
    color: var(--text);
    background: var(--surface-subtle);
  }

  .member-popover label > span {
    flex: 1;
    overflow-wrap: anywhere;
  }

  .member-popover label {
    display: flex;
    min-height: 44px;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem;
    color: var(--text-soft);
    font-size: 0.75rem;
  }

  .thread-menu {
    width: min(180px, calc(100vw - 5rem));
    max-height: 70dvh;
    overflow-y: auto;
  }

  .thread-menu button {
    min-height: 34px;
    border: 0;
    border-radius: 6px;
    color: var(--text-soft);
    background: transparent;
    text-align: left;
  }

  .thread-menu button.danger {
    color: var(--danger);
  }

  .thread-menu button:hover {
    background: var(--surface-hover);
  }

  .thread-encryption {
    display: flex;
    align-items: center;
    gap: 0.45rem;
    border-bottom: 1px solid var(--line);
    padding: 0.45rem 0.8rem;
    color: var(--text-muted);
    background: var(--surface-subtle);
    font-size: 0.72rem;
  }

  @media (max-width: 680px) {
    .thread-header {
      align-items: flex-start;
    }

    .thread-actions > button {
      font-size: 0;
    }

    .thread-actions > button :global(svg) {
      margin: auto;
    }

    .thread-breadcrumb {
      max-width: 46vw;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
  }
</style>
