<script lang="ts">
  import BioText from '$lib/components/BioText.svelte';
  import ContentReportDialog from '$lib/components/ContentReportDialog.svelte';
  let reporting = $state(false);
  let submitted = $state(false);
  import Icon from '$lib/components/Icon.svelte';
  import { t, activeLocale } from '$lib/ui/locale';

  import { api, userErrorMessage } from '$lib/api/client';
  import { resolve } from '$app/paths';
  import { onMount } from 'svelte';

  interface Report {
    id: string;
    target_type: string;
    target_ref: string;
    subject_handle?: string;
    category: string;
    description: string | null;
    status: string;
    created_at: string;
    has_message: boolean;
    delivery?: 'local_only' | 'forwarded';
  }

  interface Preview {
    content: string;
    images?: string[];
  }

  let reports = $state<Report[]>([]);
  let previews = $state<Record<string, Promise<Preview> | undefined>>({});

  function loadMessage(id: string) {
    previews[id] = api<Preview>(`/reports/@me/${id}/message`);
  }

  let loaded = $state(false);
  let error = $state('');

  onMount(loadReports);
  function loadReports() {
    error = '';
    loaded = false;
    previews = {};
    void api<Report[]>('/reports/@me')
      .then((value) => (reports = value))
      .catch(
        (caught) =>
          (error = userErrorMessage(caught, $t('ui_could_not_load_your_reports_37a1a5b1')))
      )
      .finally(() => (loaded = true));
  }
</script>

