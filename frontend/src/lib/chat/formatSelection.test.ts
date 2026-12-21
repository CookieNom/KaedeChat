import { expect, it } from 'vitest';
import { formatSelection, type Format } from './formatSelection';

function toggle(value: string, start: number, end: number, format: Format) {
  const edit = formatSelection(value, start, end, format)!;
  return {
    value: value.slice(0, edit.from) + edit.text + value.slice(edit.to),
    start: edit.start,
    end: edit.end
  };
}

it('keeps word selection across nested styles and ignores double-click whitespace', () => {
  const bold = toggle('😀 word here', 3, 8, '**');
  expect(bold).toEqual({ value: '😀 **word** here', start: 5, end: 9 });
  const both = toggle(bold.value, bold.start, bold.end, '__');
  expect(toggle(both.value, both.start, both.end, '**')).toEqual({
    value: '😀 __word__ here',
    start: 5,
    end: 9
  });
});

it('quotes whole touched lines and leaves adjacent lines alone', () => {
  const quote = toggle('one\ntwo\nthree\nfour', 5, 13, '>');
  expect(quote.value).toBe('one\n> two\n> three\nfour');
  expect(toggle(quote.value, quote.start, quote.end, '>')).toEqual({
    value: 'one\ntwo\nthree\nfour',
    start: 5,
    end: 13
  });
});

it('uses reversible fences for multiline code containing backticks', () => {
  const text = 'first\n`second`';
  const code = toggle(text, 0, text.length, '`');
  expect(code.value).toBe('```\n' + text + '\n```');
  expect(toggle(code.value, code.start, code.end, '`').value).toBe(text);
});
