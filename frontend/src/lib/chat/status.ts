import { readable } from 'svelte/store';
import type { UserSummary } from './types';

export const statusClock = readable(Date.now(), (set) => {
  const update = () => set(Date.now());
  update();
  const timer = setInterval(update, 5000);
  return () => clearInterval(timer);
});

export function statusText(user: UserSummary | null, now: number) {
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