<svelte:head><title>{$t('ui_my_reports_kaede_chat_aee2e173')}</title></svelte:head>
<main>
  <a href={resolve('settings')}
    ><Icon name="arrow-left" size={16} />{$t('ui_back_to_settings_dc9c6093')}</a
  >
  <header>
    <div class="symbol"><Icon name="shield" size={26} /></div>
    <div>
      <span>{$t('ui_trust_safety_5b9c374d')}</span>
      <h1>{$t('ui_my_reports_cc6e3f45')}</h1>
    </div>
  </header>
  <p class="intro">{$t('ui_reports_go_to_your_instance_s_trust_safety_te_d7a4025e')}</p>
  <button
    class="secondary-button report-other"
    disabled={!loaded || reporting}
    onclick={() => {
      submitted = false;
      reporting = true;
    }}>{$t('report_other')}</button
  >
  {#if submitted}<p role="status">{$t('report_submitted')}</p>{/if}
  {#if reporting}
    <ContentReportDialog
      title={$t('report_other')}
      onClose={(success) => {
        reporting = false;
        submitted = success;
        if (success) loadReports();
      }}
    />
  {/if}
  {#if error}
    <div class="notice" role="alert">{error}</div>
  {:else if !loaded}
    <p>{$t('ui_loading_reports_4ef739f5')}</p>
  {:else if reports.length === 0}
    <section class="empty">
      <Icon name="inbox" size={32} />
      <h2>{$t('ui_no_reports_c42bbbd2')}</h2>
      <p>{$t('ui_reports_you_submit_from_a_message_or_attachme_fe341f57')}</p>
    </section>
  {:else}
    <div class="reports">
      {#each reports as report (report.id)}
        {@const preview = previews[report.id]}
        {@const subject =
          report.subject_handle ?? (report.target_type === 'user' ? report.target_ref : null)}
        <article>
          <div class="body">
            <div class="title">
              <h2>{$t('reports_' + report.category)}</h2>
              <span
                class="status"
                class:resolved={report.status === 'action_taken'}
                class:review={['in_review', 'triaged', 'awaiting_remote'].includes(report.status)}
              >
                {$t('reports_' + report.status)}
              </span>
            </div>
            {#if subject}
              <p class="subject">
                {$t('ui_reported_user_b4f2b206')} <bdi>{subject}</bdi>
              </p>
            {/if}
            <div class="meta">
              <span title={report.target_ref}>{$t('reports_' + report.target_type)}</span>
              <time datetime={report.created_at}>
                {$t('ui_submitted_value0_58189b6e', {
                  value0: new Date(report.created_at).toLocaleString($activeLocale, {
                    dateStyle: 'medium',
                    timeStyle: 'short'
                  })
                })}
              </time>
            </div>
            {#if report.delivery === 'local_only'}
              <p class="delivery">{$t('report_local_review')}</p>
            {/if}
            {#if report.description}
              <div class="note">
                <strong>{$t('reports_your_note')}</strong>
                <p dir="auto">{report.description}</p>
              </div>
            {/if}
          </div>
          {#if report.has_message}
            <button
              class="toggle"
              aria-expanded={!!preview}
              onclick={() => {
                if (preview) delete previews[report.id];
                else loadMessage(report.id);
              }}
            >
              <Icon name="message" size={17} />
              <span>{$t(preview ? 'reports_hide_message' : 'reports_show_message')}</span>
              <Icon name={preview ? 'chevron-down' : 'chevron-right'} size={17} />
            </button>
            {#if preview}
              <div class="preview">
                {#await preview}
                  {$t('ui_loading_ba3bbbe1')}
                {:then message}
                  {#if message.content}
                    <blockquote dir="auto"><BioText value={message.content} /></blockquote>
                  {/if}
                  {#each message.images ?? [] as url, index (index)}
                    <img
                      src={url}
                      alt={$t('reports_image')}
                      referrerpolicy="no-referrer"
                      onerror={(event) => {
                        event.currentTarget.setAttribute('alt', $t('reports_image_error'));
                      }}
                    />
                  {/each}
                {:catch}
                  <span role="alert">{$t('reports_message_error')}</span>
                  <button class="secondary-button" onclick={() => loadMessage(report.id)}
                    >{$t('ui_retry_942087cc')}</button
                  >
                {/await}
              </div>
            {/if}
          {/if}
        </article>
      {/each}
    </div>
  {/if}
</main>

<style>
  :global(body) {
    overflow: auto;
  }
  main {
    box-sizing: border-box;
    width: min(800px, 100%);
    min-height: 100dvh;
    margin: auto;
    padding: clamp(1rem, 4vw, 2.5rem);
    color: var(--text);
    overflow-wrap: anywhere;
  }
  a,
  header,
  .title,
  .meta,
  .status,
  .toggle,
  .symbol {
    display: flex;
    align-items: center;
    gap: 0.75rem;
  }
  a {
    width: fit-content;
    min-height: 44px;
    gap: 0.45rem;
    color: var(--text-soft);
    font-size: 0.875rem;
    text-decoration: none;
  }
  a:hover {
    color: var(--accent);
    text-decoration: underline;
  }
  header {
    margin-top: 1rem;
  }
  .symbol {
    background: var(--accent-soft);
    color: var(--accent-text);
    border-radius: 16px;
    width: 52px;
    height: 52px;
    justify-content: center;
  }
  header span {
    color: var(--accent);
    font-size: 0.72rem;
    font-weight: 800;
    letter-spacing: 0.09em;
    text-transform: uppercase;
  }
  h1,
  h2,
  p,
  blockquote {
    margin: 0;
  }
  h1 {
    font: 750 clamp(1.65rem, 5vw, 2rem)/1.15 var(--font-display);
  }
  h2 {
    font-size: 1.08rem;
    line-height: 1.35;
  }
  p,
  blockquote {
    line-height: 1.55;
    white-space: pre-wrap;
  }
  .intro,
  .delivery,
  .empty p,
  .note {
    color: var(--text-soft);
    font-size: 0.91rem;
  }
  .intro {
    margin: 0.9rem 0 1.65rem;
  }
  .report-other,
  [role='status'] {
    margin-bottom: 1rem;
  }
  .delivery {
    margin-top: 0.6rem;
  }
  .preview .secondary-button {
    display: flex;
    margin-top: 0.75rem;
  }
  .reports {
    display: grid;
    gap: 1rem;
  }
  article,
  .empty,
  .notice {
    border: 1px solid var(--line-soft);
    border-radius: 16px;
    background: var(--surface);
    box-shadow: var(--shadow-sm);
    overflow: hidden;
  }
  .body,
  .notice {
    padding: 1.2rem;
  }
  .empty {
    text-align: center;
    padding: 2.5rem 1rem;
    color: var(--text-muted);
  }
  .empty h2 {
    color: var(--text);
    margin: 0.7rem 0 0.4rem;
  }
  .title,
  .meta {
    flex-wrap: wrap;
    row-gap: 0.4rem;
  }
  .title {
    justify-content: space-between;
  }
  .status {
    gap: 0.4rem;
    border-radius: 99px;
    padding: 0.32rem 0.7rem;
    font-size: 0.78rem;
    font-weight: 650;
    color: var(--text-soft);
    background: var(--surface-hover);
  }
  .status:before {
    content: '';
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: currentColor;
  }
  .review {
    color: var(--purple);
    background: var(--purple-soft);
  }
  .resolved {
    color: var(--pine);
    background: var(--pine-soft);
  }
  .subject {
    margin-top: 0.5rem;
    color: var(--text-soft);
    font-size: 0.91rem;
  }
  .subject bdi {
    color: var(--text);
    font-weight: 600;
  }
  .meta {
    gap: 0.35rem;
    color: var(--text-muted);
    font-size: 0.81rem;
    margin-top: 0.4rem;
  }
  @media (min-width: 480px) {
    .meta span:after {
      content: '·';
      margin-left: 0.35rem;
    }
  }
  @media (max-width: 479px) {
    .meta {
      flex-direction: column;
      align-items: flex-start;
    }
  }
  .note {
    margin-top: 1rem;
  }
  .note strong {
    font-size: 0.8rem;
  }
  .note p {
    margin-top: 0.2rem;
  }
  .toggle {
    cursor: pointer;
    color: var(--accent-text);
    background: var(--surface-subtle);
    font: inherit;
    font-size: 0.875rem;
    font-weight: 600;
    border: 0;
    padding: 0.85rem 1.2rem;
    min-height: 46px;
    width: 100%;
    border-top: 1px solid var(--line-soft);
    text-align: left;
  }
  .toggle span {
    flex: 1;
  }
  .toggle:hover {
    background: var(--surface-hover);
  }
  .toggle:focus-visible {
    outline: 2px solid var(--focus);
    outline-offset: -3px;
  }
  .preview {
    padding: 0.5rem 1.2rem 1.2rem;
    background: var(--surface-subtle);
  }
  blockquote :global(img) {
    display: inline-block;
  }
  .preview > img {
    display: block;
    max-width: 100%;
    max-height: min(60vh, 32rem);
    object-fit: contain;
    border-radius: 0.5rem;
  }
  .preview > * + img {
    margin-top: 0.75rem;
  }
  blockquote {
    border-inline-start: 3px solid var(--line);
    padding-inline-start: 1rem;
  }
  .notice,
  [role='alert'] {
    color: var(--danger);
  }
</style>
