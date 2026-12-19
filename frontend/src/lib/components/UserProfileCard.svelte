<script lang="ts">
  import ProfileIntro from '$lib/components/ProfileIntro.svelte';
  import Toast from '$lib/components/Toast.svelte';
  import { activeLocale, t } from '$lib/ui/locale';

  import { goto } from '$app/navigation';
  import { resolve } from '$app/paths';
  import { api, ApiError, userErrorMessage } from '$lib/api/client';
  import type { ApplicationCommand } from '$lib/chat/application-commands';
  import {
    parseDirectoryBotProfileApplication,
    type DirectoryBotProfileApplication
  } from '$lib/chat/application-directory';
  import { userAppContextCommands } from '$lib/chat/context-commands';
  import { chatEntities } from '$lib/stores/entities.svelte';
  import {
    changeRelationship,
    isRelationshipMutating,
    type RelationshipAction
  } from '$lib/chat/relationship-actions.svelte';
  import { entityRef } from '$lib/chat/refs';
  import type { PresenceStatus, Relationship, Role, UserSummary } from '$lib/chat/types';
  import {
    accountCreatedAt,
    isSystemUser,
    isApplicationUser,
    userDisplayName,
    userPublicHandle
  } from '$lib/chat/users';
  import { assetUrl } from '$lib/media/assets';
  import { placeContextMenu } from '$lib/ui/context-menu';
  import { portal } from '$lib/ui/portal';
  import { tick } from 'svelte';
  import Icon, { type IconName } from './Icon.svelte';
  import AppContextCommandMenu from './AppContextCommandMenu.svelte';

  let {
    user,
    presence = 'offline',
    profileContext = 'dm',
    joinedAt = null,
    x,
    y,
    isSelf = false,
    onClose,
    onMessage,
    moderationActions = [],
    onModerate,
    roles = [],
    roleIds = [],
    manageableRoles = [],
    onRoleChange,
    applicationCommands = [],
    contextCommandAccountRef = null,
    onApplicationCommand,
    onRelationshipChange
  }: {
    user: UserSummary;
    presence?: PresenceStatus;
    profileContext?: 'guild' | 'dm';
    joinedAt?: string | null;
    x: number;
    y: number;
    isSelf?: boolean;
    onClose: () => void;
    onMessage?: (user: UserSummary) => void | string | null | Promise<void | string | null>;
    moderationActions?: Array<{ id: 'kick' | 'timeout' | 'ban'; label: string }>;
    onModerate?: (user: UserSummary, action: 'kick' | 'timeout' | 'ban') => void;
    roles?: Role[];
    roleIds?: string[];
    manageableRoles?: Role[];
    onRoleChange?: (user: UserSummary, role: Role, enabled: boolean) => Promise<void>;
    applicationCommands?: ApplicationCommand[];
    contextCommandAccountRef?: string | null;
    onApplicationCommand?: (command: ApplicationCommand, user: UserSummary) => void;
    onRelationshipChange?: (relationships: Relationship[]) => void;
  } = $props();

  type BannerMenuKind = 'friend' | 'more';

  let popover = $state<HTMLElement | null>(null);
  let friendButton = $state<HTMLButtonElement | null>(null);
  let moreButton = $state<HTMLButtonElement | null>(null);
  let bannerMenu = $state<HTMLElement | null>(null);
  let openBannerMenu = $state<BannerMenuKind | null>(null);
  let toastMessage = $state('');
  let relationshipType = $state<Relationship['type'] | 'none' | 'loading' | 'unavailable'>(
    'loading'
  );
  let friendshipSince = $state<string | null>(null);
  const relationshipBusy = $derived(isRelationshipMutating(user));
  let relationshipError = $state('');
  let messageBusy = $state(false);
  let messageError = $state('');
  let roleBusy = $state<string | null>(null);
  let roleError = $state('');
  let rolePickerOpen = $state(false);
  let roleSearch = $state('');
  let profileApplication = $state<DirectoryBotProfileApplication | null>(null);
  let profileApplicationError = $state('');
  let profileRequestGeneration = 0;

  const canBlock = $derived(!isSelf && !isSystemUser(user) && user.profile_resolved !== false);
  const supportsRelationships = $derived(canBlock && !isApplicationUser(user));
  const publicHandle = $derived(userPublicHandle(user));
  const assignedRoles = $derived(
    roles
      .filter((role) => roleIds.includes(role.id))
      .sort((left, right) => right.position - left.position)
  );
  const availableRoles = $derived(
    manageableRoles.filter(
      (role) =>
        !role.managed &&
        !roleIds.includes(role.id) &&
        role.name.toLowerCase().includes(roleSearch.trim().toLowerCase())
    )
  );
  const appContextCommands = $derived(userAppContextCommands(applicationCommands, user));

  const createdAt = $derived(accountCreatedAt(user));
  const membershipDate = $derived(
    validDate(profileContext === 'guild' ? joinedAt : friendshipSince)
  );
  const friendshipDays = $derived(
    membershipDate
      ? Math.max(0, Math.floor((Date.now() - membershipDate.getTime()) / 86_400_000))
      : 0
  );
  const friendMenuAvailable = $derived(
    supportsRelationships && ['friend', 'pending_in', 'pending_out'].includes(relationshipType)
  );
  const hasFooterActions = $derived(
    isSelf ||
      Boolean(profileApplication) ||
      Boolean(onMessage && !isSystemUser(user) && user.profile_resolved !== false)
  );

  function validDate(value: string | null): Date | null {
    if (!value) return null;
    const date = new Date(value);
    return Number.isFinite(date.getTime()) ? date : null;
  }

  function formatDate(date: Date): string {
    return date.toLocaleDateString($activeLocale, {
      month: 'short',
      day: 'numeric',
      year: 'numeric'
    });
  }

  function roleIsManageable(role: Role): boolean {
    return (
      !role.managed &&
      manageableRoles.some(
        (candidate) => candidate.id === role.id && candidate.origin_domain === role.origin_domain
      )
    );
  }

  function positionBannerMenu() {
    const trigger = openBannerMenu === 'friend' ? friendButton : moreButton;
    if (!bannerMenu || !trigger) return;
    const triggerRect = trigger.getBoundingClientRect();
    const menuRect = bannerMenu.getBoundingClientRect();
    const margin = 8;
    const gap = 6;
    const maxLeft = Math.max(margin, window.innerWidth - margin - menuRect.width);
    const preferredLeft = triggerRect.right - menuRect.width;
    const left = Math.round(Math.min(Math.max(margin, preferredLeft), maxLeft));
    const fitsBelow = triggerRect.bottom + gap + menuRect.height <= window.innerHeight - margin;
    const preferredTop = fitsBelow
      ? triggerRect.bottom + gap
      : triggerRect.top - gap - menuRect.height;
    const maxTop = Math.max(margin, window.innerHeight - margin - menuRect.height);
    const top = Math.round(Math.min(Math.max(margin, preferredTop), maxTop));
    bannerMenu.style.setProperty('left', `${left}px`);
    bannerMenu.style.setProperty('top', `${top}px`);
    bannerMenu.style.setProperty('right', 'auto');
    bannerMenu.style.setProperty('bottom', 'auto');
  }

  function enabledBannerMenuItems(): HTMLButtonElement[] {
    if (!bannerMenu) return [];
    return Array.from(
      bannerMenu.querySelectorAll<HTMLButtonElement>('button[role="menuitem"]:not(:disabled)')
    );
  }

  function closeBannerMenu(restoreFocus = false) {
    const previous = openBannerMenu;
    openBannerMenu = null;
    if (restoreFocus && previous) {
      const trigger = previous === 'friend' ? friendButton : moreButton;
      void tick().then(() => trigger?.focus({ preventScroll: true }));
    }
  }

  async function toggleBannerMenu(kind: BannerMenuKind) {
    if (openBannerMenu === kind) {
      closeBannerMenu(false);
      return;
    }
    openBannerMenu = kind;
    await tick();
    positionBannerMenu();
    const first = enabledBannerMenuItems()[0];
    if (first) first.focus({ preventScroll: true });
    else bannerMenu?.focus({ preventScroll: true });
  }

  function handleBannerMenuKeydown(event: KeyboardEvent) {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      closeBannerMenu(true);
      return;
    }
    const buttons = enabledBannerMenuItems();
    if (!buttons.length) return;
    const currentIndex = buttons.indexOf(document.activeElement as HTMLButtonElement);
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      buttons[(currentIndex + 1 + buttons.length) % buttons.length]?.focus();
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      buttons[(currentIndex - 1 + buttons.length) % buttons.length]?.focus();
    } else if (event.key === 'Home') {
      event.preventDefault();
      buttons[0]?.focus();
    } else if (event.key === 'End') {
      event.preventDefault();
      buttons.at(-1)?.focus();
    }
  }

  $effect(() => {
    const menu = bannerMenu;
    if (!menu || !openBannerMenu) return;
    positionBannerMenu();
    const observer = new ResizeObserver(positionBannerMenu);
    observer.observe(menu);
    window.addEventListener('resize', positionBannerMenu);
    return () => {
      observer.disconnect();
      window.removeEventListener('resize', positionBannerMenu);
    };
  });

  $effect(() => {
    const card = popover;
    if (!card) return;
    const targetX = x;
    const targetY = y;
    const place = () => {
      placeContextMenu(card, targetX, targetY);
      if (openBannerMenu) positionBannerMenu();
    };
    place();
    card.focus({ preventScroll: true });
    // Editors, the emoji picker and membership details change the card height.
    const observer = new ResizeObserver(place);
    observer.observe(card);
    window.addEventListener('resize', place);
    return () => {
      observer.disconnect();
      window.removeEventListener('resize', place);
    };
  });

  // Keep the card in sync with gateway updates without restarting requests
  // when a lookup merely refreshes the same person's avatar or bio.
  const profileRef = $derived(entityRef(user));
  const application = $derived(isApplicationUser(user));
  const useLiveRelationships = $derived(Boolean(chatEntities.currentUser) || application);
  $effect(() => {
    if (!canBlock || !useLiveRelationships) return;
    const current = chatEntities.relationships.get(profileRef);
    relationshipType = current?.type ?? 'none';
    friendshipSince = current?.type === 'friend' ? current.updated_at : null;
  });

  $effect(() => {
    const targetRef = profileRef;
    const targetIsApplication = application;
    const controller = new AbortController();
    const generation = ++profileRequestGeneration;
    openBannerMenu = null;
    relationshipError = '';
    messageError = '';
    messageBusy = false;
    profileApplication = null;
    profileApplicationError = '';
    if (canBlock && !useLiveRelationships) {
      relationshipType = 'loading';
      friendshipSince = null;
      void api<Relationship[]>('/users/@me/relationships', { signal: controller.signal })
        .then((relationships) => {
          if (
            generation !== profileRequestGeneration ||
            entityRef(user) !== targetRef ||
            isApplicationUser(user)
          ) {
            return;
          }
          const relationship = relationships.find(
            (candidate) => entityRef(candidate.user) === targetRef
          );
          relationshipType = relationship?.type ?? 'none';
          friendshipSince = relationship?.type === 'friend' ? relationship.updated_at : null;
        })
        .catch((caught: unknown) => {
          if (controller.signal.aborted || generation !== profileRequestGeneration) return;
          relationshipType = 'unavailable';
          relationshipError = userErrorMessage(
            caught,
            $t('ui_could_not_load_friendship_status_try_reopenin_777c503c')
          );
        });
    }
    if (targetIsApplication && canBlock) {
      void api<unknown>(`/application-directory/bot-profiles/${encodeURIComponent(targetRef)}`, {
        signal: controller.signal
      })
        .then((value) => {
          if (generation !== profileRequestGeneration || entityRef(user) !== targetRef) return;
          const application = parseDirectoryBotProfileApplication(value, targetRef);
          if (!application) throw new Error($t('ui_the_app_profile_response_is_invalid_fe7ac074'));
          profileApplication = application;
        })
        .catch((caught: unknown) => {
          if (
            controller.signal.aborted ||
            generation !== profileRequestGeneration ||
            (caught instanceof ApiError && caught.status === 404)
          ) {
            return;
          }
          profileApplicationError = userErrorMessage(
            caught,
            $t('ui_could_not_load_this_bot_s_installation_option_4cb63eca')
          );
        });
    }
    return () => {
      profileRequestGeneration += 1;
      controller.abort();
    };
  });

  async function applyRelationship(action: RelationshipAction) {
    if (!canBlock || relationshipBusy || ['loading', 'unavailable'].includes(relationshipType))
      return;
    const targetRef = profileRef;
    const generation = profileRequestGeneration;
    const trigger = action === 'block' ? moreButton : action === 'remove' ? friendButton : null;
    if (trigger) closeBannerMenu(false);
    relationshipError = '';
    try {
      const updated = await changeRelationship(user, action);
      if (!updated) {
        await tick();
        trigger?.focus({ preventScroll: true });
        return;
      }
      onRelationshipChange?.(updated);
      if (generation !== profileRequestGeneration || profileRef !== targetRef) return;
      const current = chatEntities.relationships.get(targetRef);
      relationshipType = current?.type ?? 'none';
      friendshipSince = current?.type === 'friend' ? current.updated_at : null;
      closeBannerMenu(false);
    } catch (caught) {
      if (generation !== profileRequestGeneration || profileRef !== targetRef) return;
      relationshipError = userErrorMessage(
        caught,
        action === 'block' || action === 'unblock'
          ? $t('profile_block_failed')
          : $t('ui_could_not_update_friendship_try_again_dd703ce2')
      );
    }
  }

  function friendButtonIcon(): IconName {
    if (relationshipType === 'friend') return 'user-check';
    if (relationshipType === 'pending_out') return 'user-clock';
    return 'user-plus';
  }

  function friendButtonLabel(): string {
    if (relationshipBusy) return $t('ui_updating_dfe40efe');
    switch (relationshipType) {
      case 'friend':
        return $t('profile_friends_status');
      case 'pending_in':
        return $t('profile_respond_request');
      case 'pending_out':
        return $t('profile_request_sent');
      case 'blocked':
        return $t('profile_friend_blocked_hint');
      case 'loading':
        return $t('profile_checking_friendship');
      case 'unavailable':
        return $t('profile_friendship_unavailable');
      default:
        return $t('profile_add_friend');
    }
  }

  function handleFriendButtonClick(event: MouseEvent) {
    event.stopPropagation();
    if (relationshipBusy) return;
    if (relationshipType === 'none') {
      closeBannerMenu(false);
      void applyRelationship('add');
      return;
    }
    if (friendMenuAvailable) {
      void toggleBannerMenu('friend');
    }
  }

  let copyingUsername = $state(false);

  async function copyUsername() {
    if (!publicHandle || copyingUsername) return;
    copyingUsername = true;
    try {
      await copyValue(`@${publicHandle.replace(/^@/, '')}`, $t('dm_username_copied'));
    } finally {
      copyingUsername = false;
    }
  }

  async function copyValue(value: string, successMessage: string) {
    closeBannerMenu(false);
    try {
      if (!navigator.clipboard?.writeText) throw new Error('Clipboard unavailable');
      await navigator.clipboard.writeText(value);
      toastMessage = successMessage;
    } catch {
      relationshipError = $t('dm_clipboard_denied');
    }
  }

  function dismissOverlays(event: PointerEvent) {
    const target = event.target;
    if (openBannerMenu && target instanceof Node) {
      const inMenu = bannerMenu?.contains(target) ?? false;
      const inFriendTrigger = friendButton?.contains(target) ?? false;
      const inMoreTrigger = moreButton?.contains(target) ?? false;
      if (!inMenu && !inFriendTrigger && !inMoreTrigger) {
        closeBannerMenu(false);
      }
    }
    if (!rolePickerOpen) return;
    if (target instanceof Element && target.closest('.user-role-add, .user-role-picker')) return;
    rolePickerOpen = false;
    roleSearch = '';
  }

  async function changeRole(role: Role, enabled: boolean) {
    if (!onRoleChange || roleBusy) return false;
    roleBusy = role.id;
    roleError = '';
    try {
      await onRoleChange(user, role, enabled);
      return true;
    } catch (caught) {
      roleError = userErrorMessage(caught, $t('ui_could_not_update_this_role_try_again_6549843d'));
      return false;
    } finally {
      roleBusy = null;
    }
  }
