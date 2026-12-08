// @vitest-environment happy-dom
import { expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import NativeDiagnosticsSettings from './NativeDiagnosticsSettings.svelte';

const { diagnostics } = vi.hoisted(() => ({
  diagnostics: {
    status: {
      enabled: false,
      storage_dir: '/home/user/.local/share/kaede-chat/diagnostics',
      total_bytes: 0,
      log_files: 0,
      crash_count: 0,
      session_id: 'session-1',
      unclean_exit_detected: false
    },
    enabled: false,
    hasData: false,
    canExport: false,
    loading: false,
    saving: false,
    exporting: false,
    clearing: false,
    openingFolder: false,
    error: '',
    notice: '',
    refreshStatus: vi.fn(),
    setEnabled: vi.fn(),
    exportPackage: vi.fn(async () => ({
      saved: true,
      filename: 'kaede-diagnostics-20261208-150000Z.zip',
      bytes: 4096
    })),
    openFolder: vi.fn(),
    clearData: vi.fn()
  }
}));

vi.mock('$lib/platform/diagnostics.svelte', () => ({ desktopDiagnostics: diagnostics }));

it('disables package export and clear when diagnostics are off with no recorded files', async () => {
  diagnostics.status = {
    enabled: false,
    storage_dir: '/home/user/.local/share/kaede-chat/diagnostics',
    total_bytes: 0,
    log_files: 0,
    crash_count: 0,
    session_id: 'session-1',
    unclean_exit_detected: false
  };
  diagnostics.enabled = false;
  diagnostics.hasData = false;
  diagnostics.canExport = false;

  const target = document.createElement('div');
  const component = mount(NativeDiagnosticsSettings, { target });
  flushSync();

  const toggle = target.querySelector('input[type="checkbox"]') as HTMLInputElement | null;
  expect(toggle?.checked).toBe(false);

  const exportButton = target.querySelector('button.primary-button') as HTMLButtonElement | null;
  expect(exportButton?.disabled).toBe(true);
  expect(target.querySelector('.diagnostics-hint')).not.toBeNull();
  expect(target.querySelector('.diagnostics-warning')).toBeNull();

  await unmount(component);
});

it('enables package export and shows unclean-exit warning when diagnostics are active', async () => {
  diagnostics.status = {
    enabled: true,
    storage_dir: '/home/user/.local/share/kaede-chat/diagnostics',
    total_bytes: 12_800,
    log_files: 2,
    crash_count: 1,
    session_id: 'session-2',
    unclean_exit_detected: true
  };
  diagnostics.enabled = true;
  diagnostics.hasData = true;
  diagnostics.canExport = true;

  const target = document.createElement('div');
  const component = mount(NativeDiagnosticsSettings, { target });
  flushSync();

  const toggle = target.querySelector('input[type="checkbox"]') as HTMLInputElement | null;
  expect(toggle?.checked).toBe(true);

  const exportButton = target.querySelector('button.primary-button') as HTMLButtonElement | null;
  expect(exportButton?.disabled).toBe(false);
  expect(target.querySelector('.diagnostics-warning')).not.toBeNull();

  exportButton?.click();
  expect(diagnostics.exportPackage).toHaveBeenCalledOnce();

  await unmount(component);
});
