// @vitest-environment happy-dom
import { afterEach, expect, it } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { applyLocale } from '$lib/ui/locale';
import StatusField from './StatusField.svelte';

afterEach(() => {
  document.body.replaceChildren();
  applyLocale('en');
});

it('clears both emoji and status text and resets clear-after duration', async () => {
  applyLocale('en');
  const state = $state({ value: '💩 hihihi', minutes: 60 as number | null });
  const component = mount(StatusField, {
    target: document.body,
    props: state
  });
  try {
    flushSync();
    expect(document.querySelector<HTMLButtonElement>('.emoji-btn')?.textContent).toBe('💩');
    expect(document.querySelector<HTMLTextAreaElement>('.status-field textarea')?.value).toBe(
      'hihihi'
    );
    const clearButton = document.querySelector<HTMLButtonElement>('.clear-btn');
    expect(clearButton).not.toBeNull();
    expect(clearButton?.getAttribute('aria-label')).toBe('Clear Status');

    flushSync(() => clearButton!.click());
    expect(state.value).toBe('');
    expect(state.minutes).toBeNull();
    expect(document.querySelector<HTMLButtonElement>('.emoji-btn')?.textContent).toBe('☺');
    expect(document.querySelector<HTMLTextAreaElement>('.status-field textarea')?.value).toBe('');
    expect(document.querySelector('.clear-btn')).toBeNull();
    expect(document.querySelector<HTMLSelectElement>('.clear-select select')?.disabled).toBe(true);
  } finally {
    await unmount(component);
  }
});

it('shows and works for text-only status without an emoji', async () => {
  applyLocale('en');
  const state = $state({ value: 'Working from home', minutes: null as number | null });
  const component = mount(StatusField, {
    target: document.body,
    props: state
  });
  try {
    flushSync();
    const clearButton = document.querySelector<HTMLButtonElement>('.clear-btn');
    expect(clearButton).not.toBeNull();
    flushSync(() => clearButton!.click());
    expect(state.value).toBe('');
    expect(document.querySelector('.clear-btn')).toBeNull();
  } finally {
    await unmount(component);
  }
});