</script>

<svelte:window
  onkeydown={(event) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      if (rolePickerOpen) {
        rolePickerOpen = false;
        roleSearch = '';
        return;
      }
      if (openBannerMenu) {
        event.stopPropagation();
        closeBannerMenu(true);
        return;
      }
      onClose();
    }
  }}
  onpointerdown={(event) => {
    if (!openBannerMenu || !(event.target instanceof Node)) return;
    if (
      bannerMenu?.contains(event.target) ||
      friendButton?.contains(event.target) ||
      moreButton?.contains(event.target)
    ) {
      return;
    }
    closeBannerMenu(false);
  }}
/>

<Toast message={toastMessage} onDismiss={() => (toastMessage = '')} />

<div
  use:portal
  class="user-popover-layer"
  role="presentation"
  onpointerdown={(event) => {
    if (event.target === event.currentTarget) {
      closeBannerMenu(false);
      onClose();
    }
  }}
  oncontextmenu={(event) => {
    event.preventDefault();
    event.stopPropagation();
  }}
  onkeydown={(event) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      if (rolePickerOpen) {
        rolePickerOpen = false;
        roleSearch = '';
        return;
      }
      if (openBannerMenu) {
        closeBannerMenu(true);
        return;
      }
      onClose();
    }
  }}
>
  <div
    bind:this={popover}
    class="user-popover"
    role="dialog"
    aria-modal="true"
    aria-label={`${userDisplayName(user)}'s profile`}
    tabindex="-1"
    oncontextmenu={(event) => {
      event.preventDefault();
      event.stopPropagation();
    }}
    onpointerdown={dismissOverlays}
  >
    <div class="user-popover-banner">
      {#if user.banner_hash}
        <img src={assetUrl(user.banner_hash, 'thumbnail_512', user)} alt="" />
      {/if}
      <div class="user-popover-banner-actions">
        {#if supportsRelationships}
          <button
            bind:this={friendButton}
            class="user-popover-icon-btn"
            class:is-friend={relationshipType === 'friend'}
            class:is-pending-in={relationshipType === 'pending_in'}
            class:is-pending-out={relationshipType === 'pending_out'}
            class:is-active={openBannerMenu === 'friend'}
            type="button"
            disabled={relationshipBusy ||
              ['loading', 'unavailable', 'blocked'].includes(relationshipType)}
            aria-label={friendButtonLabel()}
            title={friendButtonLabel()}
            aria-haspopup={friendMenuAvailable ? 'menu' : undefined}
            aria-expanded={friendMenuAvailable ? openBannerMenu === 'friend' : undefined}
            onclick={handleFriendButtonClick}
          >
            <Icon name={friendButtonIcon()} size={18} />
            {#if relationshipType === 'pending_in'}
              <span class="pending-badge" aria-hidden="true"></span>
            {/if}
          </button>
        {/if}
        <button
          bind:this={moreButton}
          class="user-popover-icon-btn"
          class:is-active={openBannerMenu === 'more'}
          type="button"
          aria-label={$t('profile_more_options')}
          title={$t('profile_more_options')}
          aria-haspopup="menu"
          aria-expanded={openBannerMenu === 'more'}
          onclick={(event) => {
            event.stopPropagation();
            void toggleBannerMenu('more');
          }}
        >
          <Icon name="more" size={18} />
        </button>
      </div>
    </div>

    <div class="user-popover-content">
      {#key entityRef(user)}
        <ProfileIntro
          {user}
          {presence}
          editable={isSelf}
          onCopyUsername={publicHandle ? copyUsername : undefined}
          {copyingUsername}
          onSaved={(updated) => (user = updated)}
        />
      {/key}

      {#if supportsRelationships && relationshipType === 'pending_in'}
        <div
          class="user-popover-request-banner"
          role="group"
          aria-label={$t('profile_incoming_request')}
        >
          <span>{$t('profile_incoming_request')}</span>
          <div class="user-popover-request-actions">
            <button
              type="button"
              class="request-accept"
              disabled={relationshipBusy}
              onclick={() => void applyRelationship('accept')}
            >
              {$t('profile_accept')}
            </button>
            <button
              type="button"
              class="request-decline"
              disabled={relationshipBusy}
              onclick={() => void applyRelationship('dismiss-request')}
            >
              {$t('profile_decline')}
            </button>
          </div>
        </div>
      {:else if canBlock && relationshipType === 'blocked'}
        <div class="user-popover-blocked-banner">
          <span class="blocked-status">
            <Icon name="shield" size={15} />
            <span>{$t('profile_blocked')}</span>
          </span>
          <button
            type="button"
            disabled={relationshipBusy}
            onclick={() => void applyRelationship('unblock')}
          >
            {$t('ui_unblock_712da631')}
          </button>
        </div>
      {/if}

      {#if createdAt || membershipDate}
        <section class="user-popover-membership" aria-labelledby="user-popover-membership-heading">
          <h3 id="user-popover-membership-heading">{$t('profile_member_since')}</h3>
          <dl>
            {#if createdAt}
              <div>
                <dt>{$t('profile_account_created')}</dt>
                <dd><time datetime={createdAt.toISOString()}>{formatDate(createdAt)}</time></dd>
              </div>
            {/if}
            {#if membershipDate}
              <div>
                <dt>
                  {$t(
                    profileContext === 'guild' ? 'profile_joined_guild' : 'profile_friends_since'
                  )}
                </dt>
                <dd>
                  <time datetime={membershipDate.toISOString()}>{formatDate(membershipDate)}</time>
                  {#if profileContext === 'dm'}
                    <small>{$t('profile_friends_days', { days: friendshipDays })}</small>
                  {/if}
                </dd>
              </div>
            {/if}
          </dl>
        </section>
      {/if}

      {#if assignedRoles.length || manageableRoles.length}
        <section class="user-popover-roles" aria-labelledby="user-popover-roles-heading">
          <div class="user-role-heading">
            <h3 id="user-popover-roles-heading">{$t('ui_roles_c2533705')}</h3>
            {#if manageableRoles.length && onRoleChange}
              <button
                class="user-role-add"
                type="button"
                aria-label={$t('ui_add_role_e53a9362')}
                aria-expanded={rolePickerOpen}
                title={$t('ui_add_role_e53a9362')}
                onclick={(event) => {
                  event.stopPropagation();
                  rolePickerOpen = !rolePickerOpen;
                  roleSearch = '';
                }}>+</button
              >
            {/if}
          </div>
          <div class="user-role-tags">
            {#each assignedRoles as role (role.id + '@' + role.origin_domain)}
              <span>
                <i style={`--role-color: #${role.color.toString(16).padStart(6, '0')}`}></i>
                {role.name}
                {#if roleIsManageable(role) && onRoleChange}
                  <button
                    type="button"
                    aria-label={`Remove ${role.name}`}
                    title={`Remove ${role.name}`}
                    disabled={roleBusy !== null}
                    onclick={(event) => {
                      event.stopPropagation();
                      void changeRole(role, false);
                    }}>×</button
                  >
                {/if}
              </span>
            {/each}
            {#if !assignedRoles.length}<span class="user-role-empty"
                >{$t('ui_no_assigned_roles_b6ac794d')}</span
              >{/if}
          </div>
          {#if rolePickerOpen && onRoleChange}
            <div
              class="user-role-picker"
              role="dialog"
              tabindex="-1"
              aria-label={$t('ui_add_a_role_c97781fb')}
              onpointerdown={(event) => event.stopPropagation()}
            >
              <input
                bind:value={roleSearch}
                type="search"
                placeholder={$t('ui_search_roles_848b9c5d')}
                aria-label={$t('ui_search_roles_848b9c5d')}
              />
              <div>
                {#each availableRoles as role (role.id + '@' + role.origin_domain)}
                  <button
                    type="button"
                    disabled={roleBusy !== null}
                    onclick={(event) => {
                      event.stopPropagation();
                      void changeRole(role, true).then((saved) => {
                        if (saved) {
                          rolePickerOpen = false;
                          roleSearch = '';
                        }
                      });
                    }}
                  >
                    <i style={`--role-color: #${role.color.toString(16).padStart(6, '0')}`}></i>
                    <span>{role.name}</span>
                    {#if roleBusy === role.id}<small>{$t('ui_saving_23e39291')}</small>{/if}
                  </button>
                {:else}
                  <p>{$t('ui_no_matching_roles_available_59ac1598')}</p>
                {/each}
              </div>
            </div>
          {/if}
          {#if roleError}<p class="user-popover-error" role="alert">{roleError}</p>{/if}
        </section>
      {/if}

      {#if hasFooterActions}
        <div class="user-popover-footer">
          {#if isSelf}
            <a class="user-popover-primary" href={resolve('settings#profile')} onclick={onClose}>
              <Icon name="edit" size={17} />
              <span>{$t('ui_edit_profile_15c4aa13')}</span>
            </a>
          {:else}
            {#if profileApplication}
              <a
                class="user-popover-primary"
                href={resolve(
                  `applications/${encodeURIComponent(profileApplication.application_ref)}/install/${encodeURIComponent(profileApplication.install_template.slug)}` as `applications/${string}/install/${string}`
                )}
                onclick={onClose}
              >
                <Icon name="sparkles" size={17} />
                <span>
                  {profileApplication.install_template.install_types.includes('guild_install')
                    ? $t('ui_add_bot_to_a_guild_f3f28629')
                    : $t('ui_add_app_3de6a773')}
                </span>
              </a>
            {/if}
            {#if onMessage && !isSystemUser(user) && user.profile_resolved !== false}
              <button
                type="button"
                class="user-popover-message-btn"
                aria-label={$t('ui_message_2f77668a')}
                title={relationshipType === 'blocked'
                  ? $t('profile_message_blocked_hint')
                  : undefined}
                disabled={messageBusy ||
                  relationshipBusy ||
                  ['blocked', 'loading', 'unavailable'].includes(relationshipType)}
                onclick={async () => {
                  if (messageBusy || !onMessage) return;
                  const targetRef = profileRef;
                  messageBusy = true;
                  messageError = '';
                  try {
                    const result = await onMessage(user);
                    if (entityRef(user) === targetRef && typeof result === 'string' && result) {
                      messageError = result;
                    }
                  } catch (caught) {
                    if (entityRef(user) === targetRef) {
                      messageError = userErrorMessage(
                        caught,
                        $t('ui_could_not_open_a_direct_message_try_again_a1c9415b')
                      );
                    }
                  } finally {
                    if (entityRef(user) === targetRef) messageBusy = false;
                  }
                }}
              >
                <span>{$t('profile_message_user', { name: userDisplayName(user) })}</span>
                <Icon name="message" size={17} />
              </button>
            {/if}
          {/if}
        </div>
      {/if}

      {#if messageError}
        <p class="user-popover-error" role="alert">{messageError}</p>
      {/if}
      {#if relationshipError}
        <p class="user-popover-error" role="alert">{relationshipError}</p>
      {/if}
      {#if profileApplicationError}
        <p class="user-popover-error" role="alert">{profileApplicationError}</p>
      {/if}
    </div>
  </div>
</div>

{#if openBannerMenu === 'friend' && friendMenuAvailable}
  <div
    bind:this={bannerMenu}
    use:portal
    class="user-popover-dropdown"
    role="menu"
    tabindex="-1"
    aria-label={friendButtonLabel()}
    onkeydown={handleBannerMenuKeydown}
    oncontextmenu={(event) => {
      event.preventDefault();
      event.stopPropagation();
    }}
  >
    {#if relationshipType === 'friend'}
      <button
        type="button"
        role="menuitem"
        class="danger-item"
        disabled={relationshipBusy}
        onclick={() => void applyRelationship('remove')}
      >
        <Icon name="user-minus" size={16} />
        <span class="dropdown-item-copy">
          <span>{$t('profile_remove_friend')}</span>
          {#if relationshipBusy}<small>{$t('ui_updating_dfe40efe')}</small>{/if}
        </span>
      </button>
    {:else if relationshipType === 'pending_out'}
      <button
        type="button"
        role="menuitem"
        class="danger-item"
        disabled={relationshipBusy}
        onclick={() => void applyRelationship('dismiss-request')}
      >
        <Icon name="user-minus" size={16} />
        <span class="dropdown-item-copy">
          <span>{$t('profile_cancel_request')}</span>
          {#if relationshipBusy}<small>{$t('ui_updating_dfe40efe')}</small>{/if}
        </span>
      </button>
    {:else if relationshipType === 'pending_in'}
      <button
        type="button"
        role="menuitem"
        disabled={relationshipBusy}
        onclick={() => void applyRelationship('accept')}
      >
        <Icon name="user-check" size={16} />
        <span class="dropdown-item-copy">
          <span>{$t('profile_accept_request')}</span>
          {#if relationshipBusy}<small>{$t('ui_updating_dfe40efe')}</small>{/if}
        </span>
      </button>
      <button
        type="button"
        role="menuitem"
        class="danger-item"
        disabled={relationshipBusy}
        onclick={() => void applyRelationship('dismiss-request')}
      >
        <Icon name="x" size={16} />
        <span class="dropdown-item-copy">
          <span>{$t('profile_decline_request')}</span>
        </span>
      </button>
    {/if}
  </div>
{:else if openBannerMenu === 'more'}
  {@const hasTopSection =
    isSelf ||
    Boolean(profileApplication?.directory_listed) ||
    Boolean(onApplicationCommand && appContextCommands.length)}
  {@const hasModerationSection = Boolean(moderationActions.length && onModerate)}
  <div
    bind:this={bannerMenu}
    use:portal
    class="user-popover-dropdown"
    role="menu"
    tabindex="-1"
    aria-label={$t('profile_more_options')}
    onkeydown={handleBannerMenuKeydown}
    oncontextmenu={(event) => {
      event.preventDefault();
      event.stopPropagation();
    }}
  >
    {#if isSelf}
      <button
        type="button"
        role="menuitem"
        onclick={() => {
          closeBannerMenu(false);
          onClose();
          void goto(resolve('settings#profile'));
        }}
      >
        <Icon name="edit" size={16} />
        <span class="dropdown-item-copy"><span>{$t('ui_edit_profile_15c4aa13')}</span></span>
      </button>
    {/if}
    {#if profileApplication?.directory_listed}
      <button
        type="button"
        role="menuitem"
        onclick={() => {
          const targetHref = resolve(
            `application-directory/${encodeURIComponent(profileApplication!.application_ref)}` as `application-directory/${string}`
          );
          closeBannerMenu(false);
          onClose();
          void goto(targetHref);
        }}
      >
        <Icon name="globe" size={16} />
        <span class="dropdown-item-copy"><span>{$t('ui_view_app_profile_d6423864')}</span></span>
      </button>
    {/if}
    {#if onApplicationCommand && appContextCommands.length}
      <AppContextCommandMenu
        id={`profile-apps-${entityRef(user)}`}
        entries={appContextCommands}
        accountRef={contextCommandAccountRef}
        menuItem
        onSelect={(entry) => {
          closeBannerMenu(false);
          onApplicationCommand?.(entry.command, user);
          onClose();
        }}
      />
    {/if}

    {#if canBlock}
      {#if hasTopSection}
        <div class="dropdown-separator" role="separator"></div>
      {/if}
      <button
        type="button"
        role="menuitem"
        class:danger-item={relationshipType !== 'blocked'}
        disabled={relationshipBusy || ['loading', 'unavailable'].includes(relationshipType)}
        onclick={() => void applyRelationship(relationshipType === 'blocked' ? 'unblock' : 'block')}
      >
        <Icon name="shield" size={16} />
        <span class="dropdown-item-copy">
          <span>
            {relationshipType === 'blocked' ? $t('ui_unblock_712da631') : $t('profile_block')}
          </span>
          {#if relationshipBusy}
            <small>{$t('ui_updating_dfe40efe')}</small>
          {:else if relationshipType !== 'blocked'}
            <small>{$t('profile_block_help')}</small>
          {/if}
        </span>
      </button>
    {/if}

    {#if hasModerationSection}
      {#if hasTopSection || canBlock}
        <div class="dropdown-separator" role="separator"></div>
      {/if}
      {#each moderationActions as action (action.id)}
        <button
          type="button"
          role="menuitem"
          class:danger-item={action.id === 'kick' || action.id === 'ban'}
          onclick={() => {
            closeBannerMenu(false);
            // Closing clears the parent profile that supplies the user prop.
            onModerate?.(user, action.id);
            onClose();
          }}
        >
          <Icon name={action.id === 'timeout' ? 'clock' : 'shield'} size={16} />
          <span class="dropdown-item-copy"><span>{action.label}</span></span>
        </button>
      {/each}
    {/if}

    {#if hasTopSection || canBlock || hasModerationSection}
      <div class="dropdown-separator" role="separator"></div>
    {/if}
    {#if publicHandle}
      <button type="button" role="menuitem" disabled={copyingUsername} onclick={copyUsername}>
        <Icon name="copy" size={16} />
        <span class="dropdown-item-copy"><span>{$t('ui_copy_username_7ba3cdab')}</span></span>
      </button>
    {/if}
    <button
      type="button"
      role="menuitem"
      onclick={() => void copyValue(entityRef(user), $t('profile_user_id_copied'))}
    >
      <Icon name="hash" size={16} />
      <span class="dropdown-item-copy"><span>{$t('profile_copy_user_id')}</span></span>
    </button>
  </div>
{/if}

<style>
  .user-popover-layer {
    position: fixed;
    z-index: 219;
    inset: 0;
  }

  .user-popover {
    position: fixed;
    z-index: 1;
    width: min(340px, calc(100vw - 20px));
    max-height: calc(100dvh - 20px);
    overflow-x: hidden;
    overflow-y: auto;
    border: 1px solid var(--line);
    border-radius: 18px;
    color: var(--text);
    background: var(--surface-raised);
    box-shadow: 0 24px 72px rgb(0 0 0 / 48%);
  }

  .user-popover:focus {
    outline: none;
  }

  .user-popover-banner {
    position: relative;
    height: 106px;
    overflow: hidden;
    background:
      radial-gradient(circle at 82% 12%, rgb(255 255 255 / 12%), transparent 34%),
      linear-gradient(135deg, color-mix(in srgb, var(--accent) 76%, #31221f), var(--pine));
  }

  .user-popover-banner::after {
    position: absolute;
    inset: 0;
    background: linear-gradient(to bottom, transparent 45%, rgb(0 0 0 / 18%));
    content: '';
    pointer-events: none;
  }

  .user-popover-banner img {
    width: 100%;
    height: 100%;
    object-fit: cover;
  }

  .user-popover-banner-actions {
    position: absolute;
    z-index: 2;
    top: 10px;
    right: 10px;
    display: flex;
    align-items: center;
    gap: 8px;
  }

  .user-popover-icon-btn {
    position: relative;
    display: grid;
    width: 32px;
    height: 32px;
    padding: 0;
    place-items: center;
    border: 1px solid rgb(255 255 255 / 14%);
    border-radius: 50%;
    color: white;
    background: rgb(14 13 12 / 64%);
    cursor: pointer;
    backdrop-filter: blur(8px);
    transition:
      background-color 120ms ease,
      border-color 120ms ease,
      opacity 120ms ease;
  }

  .user-popover-icon-btn:hover:not(:disabled),
  .user-popover-icon-btn.is-active {
    border-color: rgb(255 255 255 / 28%);
    background: rgb(14 13 12 / 86%);
  }

  .user-popover-icon-btn:focus-visible {
    outline: 2px solid white;
    outline-offset: 2px;
  }

  .user-popover-icon-btn:disabled {
    cursor: not-allowed;
    opacity: 0.56;
  }

  .user-popover-icon-btn.is-pending-in {
    border-color: color-mix(in srgb, var(--accent) 70%, white);
    background: color-mix(in srgb, var(--accent) 68%, rgb(14 13 12 / 82%));
  }

  .pending-badge {
    position: absolute;
    top: -1px;
    right: -1px;
    width: 9px;
    height: 9px;
    border: 2px solid rgb(14 13 12 / 88%);
    border-radius: 50%;
    background: #3ba55d;
  }

  .user-popover-content {
    position: relative;
    display: grid;
    gap: 0;
    padding: 0 18px 18px;
    grid-template-columns: minmax(0, 1fr);
  }

  .user-popover-request-banner,
  .user-popover-blocked-banner {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px 10px;
    margin-top: 12px;
    border: 1px solid var(--line);
    border-radius: 11px;
    padding: 9px 11px;
    background: var(--surface-subtle);
    font-size: 0.76rem;
    font-weight: var(--weight-semibold);
  }

  .user-popover-request-actions {
    display: flex;
    align-items: center;
    gap: 6px;
    margin-left: auto;
  }

  .user-popover-request-actions button,
  .user-popover-blocked-banner > button {
    min-height: 30px;
    border: 1px solid var(--line);
    border-radius: 8px;
    padding: 4px 10px;
    color: var(--text);
    background: var(--surface-raised);
    font: inherit;
    font-size: 0.72rem;
    font-weight: var(--weight-bold);
    cursor: pointer;
  }

  .user-popover-request-actions .request-accept {
    border-color: var(--accent);
    color: var(--on-accent);
    background: var(--accent);
  }

  .user-popover-request-actions .request-accept:hover:not(:disabled) {
    border-color: var(--accent-hover);
    background: var(--accent-hover);
  }

  .user-popover-request-actions .request-decline:hover:not(:disabled),
  .user-popover-blocked-banner > button:hover:not(:disabled) {
    background: var(--surface-hover);
  }

  .user-popover-request-actions button:disabled,
  .user-popover-blocked-banner > button:disabled {
    cursor: not-allowed;
    opacity: 0.65;
  }

  .blocked-status {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    color: var(--text-muted);
  }

  .user-popover-membership {
    display: grid;
    gap: 6px;
    margin-top: 14px;
    border-top: 1px solid var(--line-soft);
    padding-top: 13px;
  }

  .user-popover-membership h3 {
    margin: 0;
    color: var(--text-muted);
    font-size: 0.63rem;
    font-weight: 800;
    letter-spacing: 0.08em;
    text-transform: uppercase;
  }

  .user-popover-membership dl {
    display: flex;
    flex-wrap: wrap;
    gap: 12px 20px;
    margin: 2px 0 0;
  }

  .user-popover-membership dt,
  .user-popover-membership small {
    color: var(--text-muted);
    font-size: 0.65rem;
    line-height: 1.5;
  }

  .user-popover-membership dd {
    margin: 3px 0 0;
    color: var(--text-soft);
    font-size: 0.76rem;
    line-height: 1.5;
  }

  .user-popover-membership small {
    display: block;
  }

  .user-popover-roles {
    display: grid;
    gap: 8px;
    margin-top: 14px;
    border-top: 1px solid var(--line-soft);
    padding-top: 13px;
  }

  .user-popover-roles h3 {
    margin: 0;
    color: var(--text-muted);
    font-size: 0.63rem;
    font-weight: 800;
    letter-spacing: 0.08em;
    text-transform: uppercase;
  }

  .user-role-heading {
    display: flex;
    align-items: center;
    justify-content: space-between;
  }

  .user-role-add {
    display: grid;
    width: 24px;
    height: 24px;
    place-items: center;
    border: 0;
    border-radius: 7px;
    padding: 0;
    color: var(--text-muted);
    background: transparent;
    font-size: 1.15rem;
    cursor: pointer;
  }

  .user-role-add:hover,
  .user-role-add[aria-expanded='true'] {
    color: var(--text);
    background: var(--surface-hover);
  }

  .user-role-tags {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }

  .user-role-tags span {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    border: 1px solid var(--line-soft);
    border-radius: 999px;
    padding: 4px 8px;
    color: var(--text-soft);
    background: var(--surface-subtle);
    font-size: 0.68rem;
  }

  .user-role-tags span > button {
    display: grid;
    width: 16px;
    height: 16px;
    place-items: center;
    border: 0;
    border-radius: 50%;
    padding: 0;
    color: var(--text-muted);
    background: transparent;
    line-height: 1;
    cursor: pointer;
  }

  .user-role-tags span > button:hover {
    color: var(--text);
    background: var(--surface-hover);
  }

  .user-role-tags i,
  .user-role-picker button > i {
    width: 8px;
    height: 8px;
    flex: 0 0 auto;
    border-radius: 50%;
    background: var(--role-color);
  }

  .user-role-empty {
    border-style: dashed !important;
    margin: 0;
    color: var(--text-muted);
    font-size: 0.72rem;
  }

  .user-role-picker {
    display: grid;
    gap: 8px;
    border: 1px solid var(--line);
    border-radius: 12px;
    padding: 8px;
    background: var(--surface-overlay, var(--surface-raised));
    box-shadow: var(--shadow-md);
  }

  .user-role-picker > input {
    width: 100%;
    min-height: 36px;
    border: 1px solid var(--line);
    border-radius: 8px;
    padding: 0 10px;
    color: var(--text);
    background: var(--surface-inset);
  }

  .user-role-picker > div {
    display: grid;
    max-height: 180px;
    overflow-y: auto;
  }

  .user-role-picker button {
    display: grid;
    min-height: 38px;
    grid-template-columns: auto minmax(0, 1fr) auto;
    align-items: center;
    gap: 8px;
    border: 0;
    border-radius: 8px;
    padding: 7px 8px;
    color: var(--text-soft);
    background: transparent;
    font-size: 0.74rem;
    text-align: left;
    cursor: pointer;
  }

  .user-role-picker button:hover {
    color: var(--text);
    background: var(--surface-subtle);
  }

  .user-role-picker small,
  .user-role-picker p {
    margin: 0;
    color: var(--text-muted);
    font-size: 0.63rem;
  }

  .user-role-picker p {
    padding: 10px 8px;
  }

  .user-popover-footer {
    display: grid;
    gap: 8px;
    margin-top: 15px;
  }

  .user-popover-footer .user-popover-primary {
    display: inline-flex;
    width: 100%;
    min-width: 0;
    min-height: 40px;
    align-items: center;
    justify-content: center;
    gap: 8px;
    border: 1px solid var(--accent);
    border-radius: 10px;
    padding: 8px 14px;
    color: var(--on-accent);
    background: var(--accent);
    font-size: 0.8rem;
    font-weight: var(--weight-bold);
    text-decoration: none;
    cursor: pointer;
  }

  .user-popover-footer .user-popover-primary:hover {
    border-color: var(--accent-hover);
    background: var(--accent-hover);
  }

  .user-popover-message-btn {
    display: flex;
    width: 100%;
    min-width: 0;
    min-height: 42px;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    border: 1px solid var(--line);
    border-radius: 10px;
    padding: 9px 13px;
    color: var(--text-soft);
    background: var(--surface-inset, var(--surface-subtle));
    font: inherit;
    font-size: 0.82rem;
    font-weight: var(--weight-medium);
    text-align: left;
    cursor: pointer;
    transition:
      border-color 120ms ease,
      background-color 120ms ease,
      color 120ms ease;
  }

  .user-popover-message-btn > span {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .user-popover-message-btn :global(svg) {
    flex: 0 0 auto;
    color: var(--text-muted);
  }

  .user-popover-message-btn:hover:not(:disabled) {
    border-color: color-mix(in srgb, var(--text-muted) 52%, var(--line));
    color: var(--text);
    background: var(--surface-hover);
  }

  .user-popover-message-btn:hover:not(:disabled) :global(svg) {
    color: var(--text);
  }

  .user-popover-message-btn:disabled {
    cursor: not-allowed;
    opacity: 0.6;
  }

  .user-popover-dropdown {
    position: fixed;
    z-index: 1300;
    display: grid;
    min-width: 210px;
    width: max-content;
    max-width: min(280px, calc(100vw - 16px));
    max-height: min(420px, calc(100dvh - 16px));
    gap: 0.15rem;
    overflow-y: auto;
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    padding: 0.35rem;
    color: var(--text);
    background: var(--surface-raised);
    box-shadow: var(--shadow-lg);
  }

  .user-popover-dropdown:focus {
    outline: none;
  }

  .dropdown-separator {
    height: 1px;
    margin: 0.25rem 0.2rem;
    background: var(--line-soft);
  }

  .user-popover-dropdown :global(button) {
    display: flex;
    width: 100%;
    min-height: 37px;
    align-items: center;
    justify-content: flex-start;
    gap: 0.65rem;
    border: 0;
    border-radius: 8px;
    padding: 0.45rem 0.65rem;
    color: var(--text-soft);
    background: transparent;
    font: inherit;
    font-size: var(--text-label);
    font-weight: var(--weight-semibold);
    text-align: left;
    cursor: pointer;
  }

  .user-popover-dropdown :global(button:hover:not(:disabled)),
  .user-popover-dropdown :global(button:focus-visible:not(:disabled)) {
    color: var(--text);
    background: var(--surface-hover);
  }

  .user-popover-dropdown :global(button:disabled) {
    color: var(--text-muted);
    opacity: 0.58;
    cursor: not-allowed;
  }

  .user-popover-dropdown :global(button.danger-item) {
    color: var(--danger);
  }

  .user-popover-dropdown :global(button.danger-item:hover:not(:disabled)),
  .user-popover-dropdown :global(button.danger-item:focus-visible:not(:disabled)) {
    color: var(--danger);
    background: var(--danger-soft);
  }

  .user-popover-dropdown :global(svg) {
    flex: 0 0 auto;
  }

  .dropdown-item-copy {
    display: grid;
    min-width: 0;
    gap: 0.1rem;
  }

  .dropdown-item-copy > span {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .dropdown-item-copy > small {
    color: var(--text-muted);
    font-size: 0.7rem;
    font-weight: 500;
    line-height: 1.25;
    white-space: normal;
  }

  .user-popover-error {
    margin: 9px 2px 0;
    color: var(--danger);
    font-size: 0.68rem;
    line-height: 1.35;
  }

  @media (max-width: 420px) {
    .user-popover {
      width: calc(100vw - 16px);
    }
  }
</style>
