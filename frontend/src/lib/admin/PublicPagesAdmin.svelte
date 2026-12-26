<script lang="ts">
  import { onMount } from 'svelte';
  import { userErrorMessage } from '$lib/api/client';
  import { isStalePublicPages } from '$lib/chat/public-pages';
  import ConfirmDialog from '$lib/components/ConfirmDialog.svelte';
  import Icon from '$lib/components/Icon.svelte';
  import { activeLocale, formatDateTime, t } from '$lib/ui/locale';
  import {
    fetchAdminPublicPages,
    saveAdminPublicPages,
    setPublicSuspension,
    testPublicCdn,
    type AdminPublicPages,
    type SuspensionTarget
  } from './public-pages';

  let { onOpenReports }: { onOpenReports?: () => void } = $props();

  interface Suspension {
    type: SuspensionTarget;
    target: string;
    name: string;
    suspended: boolean;
  }

  let config = $state.raw<AdminPublicPages | null>(null);
  let busy = $state<'load' | 'settings' | 'cdn' | 'suspension' | ''>('');
  let error = $state('');
  let notice = $state('');
  let pausing = $state(false);
  let asking = $state.raw<Suspension | null>(null);
  let reason = $state('');
  let targetType = $state<'post' | 'author'>('post');
  let target = $state('');

  const number = (value: number) => value.toLocaleString($activeLocale);
  const totals = $derived(
    config
      ? ([
          ['public_admin_communities', config.counts.communities],
          ['public_forums', config.counts.forums],
          ['public_admin_posts', config.counts.posts],
          ['public_admin_open_reports', config.counts.open_reports]
        ] as const)
      : []
  );
  const targetValid = $derived(
    targetType === 'author' ? /^\d+@[^\s@]+$/.test(target.trim()) : /^\S+$/.test(target.trim())
  );

  async function run(
    action: Exclude<typeof busy, ''>,
    request: () => Promise<AdminPublicPages>,
    done = ''
  ): Promise<boolean> {
    if (busy) return false;
    busy = action;
    error = notice = '';
    try {
      config = await request();
      notice = done;
      return true;
    } catch (caught) {
      if (isStalePublicPages(caught)) {
        config = await fetchAdminPublicPages().catch(() => config);
        error = $t('public_settings_stale');
      } else
        error = userErrorMessage(
          caught,
          $t(action === 'load' ? 'public_settings_load_failed' : 'public_settings_save_failed')
        );
      return false;
    } finally {
      busy = '';
    }
  }

  const load = () => run('load', fetchAdminPublicPages);
  onMount(() => void load());

  async function save(enabled: boolean, discover: boolean) {
    const current = config;
    if (!current) return;
    await run(
      'settings',
      () => saveAdminPublicPages(current.version, enabled, discover),
      $t('settings_saved')
    );
    pausing = false;
  }

  function askSuspension(type: SuspensionTarget, id: string, name: string, suspended: boolean) {
    reason = error = notice = '';
    asking = { type, target: id, name, suspended };
  }

  async function saveSuspension() {
    const request = asking;
    if (!request || !reason.trim()) return;
    const saved = await run(
      'suspension',
      () => setPublicSuspension(request.type, request.target, request.suspended, reason),
      request.suspended ? $t('public_removed_cache_notice') : $t('public_admin_restored')
    );
    if (saved) {
      asking = null;
      if (request.target === target.trim()) target = '';
    }
  }
</script>

