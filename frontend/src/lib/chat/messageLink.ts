// Match the single-line links the composer produces, including escaped brackets.
export const draftLink =
  /(?<!!)\[((?:\\.|[^[\]\\\n])+)\]\((https?:\/\/(?:[^\s()<>]|\([^()\s]*\))+)\)/gi;

export function selectedLink(value: string, start: number, end: number) {
  const selection = value.slice(start, end);
  if (!selection.trim()) return;
  start += selection.length - selection.trimStart().length;
  end -= selection.length - selection.trimEnd().length;
  for (const match of value.matchAll(draftLink)) {
    const from = match.index;
    const to = from + match[0].length;
    if (from <= start && end <= to) {
      return { value, from, to, label: match[1].replace(/\\([\\[\]])/g, '$1'), url: match[2] };
    }
    if (start < to && end > from) return;
  }
  const label = selection.trim();
  if (label.includes('\n') || value[start - 1] === '!') return;
  return { value, from: start, to: end, label, url: '' };
}

export function messageLink(label: string, address: string) {
  const url = address.trim();
  const text = label.trim();
  if (!text || text.includes('\n') || !/^https?:\/\/[^/\s]/i.test(url) || /[\s<>\\]/.test(url))
    return;
  try {
    const parsed = new URL(url);
    if (parsed.username || parsed.password) return;
  } catch {
    return;
  }
  const destination = url.replaceAll('(', '%28').replaceAll(')', '%29');
  return '[' + text.replace(/[\\[\]]/g, '\\$&') + '](' + destination + ')';
}
