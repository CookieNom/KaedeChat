import type { ClientPreferenceSettings } from './developer-mode.svelte';

export interface AnimatedMediaSettings {
  alwaysPlayGuildIcons: boolean;
  alwaysPlayAvatars: boolean;
}

export function animatedMediaFromSettings(
  settings: ClientPreferenceSettings
): AnimatedMediaSettings {
  return {
    alwaysPlayGuildIcons: settings?.always_play_animated_guild_icons === true,
    alwaysPlayAvatars: settings?.always_play_animated_avatars === true
  };
}

export function spoilerMode(settings: ClientPreferenceSettings) {
  return settings?.show_spoilers === true
    ? 'always'
    : settings?.show_moderated_spoilers === true
      ? 'moderated'
      : 'click';
}
class AnimatedMediaPreferences {
  spoilers = $state('click');
  alwaysPlayGuildIcons = $state(false);
  alwaysPlayAvatars = $state(false);

  apply(settings: ClientPreferenceSettings): void {
    this.spoilers = spoilerMode(settings);
    const next = animatedMediaFromSettings(settings);
    this.alwaysPlayGuildIcons = next.alwaysPlayGuildIcons;
    this.alwaysPlayAvatars = next.alwaysPlayAvatars;
  }

  reset(): void {
    this.spoilers = 'click';
    this.alwaysPlayGuildIcons = false;
    this.alwaysPlayAvatars = false;
  }
}

export const animatedMedia = new AnimatedMediaPreferences();
