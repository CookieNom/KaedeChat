import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

class MemoryStorage {
  #values = new Map<string, string>();

  getItem(key: string): string | null {
    return this.#values.get(key) ?? null;
  }

  setItem(key: string, value: string): void {
    this.#values.set(key, value);
  }

  clear(): void {
    this.#values.clear();
  }
}

describe('desktop lifecycle', () => {
  const storage = new MemoryStorage();

  beforeEach(() => {
    vi.resetModules();
    storage.clear();
    vi.stubGlobal('localStorage', storage);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('initial update check and allowed-Windows taskbar offer', async () => {
    const invoke = vi.fn(async (command: string) => {
      if (command === 'native_update_check') {
        return {
          current_version: '0.1.10',
          supported: true,
          support_message: null,
          available: true,
          version: '0.1.11',
          notes: 'A new release',
          published_at: null
        };
      }
      if (command === 'native_platform_info') return { os: 'windows' };
      if (command === 'native_taskbar_pin_status') {
        return { supported: true, allowed: true, pinned: false };
      }
      if (command === 'native_autostart_status') return { enabled: false };
      throw new Error(`Unexpected command: ${command}`);
    });
    vi.stubGlobal('window', { __TAURI__: { core: { invoke } } });
    const { desktopLifecycle } = await import('./desktop-lifecycle.svelte');

    await desktopLifecycle.initialize();

    expect(desktopLifecycle.update).toMatchObject({ available: true, version: '0.1.11' });
    expect(desktopLifecycle.autostart).toEqual({ enabled: false });
    expect(desktopLifecycle.showTaskbarPrompt).toBe(true);
    desktopLifecycle.dismissUpdate();
    expect(storage.getItem('kaede.native.update-dismissed-version')).toBe('0.1.11');
  });

  it('keeps background polling failures quiet but reports a manual failure', async () => {
    const invoke = vi.fn().mockRejectedValue(new Error('offline'));
    vi.stubGlobal('window', { __TAURI__: { core: { invoke } } });
    const { desktopLifecycle } = await import('./desktop-lifecycle.svelte');

    await desktopLifecycle.checkForUpdates(false);
    expect(desktopLifecycle.updateError).toBe('');

    await desktopLifecycle.checkForUpdates(true);
    expect(desktopLifecycle.updateError).toBe('offline');
  });

  it.each([null, '0.1.12'])(
    'replaces a stale install offer with the current version %s',
    async (version) => {
      const offered = {
        current_version: '0.1.10',
        supported: true,
        support_message: null,
        available: true,
        version: '0.1.11',
        notes: null,
        published_at: null
      };
      const checked = { ...offered, available: version !== null, version };
      const install = Promise.withResolvers<typeof checked>();
      const invoke = vi.fn().mockResolvedValueOnce(offered).mockReturnValueOnce(install.promise);
      vi.stubGlobal('window', { __TAURI__: { core: { invoke } } });
      const { desktopLifecycle } = await import('./desktop-lifecycle.svelte');
      await desktopLifecycle.installUpdate();
      await desktopLifecycle.checkForUpdates();
      const pending = desktopLifecycle.installUpdate();
      await desktopLifecycle.installUpdate();
      await desktopLifecycle.checkForUpdates();
      expect(invoke).toHaveBeenCalledTimes(2);
      expect(invoke).toHaveBeenLastCalledWith('native_update_install', {
        expectedVersion: offered.version
      });
      expect(desktopLifecycle.installing).toBe(true);
      install.resolve(checked);
      await pending;
      expect(desktopLifecycle.update).toEqual(checked);
      expect(desktopLifecycle.installing).toBe(false);
    }
  );

  it('keeps the offer available for retry after a failed install', async () => {
    const offered = { current_version: '0.1.10', available: true, version: '0.1.11' };
    const recheck = Promise.withResolvers<typeof offered>();
    const invoke = vi
      .fn()
      .mockResolvedValueOnce(offered)
      .mockReturnValueOnce(recheck.promise)
      .mockRejectedValue(new Error('Download timed out'));
    vi.stubGlobal('window', { __TAURI__: { core: { invoke } } });
    const { desktopLifecycle } = await import('./desktop-lifecycle.svelte');
    await desktopLifecycle.checkForUpdates();
    const pending = desktopLifecycle.checkForUpdates();
    await desktopLifecycle.installUpdate();
    expect(invoke).toHaveBeenCalledTimes(2);
    recheck.resolve(offered);
    await pending;
    await desktopLifecycle.installUpdate();
    expect(desktopLifecycle.installing).toBe(false);
    expect(desktopLifecycle.updateError).toBe('Download timed out');
    expect(desktopLifecycle.update?.version).toBe(offered.version);
    await desktopLifecycle.installUpdate();
    expect(invoke).toHaveBeenCalledTimes(4);
  });

  it('uses the native operating-system setting for launch at sign-in', async () => {
    const invoke = vi.fn(async (command: string, args?: unknown) => {
      if (command === 'native_autostart_status') return { enabled: false };
      if (command === 'native_autostart_set') {
        expect(args).toEqual({ enabled: true });
        return { enabled: true };
      }
      throw new Error(`Unexpected command: ${command}`);
    });
    vi.stubGlobal('window', { __TAURI__: { core: { invoke } } });
    const { desktopLifecycle } = await import('./desktop-lifecycle.svelte');

    await desktopLifecycle.refreshAutostartStatus();
    expect(desktopLifecycle.autostart).toEqual({ enabled: false });

    await desktopLifecycle.setAutostart(true);
    expect(desktopLifecycle.autostart).toEqual({ enabled: true });
  });
});
