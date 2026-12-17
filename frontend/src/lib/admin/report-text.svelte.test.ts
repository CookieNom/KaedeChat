// @vitest-environment happy-dom
import { mount, tick, unmount } from 'svelte';
import { expect, it } from 'vitest';
import ReportText from './ReportText.svelte';

it('inspects each emoji by exact identity and preserves the original text after a rename', async () => {
  const target = document.createElement('div');
  const component = mount(ReportText, {
    target,
    props: {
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
    expect(target.querySelectorAll('img')).toHaveLength(1);
    expect(target.querySelector('img')?.getAttribute('src')).toBe(
      '/media/profile-emojis/42@home.test'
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
    missing.click();
    await tick();
    expect(target.querySelector('section')).toBeNull();
  } finally {
    await unmount(component);
  }
});