{#snippet moderation(type: SuspensionTarget, id: string, name: string, suspended: boolean)}
  {#if config?.can_moderate}
    <button
      class={suspended ? 'secondary-button small-button' : 'danger-text-button small-button'}
      type="button"
      disabled={!!busy}
      aria-label={`${$t(suspended ? 'public_admin_restore' : 'public_admin_suspend')}: ${name}`}
      onclick={() => askSuspension(type, id, name, !suspended)}
      >{$t(suspended ? 'public_admin_restore' : 'public_admin_suspend')}</button
    >
  {/if}
{/snippet}

{#snippet pageLink(url: string)}
  <!-- eslint-disable-next-line svelte/no-navigation-without-resolve -- Public pages are served outside this app. -->
  <a
    class="secondary-button small-button"
    href={url}
    target="_blank"
    rel="noopener"
    data-sveltekit-reload>{$t('public_view_page')}</a
  >
{/snippet}

<div class="public-admin">
  {#if error && !asking && !pausing}<p class="form-error" role="alert">{error}</p>{/if}
  {#if notice}<p class="notice" role="status">{notice}</p>{/if}
  {#if !config}
    <section>
      {#if busy}<p role="status">{$t('public_loading')}</p>
      {:else}<button class="secondary-button fit" type="button" onclick={() => void load()}
          >{$t('ui_try_again_d8b8392e')}</button
        >{/if}
    </section>
  {:else}
    {@const current = config}
    <section aria-labelledby="public-admin-settings">
      <h3 id="public-admin-settings">{$t('public_admin_settings')}</h3>
      <div class="toggle-list">
        <label class="toggle-row">
          <span>
            <strong>{$t('public_admin_enable')}</strong>
            <small
              >{!current.can_manage
                ? $t('public_admin_no_permission')
                : !current.readiness.ready && !current.enabled
                  ? $t('public_admin_not_ready')
                  : $t('public_admin_enable_help')}</small
            >
          </span>
          <input
            type="checkbox"
            checked={current.enabled}
            disabled={!!busy ||
              !current.can_manage ||
              (!current.enabled && !current.readiness.ready)}
            onchange={(event) => {
              const next = event.currentTarget.checked;
              // Show the saved value until the server accepts the change.
              event.currentTarget.checked = current.enabled;
              error = notice = '';
              if (next) void save(true, current.discover_enabled);
              else pausing = true;
            }}
          />
        </label>
        <label class="toggle-row">
          <span>
            <strong>{$t('public_admin_discover')}</strong>
            <small
              >{current.enabled
                ? $t('public_admin_discover_help')
                : $t('public_admin_discover_blocked')}</small
            >
          </span>
          <input
            type="checkbox"
            checked={current.discover_enabled}
            disabled={!!busy ||
              !current.can_manage ||
              (!current.enabled && !current.discover_enabled)}
            onchange={(event) => {
              const next = event.currentTarget.checked;
              event.currentTarget.checked = current.discover_enabled;
              void save(current.enabled, next);
            }}
          />
        </label>
      </div>
      <h4>{$t('public_admin_readiness')}</h4>
      <ul class="checks">
        {#each [['policies', current.readiness.policies], ['contact', current.readiness.contact], ['turnstile', current.readiness.turnstile]] as const as [name, ready] (name)}
          <li class:ready>
            <Icon name={ready ? 'check' : 'x'} size={17} />
            <span
              ><strong>{$t(`public_admin_ready_${name}`)}</strong>
              <small>{ready ? $t('public_admin_ready') : $t(`public_admin_missing_${name}`)}</small
              ></span
            >
          </li>
        {/each}
      </ul>
    </section>

    <section aria-labelledby="public-admin-totals">
      <h3 id="public-admin-totals">{$t('public_admin_activity')}</h3>
      <dl>
        {#each totals as [label, count] (label)}
          <div>
            <dt>{$t(label)}</dt>
            <dd>{number(count)}</dd>
          </div>
        {/each}
      </dl>
      {#if onOpenReports && current.counts.open_reports}
        <button class="secondary-button fit" type="button" onclick={onOpenReports}
          >{$t('public_admin_view_reports')}</button
        >
      {/if}
    </section>

    <section aria-labelledby="public-admin-cdn">
      <h3 id="public-admin-cdn">{$t('public_admin_cdn')}</h3>
      <p>
        {!current.cdn.enabled
          ? $t('public_admin_cdn_off')
          : !current.cdn.configured
            ? $t('public_admin_cdn_unconfigured')
            : current.cdn.verified_at
              ? $t('public_admin_cdn_verified', { date: formatDateTime(current.cdn.verified_at) })
              : $t('public_admin_cdn_unverified')}
      </p>
      {#if current.cdn.pending}
        <p>
          {$t('public_admin_cdn_pending', {
            count: current.cdn.pending,
            minutes: Math.max(1, Math.round((current.cdn.oldest_seconds ?? 0) / 60))
          })}
        </p>
      {/if}
      {#if current.cdn.last_error}
        <p class="form-error">
          {$t('public_admin_cdn_error', { error: current.cdn.last_error })}
        </p>
      {/if}
      {#if current.can_manage}
        <button
          class="secondary-button fit"
          type="button"
          disabled={!!busy || !current.cdn.configured}
          onclick={() => void run('cdn', testPublicCdn, $t('public_admin_cdn_tested'))}
          >{busy === 'cdn' ? $t('public_working') : $t('public_admin_cdn_test')}</button
        >
        {#if !current.cdn.configured}<p>{$t('public_admin_cdn_test_blocked')}</p>{/if}
      {/if}
    </section>

    <section aria-labelledby="public-admin-communities">
      <h3 id="public-admin-communities">{$t('public_admin_communities_forums')}</h3>
      {#each current.communities as community (community.guild_ref)}
        <article>
          <div class="row">
            <div class="copy">
              <strong>{community.name}</strong>
              <small
                >{community.suspended
                  ? $t('public_suspended_reason', {
                      reason: community.suspend_reason || $t('public_no_reason')
                    })
                  : community.published
                    ? $t('public_state_public')
                    : $t('public_state_unpublished')}</small
              >
            </div>
            <div class="actions">
              {#if community.url && community.published && !community.suspended}
                {@render pageLink(community.url)}
              {/if}
              {@render moderation(
                'guild',
                community.guild_ref,
                community.name,
                community.suspended
              )}
            </div>
          </div>
          {#each community.forums as forum (forum.id)}
            <div class="row nested">
              <div class="copy">
                <span>{forum.name}</span>
                <small
                  >{forum.suspended
                    ? $t('public_suspended_reason', {
                        reason: forum.suspend_reason || $t('public_no_reason')
                      })
                    : forum.public
                      ? $t('public_state_public')
                      : $t('public_forum_members_only')}</small
                >
              </div>
              <div class="actions">
                {#if forum.url && forum.public && !forum.suspended && !community.suspended}
                  {@render pageLink(forum.url)}
                {/if}
                {@render moderation('forum', forum.id, forum.name, forum.suspended)}
              </div>
            </div>
          {/each}
        </article>
      {:else}
        <p>{$t('public_admin_no_communities')}</p>
      {/each}
    </section>

    <section aria-labelledby="public-admin-suspensions">
      <h3 id="public-admin-suspensions">{$t('public_admin_suspensions')}</h3>
      {#if current.can_moderate}
        <form
          class="target"
          onsubmit={(event) => {
            event.preventDefault();
            if (!busy && targetValid) askSuspension(targetType, target.trim(), target.trim(), true);
          }}
        >
          <label class="form-field">
            <span>{$t('public_admin_target')}</span>
            <select bind:value={targetType} disabled={!!busy}>
              <option value="post">{$t('public_admin_post')}</option>
              <option value="author">{$t('public_admin_author')}</option>
            </select>
          </label>
          <label class="form-field grow">
            <span
              >{$t(targetType === 'post' ? 'public_admin_post_id' : 'public_admin_author_id')}</span
            >
            <input
              bind:value={target}
              maxlength="280"
              autocomplete="off"
              spellcheck="false"
              disabled={!!busy}
              placeholder={targetType === 'author' ? '123456789@example.org' : ''}
            />
          </label>
          <button class="danger-button" disabled={!!busy || !targetValid}
            >{$t('public_admin_suspend')}</button
          >
        </form>
        <p>
          {$t(targetType === 'post' ? 'public_admin_post_id_help' : 'public_admin_author_id_help')}
        </p>
      {/if}
      <h4>{$t('public_admin_suspended_authors')}</h4>
      {#each current.suspended_authors as author (author.user_ref)}
        {@const name = author.username || author.user_ref}
        <div class="row">
          <div class="copy">
            <strong>{name}</strong>
            <small>{author.reason || $t('public_no_reason')}</small>
          </div>
          <div class="actions">{@render moderation('author', author.user_ref, name, true)}</div>
        </div>
      {:else}
        <p>{$t('public_admin_no_authors')}</p>
      {/each}
      <h4>{$t('public_admin_suspended_posts')}</h4>
      {#each current.suspended_posts as post (post.id)}
        {@const name = post.title || post.id}
        <div class="row">
          <div class="copy">
            <strong>{name}</strong>
            <small>{post.reason || $t('public_no_reason')}</small>
          </div>
          <div class="actions">{@render moderation('post', post.id, name, true)}</div>
        </div>
      {:else}
        <p>{$t('public_admin_no_posts')}</p>
      {/each}
    </section>
  {/if}
</div>

{#if pausing && config}
  <ConfirmDialog
    title={$t('public_admin_pause_title')}
    confirmLabel={$t('public_admin_pause')}
    danger
    busy={busy === 'settings'}
    {error}
    onConfirm={() => void save(false, config?.discover_enabled ?? false)}
    onClose={() => (pausing = false)}
  >
    <p>{$t('public_admin_pause_body')}</p>
  </ConfirmDialog>
{:else if asking}
  <ConfirmDialog
    title={$t(asking.suspended ? 'public_admin_suspend_title' : 'public_admin_restore_title', {
      name: asking.name
    })}
    confirmLabel={$t(asking.suspended ? 'public_admin_suspend' : 'public_admin_restore')}
    danger={asking.suspended}
    busy={busy === 'suspension'}
    disabled={!reason.trim()}
    {error}
    onConfirm={() => void saveSuspension()}
    onClose={() => (asking = null)}
  >
    <p>
      {$t(asking.suspended ? 'public_admin_suspend_body' : 'public_admin_restore_body')}
    </p>
    <label class="form-field">
      <span>{$t('public_admin_reason')}</span>
      <textarea bind:value={reason} maxlength="500" rows="3" required disabled={!!busy}></textarea>
      <small>{$t('public_admin_reason_help')}</small>
    </label>
  </ConfirmDialog>
{/if}

<style>
  .public-admin,
  section {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 1rem;
  }
  section {
    border: 1px solid var(--line);
    border-radius: var(--radius-lg);
    padding: clamp(0.9rem, 2vw, 1.4rem);
    background: var(--surface);
  }
  h3,
  h4,
  p,
  dl,
  dd {
    margin: 0;
  }
  h4 {
    font-size: 0.92rem;
  }
  p {
    color: var(--text-soft);
    font-size: 0.88rem;
    line-height: 1.5;
    overflow-wrap: anywhere;
  }
  p.form-error {
    color: var(--danger);
  }
  .fit {
    justify-self: start;
  }
  .checks {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 14rem), 1fr));
    gap: 0.75rem;
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .checks li {
    display: flex;
    gap: 0.55rem;
    color: var(--text-muted);
  }
  .checks li > :global(svg) {
    flex: none;
  }
  .checks li.ready > :global(svg) {
    color: var(--pine);
  }
  .checks span,
  .copy {
    display: grid;
    align-content: start;
    gap: 0.2rem;
    min-width: 0;
    overflow-wrap: anywhere;
  }
  .checks strong {
    color: var(--text);
    font-size: 0.88rem;
  }
  small {
    color: var(--text-muted);
    line-height: 1.45;
  }
  dl {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(8rem, 1fr));
    gap: 0.75rem;
  }
  dt {
    color: var(--text-muted);
    font-size: 0.82rem;
  }
  dd {
    font-size: 1.35rem;
    font-weight: var(--weight-bold);
  }
  article {
    display: grid;
    gap: 0.7rem;
    border-top: 1px solid var(--line-soft);
    padding-top: 1rem;
  }
  .row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem 1rem;
  }
  .row .copy {
    flex: 1 1 12rem;
  }
  .nested {
    padding-left: 1rem;
    border-left: 2px solid var(--line-soft);
  }
  .actions,
  .target {
    display: flex;
    flex-wrap: wrap;
    align-items: end;
    gap: 0.5rem;
  }
  .target {
    gap: 0.75rem;
  }
  .grow {
    flex: 1 1 14rem;
  }
</style>
