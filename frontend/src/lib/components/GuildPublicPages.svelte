<script lang="ts">
  import { onMount } from 'svelte';
  import { userErrorMessage } from '$lib/api/client';
  import {
    fetchPublicPages,
    isStalePublicPages,
    profileChanged,
    profileOf,
    publicReason,
    rebaseProfile,
    savePublicPages,
    type PublicPages,
    type PublicProfile
  } from '$lib/chat/public-pages';
  import { activeLocale, languages, t } from '$lib/ui/locale';
  import ConfirmDialog from './ConfirmDialog.svelte';
  import Icon from './Icon.svelte';
  import PublicForumSetting from './PublicForumSetting.svelte';

  let {
    guildRef,
    iconUrl = '',
    invites = [],
    disabled = false
  }: {
    guildRef: string;
    iconUrl?: string;
    /** Reusable invites that could be offered to anyone. */
    invites?: { code: string; expires_at: string | null }[];
    disabled?: boolean;
  } = $props();

  const LANGUAGES = [
    'en',
    'ja',
    'ar',
    'de',
    'es',
    'fr',
    'hi',
    'id',
    'it',
    'ko',
    'nl',
    'pl',
    'pt',
    'ru',
    'th',
    'tr',
    'uk',
    'vi',
    'zh'
  ];

  let pages = $state.raw<PublicPages | null>(null);
  let draft = $state<PublicProfile | null>(null);
  let tagText = $state('');
  let loading = $state(true);
  let busy = $state(false);
  let error = $state('');
  let notice = $state('');
  let previewing = $state(false);
  let unpublishing = $state(false);

  const dirty = $derived(Boolean(draft && pages && profileChanged(draft, pages)));
  const locked = $derived(busy || disabled || !pages?.available);
  const nameMissing = $derived(Boolean(draft && !draft.name.trim()));
  const tagsInvalid = $derived(
    Boolean(draft && (draft.tags.length > 10 || draft.tags.some((tag) => [...tag].length > 30)))
  );
  const problem = $derived(
    nameMissing ? $t('public_name_required') : tagsInvalid ? $t('public_tags_limit') : ''
  );
  const live = $derived(
    Boolean(
      pages?.available && pages.published && !pages.needs_owner_confirmation && !pages.suspended
    )
  );
  const languageOptions = $derived(
    [...new Set([...languages.map((item) => item.code), ...LANGUAGES, draft?.language ?? 'en'])]
      .filter(Boolean)
      .map((code) => ({ code, name: languageName(code) }))
      .sort((left, right) => left.name.localeCompare(right.name, $activeLocale))
  );
  const inviteOptions = $derived(
    draft?.join_invite_code && !invites.some((item) => item.code === draft?.join_invite_code)
      ? [{ code: draft.join_invite_code, expires_at: null }, ...invites]
      : invites
  );

  function languageName(code: string): string {
    try {
      return new Intl.DisplayNames([$activeLocale], { type: 'language' }).of(code) ?? code;
    } catch {
      return code;
    }
  }

  function categoryName(category: string): string {
    const key = `public_category_${category.replaceAll('-', '_')}`;
    const label = $t(key);
    return label === key ? category.replaceAll(/[-_]/g, ' ') : label;
  }

  function editTags(value: string) {
    tagText = value;
    if (!draft) return;
    draft.tags = [
      ...new Set(
        value
          .split(/[,、]/)
          .map((tag) => tag.trim())
          .filter(Boolean)
      )
    ];
  }

  function setDraft(next: PublicProfile) {
    if (!draft || draft.tags.join() !== next.tags.join()) tagText = next.tags.join(', ');
    draft = next;
  }

  function update(next: PublicPages) {
    const kept = draft && pages && dirty ? rebaseProfile(draft, pages, next) : profileOf(next);
    pages = next;
    setDraft(kept);
  }

  async function load() {
    loading = true;
    error = '';
    try {
      update(await fetchPublicPages(guildRef));
    } catch (caught) {
      error = userErrorMessage(caught, $t('public_settings_load_failed'));
    } finally {
      loading = false;
    }
  }
  onMount(() => void load());

  async function submit(published: boolean, profile: PublicProfile): Promise<string> {
    if (busy || !pages) return '';
    busy = true;
    error = '';
    notice = '';
    try {
      const saved = await savePublicPages(guildRef, pages.version, published, profile);
      if (profile !== draft) update(saved);
      else {
        pages = saved;
        setDraft(profileOf(saved));
        tagText = saved.tags.join(', ');
      }
      unpublishing = false;
      return '';
    } catch (caught) {
      if (!isStalePublicPages(caught))
        return (error = userErrorMessage(caught, $t('public_settings_save_failed')));
      unpublishing = false;
      await fetchPublicPages(guildRef).then(update, () => undefined);
      return (error = $t('public_settings_stale'));
    } finally {
      busy = false;
    }
  }

  async function publish() {
    if (!draft || locked || problem) return;
    if (!(await submit(true, draft))) notice = $t('public_guild_published');
  }

  async function unpublish() {
    // Leave unsaved edits out of this. They stay in the form.
    if (pages && !(await submit(false, profileOf(pages))))
      notice = $t('public_removed_cache_notice');
  }

  export function hasChanges() {
    return dirty;
  }
  export function isBusy() {
    return busy;
  }
  export function invalidReason() {
    if (!dirty) return '';
    // A plain save would also bring the pages back. A new owner has to choose that.
    return problem || (pages?.needs_owner_confirmation ? $t('public_owner_confirmation') : '');
  }
  export function discard() {
    if (!pages) return;
    draft = profileOf(pages);
    tagText = pages.tags.join(', ');
    error = '';
  }
  export async function save(): Promise<string> {
    return draft && pages ? submit(pages.published, draft) : '';
  }
