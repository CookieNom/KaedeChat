// @vitest-environment happy-dom
import { expect, it } from 'vitest';
import { autosizeTextarea } from './autosize';

it('shrinks a tall draft when sending clears the bound value without an input event', async () => {
  const node = document.createElement('textarea');
  node.value = 'line\n'.repeat(100);
  Object.defineProperty(node, 'scrollHeight', { get: () => (node.value ? 2000 : 42) });

  const action = autosizeTextarea(node, { value: node.value });
  await Promise.resolve();
  expect(node.style.height).toBe('180px');
  expect(node.style.overflowY).toBe('auto');

  action.update({ value: '' });
  node.value = '';
  await Promise.resolve();
  expect(node.style.height).toBe('42px');
  expect(node.style.overflowY).toBe('hidden');
  action.destroy();
});
