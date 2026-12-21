export const formats = ['**', '*', '__', '~~', '>', '`', '||'] as const;
export type Format = (typeof formats)[number];

export function formatSelection(value: string, start: number, end: number, format: Format) {
  const selection = value.slice(start, end);
  if (!selection.trim()) return;
  start += selection.length - selection.trimStart().length;
  end -= selection.length - selection.trimEnd().length;
  if (format === '>') {
    const from = value.lastIndexOf('\n', start - 1) + 1;
    const lines = value.slice(from, end).split('\n');
    const active = lines.every((line) => line.startsWith('> '));
    const text = lines.map((line) => (active ? line.slice(2) : '> ' + line)).join('\n');
    return {
      from,
      to: end,
      text,
      start: Math.max(from, start + (active ? -2 : 2)),
      end: from + text.length,
      active
    };
  }

  const selected = value.slice(start, end);
  const code = format === '`';
  const ticks = !code
    ? ''
    : '`'.repeat(Math.max(1, ...Array.from(selected.matchAll(/`+/g), (run) => run[0].length + 1)));
  const block = code && selected.includes('\n');
  const fence = ticks.padEnd(3, '`');
  const open = block ? fence + '\n' : code ? ticks : format;
  const close = block ? '\n' + fence : open;
  if (code && value.endsWith(open, start) && value.startsWith(close, end)) {
    return {
      from: start - open.length,
      to: end + close.length,
      text: selected,
      start: start - open.length,
      end: end - open.length,
      active: true
    };
  }

  // Walk outwards so a style can be toggled independently of later styles.
  let left = start,
    right = end;
  while (left > 0 && right < value.length) {
    const marker = [...formats, '_'].find(
      (m) => m !== '>' && value.endsWith(m, left) && value.startsWith(m, right)
    );
    if (!marker) break;
    if (marker === format || (marker === '_' && format === '*')) {
      return {
        from: left - marker.length,
        to: right + marker.length,
        text: value.slice(left, right),
        start: start - marker.length,
        end: end - marker.length,
        active: true
      };
    }
    left -= marker.length;
    right += marker.length;
  }

  return {
    from: start,
    to: end,
    text: open + selected + close,
    start: start + open.length,
    end: end + open.length,
    active: false
  };
}
