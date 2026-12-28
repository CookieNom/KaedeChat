<script lang="ts">
  import { onMount } from 'svelte';
  import { api, userErrorMessage } from '$lib/api/client';
  import { formatDateTime, t } from '$lib/ui/locale';
  import ConfirmDialog from './ConfirmDialog.svelte';
  import Icon from './Icon.svelte';

  interface PublicPost {
    id: string;
    kind: 'topic' | 'reply';
    title: string;
    excerpt: string;
    forum_name: string;
    guild_name: string;
    url: string | null;
    published_at: string;
    state: 'live' | 'hidden';
  }
  interface PublicPostPage {
    items: PublicPost[];
    next_cursor: string | null;
  }

  const path = '/users/@me/public-posts';
  let posts = $state<PublicPost[]>([]);
  let cursor = $state<string | null>(null);
  let loaded = $state(false);
  let loading = $state(false);
  let busy = $state(false);
  let error = $state('');
  let notice = $state('');
  let asking = $state<PublicPost | 'all' | null>(null);
  let withdrawError = $state('');

  async function load(more = false) {
    if (loading) return;
    loading = true;
    error = '';
    try {
      const page = await api<PublicPostPage>(
        more && cursor ? `${path}?cursor=${encodeURIComponent(cursor)}` : path
      );
      const known = new Set(more ? posts.map((post) => post.id) : []);
      posts = [...(more ? posts : []), ...page.items.filter((post) => !known.has(post.id))];
      cursor = page.next_cursor;
      loaded = true;
    } catch (caught) {
      error = userErrorMessage(caught, $t('public_posts_failed'));
    } finally {
      loading = false;
    }
  }
  onMount(() => void load());

  function ask(target: PublicPost | 'all') {
    withdrawError = '';
    notice = '';
    asking = target;
  }

  async function withdraw() {
    const target = asking;
    if (!target || busy) return;
    busy = true;
    withdrawError = '';
    try {
      await api(target === 'all' ? path : `${path}/${encodeURIComponent(target.id)}`, {
        method: 'DELETE'
      });
      asking = null;
      notice = $t(target === 'all' ? 'public_posts_withdrawn_all' : 'public_posts_withdrawn');
      if (target === 'all') {
        posts = [];
        cursor = null;
      } else posts = posts.filter((post) => post.id !== target.id);
      // Taking down a topic also changes what its replies show.
      if (target === 'all' || target.kind === 'topic' || (!posts.length && cursor)) await load();
    } catch (caught) {
      withdrawError = userErrorMessage(caught, $t('public_posts_withdraw_failed'));
    } finally {
      busy = false;
    }
  }
</script>

<section id="public-posts" class="settings-section">
  <div class="settings-section-heading">
    <span class="section-icon"><Icon name="globe" /></span>
    <div>
      <h2>{$t('public_posts_title')}</h2>
      <p>{$t('public_posts_description')}</p>
    </div>
  </div>
  <div class="settings-card">
    {#if notice}<p role="status">{notice} {$t('public_cache_notice')}</p>{/if}
    {#if error}
      <p class="form-error" role="alert">{error}</p>
      <button
        class="secondary-button fit"
        type="button"
        disabled={loading}
        onclick={() => void load(loaded && posts.length > 0)}>{$t('ui_try_again_d8b8392e')}</button
      >
    {:else if !loaded}
      <p role="status">{$t('public_loading')}</p>
    {:else if !posts.length}
      <p>{$t('public_posts_empty')}</p>
    {/if}
    {#if posts.length}
      <ul>
        {#each posts as post (post.id)}
          <li>
            <div class="copy">
              <strong
                >{post.kind === 'reply'
                  ? $t('public_posts_reply_to', { title: post.title })
                  : post.title}</strong
              >
              {#if post.excerpt}<p>{post.excerpt}</p>{/if}
              <small
                >{$t('public_posts_location', { forum: post.forum_name, guild: post.guild_name })} ·
                {formatDateTime(post.published_at)}</small
              >
              {#if post.state === 'hidden'}<small class="hidden">{$t('public_posts_hidden')}</small
                >{/if}
            </div>
            <div class="actions">
              {#if post.url && post.state === 'live'}
                <!-- eslint-disable-next-line svelte/no-navigation-without-resolve -- Public pages are served outside this app. -->
                <a
                  class="secondary-button small-button"
                  href={post.url}
                  target="_blank"
                  rel="noopener"
                  data-sveltekit-reload>{$t('public_view_page')}</a
                >
              {/if}
              <button
                class="danger-text-button small-button"
                type="button"
                disabled={busy}
                aria-label={`${$t('public_posts_withdraw')}: ${post.title}`}
                onclick={() => ask(post)}>{$t('public_posts_withdraw')}</button
              >
            </div>
          </li>
        {/each}
      </ul>
      <div class="actions end">
        {#if cursor}
          <button
            class="secondary-button"
            type="button"
            disabled={loading}
            onclick={() => void load(true)}
            >{loading ? $t('public_loading') : $t('public_load_more')}</button
          >
        {/if}
        <button
          class="danger-button"
          type="button"
          disabled={busy || loading}
          onclick={() => ask('all')}>{$t('public_posts_withdraw_all')}</button
        >
      </div>
    {/if}
  </div>
</section>

{#if asking}
  <ConfirmDialog
    title={$t(asking === 'all' ? 'public_posts_withdraw_all_title' : 'public_posts_withdraw_title')}
    confirmLabel={$t(asking === 'all' ? 'public_posts_withdraw_all' : 'public_posts_withdraw')}
    danger
    {busy}
    error={withdrawError}
    onConfirm={() => void withdraw()}
    onClose={() => (asking = null)}
  >
    <p>
      {$t(
        asking === 'all'
          ? 'public_posts_withdraw_all_body'
          : asking.kind === 'topic'
            ? 'public_posts_withdraw_topic_body'
            : 'public_posts_withdraw_reply_body'
      )}
    </p>
  </ConfirmDialog>
{/if}

<style>
  p {
    margin: 0;
    line-height: 1.5;
  }
  ul {
    display: grid;
    margin: 0;
    padding: 0;
    list-style: none;
  }
  li {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.6rem 1rem;
    border-bottom: 1px solid var(--line-soft);
    padding: 0.85rem 0;
  }
  li:first-child {
    padding-top: 0;
  }
  .copy {
    display: grid;
    flex: 1 1 15rem;
    gap: 0.25rem;
    min-width: 0;
    overflow-wrap: anywhere;
  }
  .copy p {
    display: -webkit-box;
    overflow: hidden;
    color: var(--text-soft);
    font-size: 0.88rem;
    -webkit-box-orient: vertical;
    -webkit-line-clamp: 2;
    line-clamp: 2;
  }
  .copy small {
    color: var(--text-muted);
  }
  .copy .hidden {
    color: var(--text-soft);
    font-weight: var(--weight-semibold);
  }
  .actions {
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem;
  }
  .end {
    justify-content: flex-end;
  }
  .fit {
    justify-self: start;
  }
</style>
