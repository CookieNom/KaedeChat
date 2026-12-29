// @vitest-environment happy-dom
import { expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import VoiceQuickControls from './VoiceQuickControls.svelte';
import { activeVoice } from './active.svelte';
import type { VoiceSession } from './session';
const { invoke, desktop } = vi.hoisted(() => ({ invoke: vi.fn(), desktop: vi.fn(() => true) }));
vi.mock('$lib/platform/native', () => ({ isNativeDesktop: desktop, nativeInvoke: invoke }));

it('keeps the muted web indicator while disconnected and restores controls on rejoin', async () => {
  desktop.mockReturnValue(false);
  const session = {
    connected: true,
    canSpeak: true,
    microphone: false,
    browserSelfMuted: true,
    toggleMicrophone: vi.fn(),
    toggleDeafen: vi.fn()
  };
  activeVoice.session = session as unknown as VoiceSession;
  const target = document.createElement('div');
  const component = mount(VoiceQuickControls, { target });
  try {
    flushSync();
    const [mic, deafen] = target.querySelectorAll<HTMLButtonElement>('.split > button:first-child');
    expect(mic.title).toBe('Unmute microphone');
    flushSync(() => {
      activeVoice.session!.connected = false;
      activeVoice.revision += 1;
    });
    expect(mic.getAttribute('aria-pressed')).toBe('true');
    expect(mic.disabled).toBe(true);
    expect(deafen.disabled).toBe(true);
    mic.click();
    deafen.click();
    expect(session.toggleMicrophone).not.toHaveBeenCalled();
    expect(session.toggleDeafen).not.toHaveBeenCalled();
    flushSync(() => {
      activeVoice.session!.connected = true;
      activeVoice.revision += 1;
    });
    expect(mic.disabled).toBe(false);
    expect(deafen.disabled).toBe(false);
    expect(mic.title).toBe('Unmute microphone');
  } finally {
    await unmount(component);
    activeVoice.session = null;
    desktop.mockReturnValue(true);
  }
});

it('refreshes call controls through connection, permission and push-to-talk changes', async () => {
  // VoiceSession is a class: its fields are not deeply reactive Svelte state.
  class Session {
    connected = false;
    canSpeak = false;
    microphone = false;
    deafened = false;
    pushToTalkRequired = false;
    toggleMicrophone = vi.fn();
    toggleDeafen = vi.fn();
  }
  const session = new Session();
  const target = document.createElement('div');
  document.body.append(target);
  const component = mount(VoiceQuickControls, { target });
  const update = (values: Partial<Session>) =>
    flushSync(() => {
      Object.assign(session, values);
      activeVoice.revision += 1;
    });
  try {
    flushSync();
    const [microphone, deafen] = target.querySelectorAll<HTMLButtonElement>(
      '.split > button:first-child'
    );
    expect(microphone.disabled).toBe(false);
    expect(microphone.title).toBe('Mute microphone');
    expect(target.querySelector('.split.off')).toBeNull();

    flushSync(() => {
      activeVoice.session = session as unknown as VoiceSession;
    });
    update({ connected: true, canSpeak: true });
    expect(microphone.disabled).toBe(false);
    expect(deafen.disabled).toBe(false);
    expect(microphone.title).toBe('Unmute microphone');
    flushSync(() => microphone.click());
    await vi.waitFor(() => expect(microphone.disabled).toBe(false));
    flushSync(() => deafen.click());
    await vi.waitFor(() => expect(deafen.disabled).toBe(false));
    expect(session.toggleMicrophone).toHaveBeenCalledOnce();
    expect(session.toggleDeafen).toHaveBeenCalledOnce();

    update({ microphone: true });
    expect(microphone.title).toBe('Mute microphone');
    expect(microphone.getAttribute('aria-pressed')).toBe('false');
    update({ canSpeak: false, microphone: false });
    expect(microphone.disabled).toBe(true);
    expect(microphone.title).toContain('permission to speak');

    update({ canSpeak: true, pushToTalkRequired: true });
    expect(microphone.disabled).toBe(true);
    expect(microphone.title).toBe('Use push-to-talk in the call controls');
    microphone.click();
    expect(session.toggleMicrophone).toHaveBeenCalledOnce();
    update({ pushToTalkRequired: false });
    expect(microphone.disabled).toBe(false);

    update({ deafened: true });
    expect(deafen.title).toBe('Undeafen');
    update({ connected: false });
    expect(microphone.disabled).toBe(false);
    expect(deafen.disabled).toBe(false);
    expect(target.querySelector('.split.off')).toBeNull();
  } finally {
    await unmount(component);
    target.remove();
    activeVoice.session = null;
  }
});

it('selects microphone and output independently and restores the previous selection on failure', async () => {
  for (const [method, newState] of [
    ['showPopover', 'open'],
    ['hidePopover', 'closed']
  ]) {
    Object.defineProperty(HTMLElement.prototype, method, {
      configurable: true,
      value() {
        this.dispatchEvent(Object.assign(new Event('toggle'), { newState }));
      }
    });
  }
  const target = document.createElement('div');
  document.body.append(target);
  const preferences = {
    input_device: null,
    output_device: { id: 'unplugged', label: 'Disconnected headphones' }
  };
  invoke.mockImplementation(async (command: string) => {
    if (command === 'native_audio_devices')
      return {
        inputs: [{ id: 'mic', label: 'Studio microphone' }],
        outputs: [{ id: 'out', label: 'USB headphones' }]
      };
    if (command === 'native_preferences_get') return { ...preferences };
    if (command === 'native_preferences_set') throw new Error('unavailable');
  });
  const component = mount(VoiceQuickControls, { target });
  try {
    flushSync();
    flushSync(() =>
      target.querySelector<HTMLButtonElement>('[aria-label="Choose microphone"]')!.click()
    );
    await vi.waitFor(() => expect(target.querySelector('input[value="mic"]')).not.toBeNull());
    expect(target.querySelector<HTMLInputElement>('input[value=""]')!.checked).toBe(true);
    flushSync(() => target.querySelector<HTMLInputElement>('input[value="mic"]')!.click());
    await vi.waitFor(() =>
      expect(target.querySelector('[role="alert"]')?.textContent).toContain('previous device')
    );
    expect(target.querySelector<HTMLInputElement>('input[value=""]')!.checked).toBe(true);
    expect(invoke).toHaveBeenCalledWith('native_preferences_set', {
      preferences: { ...preferences, input_device: { id: 'mic', label: 'Studio microphone' } }
    });
    flushSync(() =>
      target.querySelector<HTMLButtonElement>('[aria-label="Choose speakers"]')!.click()
    );
    await vi.waitFor(() => expect(target.querySelector('input[value="out"]')).not.toBeNull());
    expect(target.querySelector<HTMLInputElement>('input[value=""]')!.checked).toBe(true);
    expect(target.querySelector('input[value="mic"]')).toBeNull();
    expect(
      target.querySelector('[aria-label="Choose speakers"]')!.getAttribute('aria-expanded')
    ).toBe('true');
  } finally {
    await unmount(component);
    target.remove();
  }
});

it('lets desktop users pre-mute and pre-deafen without a call and restores that state on remount', async () => {
  let state = { state: 'disconnected', muted: false, deafened: false };
  invoke.mockImplementation(async (command: string, args?: { control: string }) => {
    if (command === 'native_voice_status') return { ...state };
    if (command === 'native_voice_control') {
      switch (args?.control) {
        case 'mute':
          state.muted = true;
          break;
        case 'unmute':
          state.muted = false;
          break;
        case 'deafen':
          state = { ...state, muted: true, deafened: true };
          break;
        case 'undeafen':
          state.deafened = false;
          break;
      }
    }
  });
  const target = document.createElement('div');
  document.body.append(target);
  let component = mount(VoiceQuickControls, { target });
  const click = async (label: string) => {
    const button = target.querySelector<HTMLButtonElement>(`[aria-label="${label}"]`)!;
    expect(button.disabled).toBe(false);
    flushSync(() => {
      button.click();
      button.click();
    });
    await vi.waitFor(() => expect(button.disabled).toBe(false));
  };
  try {
    flushSync();
    await click('Mute microphone');
    expect(state).toEqual({ state: 'disconnected', muted: true, deafened: false });
    expect(target.querySelector('[aria-label="Unmute microphone"]')).not.toBeNull();
    await click('Unmute microphone');
    expect(state.muted).toBe(false);
    await click('Deafen');
    expect(state.muted && state.deafened).toBe(true);
    await unmount(component);
    component = mount(VoiceQuickControls, { target });
    flushSync();
    await vi.waitFor(() => expect(target.querySelector('[aria-label="Undeafen"]')).not.toBeNull());
    await click('Undeafen');
    expect(state).toEqual({ state: 'disconnected', muted: true, deafened: false });
    await click('Deafen');
    await click('Unmute microphone');
    expect(state).toEqual({ state: 'disconnected', muted: false, deafened: false });
  } finally {
    await unmount(component);
    target.remove();
  }
});

it('shows switching feedback and ignores duplicate device changes while a switch is in flight', async () => {
  for (const [method, newState] of [
    ['showPopover', 'open'],
    ['hidePopover', 'closed']
  ]) {
    Object.defineProperty(HTMLElement.prototype, method, {
      configurable: true,
      value() {
        this.dispatchEvent(Object.assign(new Event('toggle'), { newState }));
      }
    });
  }
  let finishSwitch!: () => void;
  invoke.mockReset().mockImplementation(async (command: string) => {
    if (command === 'native_audio_devices') {
      return {
        inputs: [
          { id: 'mic-1', label: 'Desk mic' },
          { id: 'mic-2', label: 'Headset mic' }
        ],
        outputs: []
      };
    }
    if (command === 'native_preferences_get') return { input_device: null, output_device: null };
    if (command === 'native_preferences_set') {
      return new Promise<void>((resolve) => {
        finishSwitch = resolve;
      });
    }
  });
  const target = document.createElement('div');
  document.body.append(target);
  const component = mount(VoiceQuickControls, { target });
  try {
    flushSync();
    flushSync(() =>
      target.querySelector<HTMLButtonElement>('[aria-label="Choose microphone"]')!.click()
    );
    await vi.waitFor(() => expect(target.querySelector('input[value="mic-1"]')).not.toBeNull());

    const first = target.querySelector<HTMLInputElement>('input[value="mic-1"]')!;
    const second = target.querySelector<HTMLInputElement>('input[value="mic-2"]')!;
    flushSync(() => first.click());
    await vi.waitFor(() =>
      expect(target.querySelector('[role="status"]')?.textContent).toBe('Switching audio device…')
    );
    expect(target.querySelector('fieldset')!.disabled).toBe(true);

    // Even a synthetic change event while switching must not issue a concurrent save.
    flushSync(() => second.dispatchEvent(new Event('change', { bubbles: true })));
    expect(invoke.mock.calls.filter(([name]) => name === 'native_preferences_set')).toHaveLength(1);

    finishSwitch();
    await vi.waitFor(() => expect(target.querySelector('fieldset')!.disabled).toBe(false));
    expect(target.querySelector('[role="status"]')).toBeNull();
    expect(first.checked).toBe(true);
  } finally {
    await unmount(component);
    target.remove();
  }
});
