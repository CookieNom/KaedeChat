<script lang="ts">
  import { onMount } from 'svelte';
  import { desktopDiagnostics } from '$lib/platform/diagnostics.svelte';
  import { t } from '$lib/ui/locale';

  let actionNotice = $state('');

  onMount(() => {
    void desktopDiagnostics.refreshStatus();
  });

  function formatBytes(bytes: number): string {
    if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  }

  async function toggleDiagnostics(enabled: boolean): Promise<void> {
    actionNotice = '';
    await desktopDiagnostics.setEnabled(enabled);
  }

  async function createPackage(): Promise<void> {
    actionNotice = '';
    const result = await desktopDiagnostics.exportPackage();
    if (result?.saved && result.filename) {
      actionNotice = $t('diagnostics_package_saved', { filename: result.filename });
    }
  }

  async function clearLocalData(): Promise<void> {
    actionNotice = '';
    await desktopDiagnostics.clearData();
    if (!desktopDiagnostics.error) {
      actionNotice = $t('diagnostics_cleared_notice');
    }
  }
</script>

<section id="diagnostics" class="settings-section">
  <div class="settings-section-heading">
    <span class="section-icon" aria-hidden="true">⚙</span>
    <div>
      <h2>{$t('diagnostics_title')}</h2>
      <p>{$t('diagnostics_subtitle')}</p>
    </div>
  </div>

  <div class="settings-card diagnostics-settings">
    <div class="settings-card-row">
      <div class="diagnostics-copy">
        <div class="diagnostics-title-row">
          <strong>{$t('diagnostics_enable_label')}</strong>
          {#if desktopDiagnostics.status}
            <span class="diagnostics-badge" class:active={desktopDiagnostics.enabled}>
              {desktopDiagnostics.enabled
                ? $t('diagnostics_status_recording')
                : $t('diagnostics_status_off')}
            </span>
          {/if}
        </div>
        <p>{$t('diagnostics_enable_description')}</p>
        {#if desktopDiagnostics.status}
          <small class="diagnostics-stats">
            {$t('diagnostics_stats_summary', {
              crashes: desktopDiagnostics.status.crash_count,
              logs: desktopDiagnostics.status.log_files,
              size: formatBytes(desktopDiagnostics.status.total_bytes)
            })}
          </small>
        {/if}
      </div>
      <label class="diagnostics-toggle">
        <input
          type="checkbox"
          checked={desktopDiagnostics.enabled}
          disabled={!desktopDiagnostics.status || desktopDiagnostics.saving}
          onchange={(event) => void toggleDiagnostics(event.currentTarget.checked)}
        />
        <span>
          {desktopDiagnostics.enabled ? $t('ui_on_13001175') : $t('ui_off_ca7981b4')}
        </span>
      </label>
    </div>

    {#if desktopDiagnostics.status?.unclean_exit_detected}
      <p class="diagnostics-warning" role="status">
        {$t('diagnostics_unclean_exit_notice')}
      </p>
    {/if}

    <div class="settings-card-row diagnostics-divider">
      <div class="diagnostics-copy">
        <strong>{$t('diagnostics_package_label')}</strong>
        <p>{$t('diagnostics_package_description')}</p>
        {#if desktopDiagnostics.status && !desktopDiagnostics.canExport}
          <small class="diagnostics-hint">{$t('diagnostics_package_disabled_hint')}</small>
        {/if}
      </div>
      <div class="diagnostics-actions">
        <button
          type="button"
          class="primary-button"
          disabled={!desktopDiagnostics.canExport ||
            desktopDiagnostics.exporting ||
            desktopDiagnostics.clearing}
          onclick={() => void createPackage()}
        >
          {desktopDiagnostics.exporting
            ? $t('diagnostics_creating_package')
            : $t('diagnostics_create_package')}
        </button>
      </div>
    </div>

    <div class="settings-card-row diagnostics-divider">
      <div class="diagnostics-copy">
        <strong>{$t('diagnostics_files_label')}</strong>
        <p>{$t('diagnostics_files_description')}</p>
        {#if desktopDiagnostics.status?.storage_dir}
          <code class="diagnostics-path">{desktopDiagnostics.status.storage_dir}</code>
        {/if}
      </div>
      <div class="diagnostics-actions diagnostics-actions-row">
        <button
          type="button"
          class="secondary-button"
          disabled={desktopDiagnostics.openingFolder}
          onclick={() => void desktopDiagnostics.openFolder()}
        >
          {desktopDiagnostics.openingFolder
            ? $t('diagnostics_opening_folder')
            : $t('diagnostics_open_folder')}
        </button>
        <button
          type="button"
          class="secondary-button"
          disabled={!desktopDiagnostics.hasData ||
            desktopDiagnostics.clearing ||
            desktopDiagnostics.exporting}
          onclick={() => void clearLocalData()}
        >
          {desktopDiagnostics.clearing
            ? $t('diagnostics_clearing_data')
            : $t('diagnostics_clear_data')}
        </button>
      </div>
    </div>

    {#if desktopDiagnostics.error}
      <p class="diagnostics-error" role="alert">{desktopDiagnostics.error}</p>
    {/if}
    {#if actionNotice}
      <p class="diagnostics-notice" role="status">{actionNotice}</p>
    {/if}
  </div>
</section>

<style>
  .diagnostics-settings {
    display: grid;
    gap: 14px;
  }

  .diagnostics-copy {
    display: grid;
    gap: 6px;
    min-width: 0;
  }

  .diagnostics-title-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }

  .diagnostics-badge {
    display: inline-flex;
    align-items: center;
    padding: 2px 9px;
    border-radius: 999px;
    font-size: 0.78rem;
    font-weight: 700;
    background: var(--surface-muted, rgba(128, 128, 128, 0.16));
    color: var(--ink-soft, var(--muted));
  }

  .diagnostics-badge.active {
    background: color-mix(in srgb, var(--success) 16%, transparent);
    color: var(--success);
  }

  .diagnostics-stats,
  .diagnostics-hint {
    color: var(--ink-soft, var(--muted));
  }

  .diagnostics-divider {
    padding-top: 18px;
    border-top: 1px solid var(--line);
  }

  .diagnostics-toggle {
    display: inline-flex;
    align-items: center;
    gap: 10px;
    min-height: 44px;
    font-weight: 700;
    cursor: pointer;
    flex-shrink: 0;
  }

  .diagnostics-toggle input {
    width: 20px;
    height: 20px;
    accent-color: var(--accent);
  }

  .diagnostics-toggle:has(input:disabled) {
    cursor: wait;
    opacity: 0.7;
  }

  .diagnostics-actions {
    display: flex;
    flex-direction: column;
    align-items: flex-end;
    gap: 10px;
    flex-shrink: 0;
  }

  .diagnostics-actions-row {
    flex-direction: row;
    flex-wrap: wrap;
    justify-content: flex-end;
  }

  .diagnostics-path {
    display: block;
    font-size: 0.8rem;
    word-break: break-all;
    color: var(--ink-soft, var(--muted));
  }

  .diagnostics-warning,
  .diagnostics-error,
  .diagnostics-notice {
    margin: 0;
    font-weight: 700;
  }

  .diagnostics-warning {
    padding: 10px 12px;
    border-radius: 10px;
    border: 1px solid color-mix(in srgb, var(--warning, #d97706) 40%, transparent);
    background: color-mix(in srgb, var(--warning, #d97706) 10%, transparent);
    color: var(--warning, #d97706);
  }

  .diagnostics-error {
    color: var(--danger);
  }

  .diagnostics-notice {
    color: var(--success);
  }

  @media (max-width: 720px) {
    .diagnostics-actions,
    .diagnostics-actions-row {
      width: 100%;
      align-items: stretch;
      justify-content: stretch;
    }

    .diagnostics-actions button {
      width: 100%;
    }
  }
</style>