</script>

<section id="public-pages" class="settings-section" inert={disabled}>
  <div class="settings-section-heading">
    <span class="section-icon"><Icon name="globe" /></span>
    <div>
      <h2>{$t('public_pages')}</h2>
      <p>{$t('public_pages_description')}</p>
    </div>
  </div>

  {#if !pages || !draft}
    <div class="settings-card">
      {#if loading}<p role="status">{$t('public_loading')}</p>
      {:else}
        <p class="form-error" role="alert">{error}</p>
        <button class="secondary-button retry" type="button" onclick={() => void load()}
          >{$t('ui_try_again_d8b8392e')}</button
        >
      {/if}
    </div>
  {:else}
    <div class="settings-card">
      <div class="status">
        <div>
          <strong>
            {pages.suspended
              ? $t('public_guild_suspended')
              : live
                ? $t('public_guild_live')
                : $t('public_guild_private')}
          </strong>
          <p>
            {#if pages.suspended}
              {$t('public_suspended_reason', {
                reason: pages.suspend_reason || $t('public_no_reason')
              })}
            {:else if !pages.available}
              {publicReason(pages.unavailable_reason) || $t('public_reason_other')}
            {:else if pages.needs_owner_confirmation}
              {$t('public_owner_confirmation')}
            {:else if live}
              {$t('public_guild_live_help')}
            {:else}
              {$t('public_guild_private_help')}
            {/if}
          </p>
        </div>
        <div class="actions">
          {#if live && pages.public_url}
            <!-- eslint-disable-next-line svelte/no-navigation-without-resolve -- Public pages are served outside this app. -->
            <a
              class="secondary-button"
              href={pages.public_url}
              target="_blank"
              rel="noopener"
              data-sveltekit-reload>{$t('public_view_page')}</a
            >
          {/if}
          {#if !pages.published || pages.needs_owner_confirmation}
            <button
              class="primary-button"
              type="button"
              disabled={locked || Boolean(problem) || pages.suspended}
              title={problem || undefined}
              onclick={() => void publish()}
              >{busy
                ? $t('public_working')
                : dirty
                  ? $t('public_save_and_publish')
                  : $t('public_publish')}</button
            >
          {/if}
          {#if pages.published}
            <button
              class="secondary-button"
              type="button"
              disabled={busy || disabled}
              onclick={() => {
                error = '';
                unpublishing = true;
              }}>{$t('public_unpublish')}</button
            >
          {/if}
        </div>
      </div>
      {#if error && !unpublishing}<p class="form-error" role="alert">{error}</p>
      {:else if notice}<p role="status">{notice}</p>{/if}
    </div>

    <div class="settings-card settings-form">
      <label class="form-field">
        <span>{$t('public_name')}</span>
        <input bind:value={draft.name} maxlength="100" required disabled={locked} />
        {#if nameMissing}<small class="form-error">{$t('public_name_required')}</small>{/if}
      </label>
      <label class="form-field">
        <span class="field-count"
          >{$t('ui_description_526e0087')} <small>{draft.description.length}/500</small></span
        >
        <textarea bind:value={draft.description} maxlength="500" rows="3" disabled={locked}
        ></textarea>
      </label>
      <label class="form-field">
        <span>{$t('public_rules')}</span>
        <textarea bind:value={draft.rules} maxlength="4000" rows="4" disabled={locked}></textarea>
      </label>
      <div class="columns">
        <label class="form-field">
          <span>{$t('public_category')}</span>
          <select bind:value={draft.category} disabled={locked}>
            {#each [...new Set( [...pages.categories, draft.category] )].filter(Boolean) as category (category)}
              <option value={category}>{categoryName(category)}</option>
            {/each}
          </select>
        </label>
        <label class="form-field">
          <span>{$t('public_language')}</span>
          <select bind:value={draft.language} disabled={locked}>
            {#each languageOptions as option (option.code)}
              <option value={option.code}>{option.name}</option>
            {/each}
          </select>
        </label>
      </div>
      <label class="form-field">
        <span>{$t('public_tags')}</span>
        <input
          value={tagText}
          maxlength="400"
          aria-invalid={tagsInvalid}
          disabled={locked}
          oninput={(event) => editTags(event.currentTarget.value)}
        />
        {#if tagsInvalid}<small class="form-error">{$t('public_tags_limit')}</small>
        {:else}<small>{$t('public_tags_help')}</small>{/if}
      </label>
      <label class="form-field">
        <span>{$t('public_join')}</span>
        <select
          value={draft.join_invite_code ?? ''}
          disabled={locked || !inviteOptions.length}
          onchange={(event) => {
            if (draft) draft.join_invite_code = event.currentTarget.value || null;
          }}
        >
          <option value="">{$t('public_join_none')}</option>
          {#each inviteOptions as invite (invite.code)}
            <option value={invite.code}
              >{invite.expires_at
                ? $t('public_join_invite_expires', {
                    code: invite.code,
                    date: new Date(invite.expires_at).toLocaleDateString($activeLocale)
                  })
                : $t('public_join_invite', { code: invite.code })}</option
            >
          {/each}
        </select>
        <small>{inviteOptions.length ? $t('public_join_help') : $t('public_join_no_invites')}</small
        >
      </label>
      <div class="toggle-list">
        <label class="toggle-row">
          <span
            ><strong>{$t('public_artwork')}</strong><small>{$t('public_artwork_help')}</small></span
          >
          <input type="checkbox" bind:checked={draft.show_artwork} disabled={locked} />
        </label>
        <label class="toggle-row">
          <span
            ><strong>{$t('public_listed')}</strong><small
              >{$t('public_listed_help', {
                minimum: pages.discover_minimum,
                count: pages.live_topics
              })}</small
            ></span
          >
          <input type="checkbox" bind:checked={draft.listed} disabled={locked} />
        </label>
        <label class="toggle-row">
          <span
            ><strong>{$t('public_indexable')}</strong><small
              >{draft.listed
                ? $t('public_indexable_help')
                : $t('public_indexable_needs_listing')}</small
            ></span
          >
          <input
            type="checkbox"
            bind:checked={draft.indexable}
            disabled={locked || (!draft.listed && !draft.indexable)}
          />
        </label>
        {#if pages.shopping_available || draft.allow_shopping_links}
          <label class="toggle-row">
            <span
              ><strong>{$t('public_allow_shopping')}</strong><small
                >{$t('public_allow_shopping_help')}</small
              ></span
            >
            <input
              type="checkbox"
              bind:checked={draft.allow_shopping_links}
              disabled={locked || (!pages.shopping_available && !draft.allow_shopping_links)}
            />
          </label>
        {/if}
      </div>
      <button
        class="secondary-button preview-toggle"
        type="button"
        aria-expanded={previewing}
        aria-controls="public-preview"
        onclick={() => (previewing = !previewing)}
      >
        <Icon name={previewing ? 'eye-off' : 'eye'} size={17} />
        {previewing ? $t('public_preview_hide') : $t('public_preview_show')}
      </button>
      {#if previewing}
        <article id="public-preview" class="preview" aria-label={$t('public_preview')}>
          <header>
            {#if draft.show_artwork && iconUrl}<img src={iconUrl} alt="" />{/if}
            <div>
              <h3>{draft.name.trim() || $t('public_name')}</h3>
              <small>{categoryName(draft.category)} · {languageName(draft.language)}</small>
            </div>
            {#if draft.join_invite_code}<span class="join">{$t('public_join_community')}</span>{/if}
          </header>
          {#if draft.description.trim()}<p>{draft.description}</p>{/if}
          {#if draft.tags.length}
            <ul class="tags">
              {#each draft.tags as tag (tag)}<li>{tag}</li>{/each}
            </ul>
          {/if}
          {#if draft.rules.trim()}
            <h4>{$t('public_rules')}</h4>
            <p>{draft.rules}</p>
          {/if}
          <h4>{$t('public_forums')}</h4>
          {#each pages.forums.filter((forum) => forum.public && forum.listed && !forum.suspended) as forum (forum.channel_ref)}
            <p class="forum"><Icon name="forum" size={16} />{forum.name}</p>
          {:else}
            <p>{$t('public_preview_no_forums')}</p>
          {/each}
        </article>
      {/if}
    </div>

    <div class="settings-card">
      <div>
        <strong>{$t('public_forums')}</strong>
        <p class="field-hint">{$t('public_forums_help')}</p>
      </div>
      {#each pages.forums as forum (forum.channel_ref)}
        <div class="forum-setting">
          <PublicForumSetting
            {guildRef}
            {pages}
            {forum}
            disabled={busy || disabled}
            onUpdate={update}
          />
        </div>
      {:else}
        <p class="field-hint">{$t('public_forums_empty')}</p>
      {/each}
    </div>
  {/if}
</section>

{#if unpublishing}
  <ConfirmDialog
    title={$t('public_unpublish_title')}
    confirmLabel={$t('public_unpublish')}
    danger
    {busy}
    {error}
    onConfirm={() => void unpublish()}
    onClose={() => (unpublishing = false)}
  >
    <p>{$t('public_unpublish_body')}</p>
  </ConfirmDialog>
{/if}

<style>
  .status {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.8rem 1rem;
  }
  .status > div:first-child {
    flex: 1 1 16rem;
    min-width: 0;
  }
  p {
    margin: 0;
    line-height: 1.5;
    overflow-wrap: anywhere;
  }
  .status p {
    color: var(--text-muted);
    font-size: 0.85rem;
  }
  .actions {
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem;
  }
  .columns {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 13rem), 1fr));
    gap: 1rem;
  }
  .retry,
  .preview-toggle {
    justify-self: start;
  }
  .preview {
    display: grid;
    gap: 0.75rem;
    min-width: 0;
    border: 1px dashed var(--line-strong);
    border-radius: var(--radius-md);
    padding: 1rem;
    background: var(--surface-subtle);
  }
  .preview header {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.75rem;
  }
  .preview header > div {
    flex: 1 1 10rem;
    min-width: 0;
  }
  .preview img {
    width: 52px;
    height: 52px;
    border-radius: 14px;
    object-fit: cover;
  }
  .preview h3,
  .preview h4 {
    margin: 0;
    overflow-wrap: anywhere;
  }
  .preview small {
    color: var(--text-muted);
  }
  .preview p {
    color: var(--text-soft);
    white-space: pre-line;
  }
  .join {
    border: 1px solid var(--line-strong);
    border-radius: var(--radius-md);
    padding: 0.45rem 0.8rem;
    color: var(--text-muted);
    font-size: 0.85rem;
  }
  .tags {
    display: flex;
    flex-wrap: wrap;
    gap: 0.4rem;
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .tags li {
    border-radius: 999px;
    padding: 0.2rem 0.65rem;
    background: var(--surface-hover);
    font-size: 0.8rem;
  }
  .forum {
    display: flex;
    align-items: center;
    gap: 0.45rem;
  }
  .forum-setting {
    border-top: 1px solid var(--line-soft);
    padding-top: 1rem;
  }
</style>
