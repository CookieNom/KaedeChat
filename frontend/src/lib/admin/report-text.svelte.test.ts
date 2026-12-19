// @vitest-environment happy-dom
import { mount, tick, unmount } from 'svelte';
import { expect, it, vi } from 'vitest';
import { api } from '$lib/api/client';
import ReportText from './ReportText.svelte';

vi.mock('$lib/api/client', async (original) => ({
  ...(await original<typeof import('$lib/api/client')>()),
  api: vi.fn()
}));

it('inspects each emoji by exact identity and preserves the original text after a rename', async () => {
  const target = document.createElement('div');
  const component = mount(ReportText, {
    target,
    props: {
      reportId: '99',
      content: '👩🏽‍💻 <a:wave:42@Home.Test.> <:wave:42@elsewhere.test> <A:wave:42@home.test>',
      emojis: {
        '42@home.test': {
          name: 'hello',
          animated: true,
          available: true,
          media_hash: 'a'.repeat(64),
          source_type: 'guild',
          source_name: 'Garden Club',
          source_ref: '31@home.test'
        }
      }
    }
  });
  try {
    const [unicode, known, missing] = target.querySelectorAll('button');
    expect(missing.querySelector('img')?.getAttribute('src')).toBe(
      '/media/profile-emojis/42@elsewhere.test'
    );
    expect(target.querySelector('img')?.getAttribute('src')).toBe(
      `/media/profile-emojis/42@home.test?expected_hash=${'a'.repeat(64)}`
    );
    expect(target.textContent).toContain('<A:wave:42@home.test>');
    unicode.click();
    await tick();
    expect(target.textContent).toContain('U+1F469 U+1F3FD U+200D U+1F4BB');
    known.click();
    await tick();
    expect(target.textContent).toContain('Garden Club');
    expect(target.textContent).toContain('31@home.test');
    expect(target.textContent).toContain(':hello:');
    expect(target.textContent).toContain('<a:wave:42@Home.Test.>');
    missing.click();
    await tick();
    expect(target.textContent).not.toContain('Garden Club');
    expect(target.textContent).toContain('42@elsewhere.test');
    expect(target.textContent).toContain('Source unavailable');
    expect(target.textContent).toContain('Current image');
    missing.querySelector('img')!.dispatchEvent(new Event('error'));
    await tick();
    expect(target.textContent).toContain('Preview unavailable');
    missing.click();
    await tick();
    expect(target.querySelector('section')).toBeNull();
  } finally {
    await unmount(component);
  }
});

it('uses the saved image for repeated tokens and the enlarged preview without a live lookup', async () => {
  const target = document.createElement('div');
  const url = 'data:image/gif;base64,R0lGODlhLW9yaWdpbmFs';
  vi.mocked(api).mockResolvedValueOnce({ url });
  const component = mount(ReportText, {
    target,
    props: {
      reportId: '88',
      content: '<:Kae:42@home.test> <:Kae:42@home.test>',
      emojis: {
        '42@home.test': {
          name: 'Kae',
          animated: false,
          available: true,
          preserved: true,
          media_hash: 'a'.repeat(64),
          source_type: 'guild',
          source_name: 'Club',
          source_ref: '31@home.test'
        }
      }
    }
  });
  try {
    await vi.waitFor(() => expect(target.querySelectorAll('img')).toHaveLength(2));
    target.querySelector('button')!.click();
    await tick();
    expect(target.querySelector('section img')?.getAttribute('src')).toBe(url);
    expect(target.textContent).toContain('Saved with this report');
    expect(api).toHaveBeenCalledExactlyOnceWith(
      '/administration/reports/88/emojis/42%40home.test',
      expect.anything()
    );
  } finally {
    await unmount(component);
  }
});
