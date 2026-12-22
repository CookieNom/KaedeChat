// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import AnimatedAssetImage from './AnimatedAssetImage.svelte';
import { animatedMedia, animatedMediaFromSettings } from '$lib/ui/animated-media.svelte';

let component: ReturnType<typeof mount> | undefined;

beforeEach(() => {
  animatedMedia.reset();
});

afterEach(() => {
  if (component) {
    unmount(component);
    component = undefined;
  }
  document.body.innerHTML = '';
  animatedMedia.reset();
});

describe('animated media preferences and playback', () => {
  it('defaults both guild icon and avatar playback to hover-only unless explicitly true', () => {
    expect(animatedMediaFromSettings(undefined)).toEqual({
      alwaysPlayGuildIcons: false,
      alwaysPlayAvatars: false
    });
    expect(
      animatedMediaFromSettings({
        always_play_animated_guild_icons: true,
        always_play_animated_avatars: 'true'
      })
    ).toEqual({
      alwaysPlayGuildIcons: true,
      alwaysPlayAvatars: false
    });
  });

  it('stays paused by default and plays only when hovered or always-play is enabled', () => {
    const state = $state({ hovered: false });
    component = mount(AnimatedAssetImage, {
      target: document.body,
      props: {
        src: '/media/assets/a'.padEnd(79, '0') + '/thumbnail_128?v=2',
        kind: 'guild-icon',
        get hovered() {
          return state.hovered;
        }
      }
    });
    flushSync();

    expect(document.querySelector('img')).toBeNull();
    expect(document.querySelector('canvas')?.getAttribute('data-animated-state')).toBe('paused');

    flushSync(() => {
      state.hovered = true;
    });
    expect(document.querySelector('img')?.getAttribute('data-animated-state')).toBe('playing');
    expect(document.querySelector('canvas')?.classList.contains('animated-asset-hidden')).toBe(
      true
    );

    flushSync(() => {
      state.hovered = false;
    });
    expect(document.querySelector('img')).toBeNull();
    expect(document.querySelector('canvas')?.getAttribute('data-animated-state')).toBe('paused');

    flushSync(() => {
      animatedMedia.apply({ always_play_animated_guild_icons: true });
    });
    expect(document.querySelector('img')?.getAttribute('data-animated-state')).toBe('playing');
  });

  it('keeps member lists paused when chat avatars autoplay', () => {
    animatedMedia.apply({ always_play_animated_avatars: true });
    component = mount(AnimatedAssetImage, {
      target: document.body,
      props: { src: '/avatar.gif', kind: 'member-avatar' }
    });
    flushSync();
    expect(document.querySelector('img')).toBeNull();
    expect(document.querySelector('canvas')?.getAttribute('data-animated-state')).toBe('paused');
  });

  it('keeps guild icon and avatar always-play settings independent', () => {
    animatedMedia.apply({
      always_play_animated_guild_icons: true,
      always_play_animated_avatars: false
    });

    component = mount(AnimatedAssetImage, {
      target: document.body,
      props: {
        src: '/media/assets/b'.padEnd(79, '0') + '/thumbnail_128?v=2',
        kind: 'avatar',
        hovered: false
      }
    });
    flushSync();

    expect(document.querySelector('img')).toBeNull();
    expect(document.querySelector('canvas')?.getAttribute('data-animated-state')).toBe('paused');

    flushSync(() => {
      animatedMedia.apply({
        always_play_animated_guild_icons: false,
        always_play_animated_avatars: true
      });
    });
    expect(document.querySelector('img')?.getAttribute('data-animated-state')).toBe('playing');
  });
});
