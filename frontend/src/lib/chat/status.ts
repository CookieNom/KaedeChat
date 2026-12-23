import { readable } from 'svelte/store';
import type { UserSummary } from './types';

export const MAX_STATUS_DURATION_MINUTES = 10_080;

export const statusClock = readable(Date.now(), (set) => {
  const update = () => set(Date.now());
  update();
  const timer = setInterval(update, 5000);
  return () => clearInterval(timer);
});

export function minutesUntilEndOfToday(nowMs = Date.now()): number {
  const now = new Date(nowMs);
  const midnight = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1, 0, 0, 0, 0);
  return Math.max(
    1,
    Math.min(MAX_STATUS_DURATION_MINUTES, Math.ceil((midnight.getTime() - nowMs) / 60_000))
  );
}

export function statusText(user: UserSummary | null, now: number, presence?: string) {
  if (presence === 'offline' || presence === 'invisible') return '';
  if (user?.custom_status_expires_at && Date.parse(user.custom_status_expires_at) <= now) return '';
  return user?.custom_status?.trim() ?? '';
}

// Keep the emoji in the public text so older clients and federated peers render it too.
export function splitStatus(value: string) {
  const first = value.split(' ', 1)[0];
  const emoji =
    /[\p{Extended_Pictographic}\p{Regional_Indicator}\u20e3]/u.test(first) &&
    [...new Intl.Segmenter().segment(first)].length === 1
      ? first
      : '';
  return { emoji, text: emoji ? value.slice(first.length + 1) : value };
}
