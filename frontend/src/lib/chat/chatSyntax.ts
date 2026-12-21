// Consume code spans before looking for spoiler delimiters. A spoiler may
// contain code, newlines and block prefixes without exposing its contents.
const protectedText = /\\[^\n]|(`+)[\s\S]*?\1(?!`)|\|\|([^|][\s\S]*?)\|\|/g;

export function visibleMessageText(content: string, replacement = ' ') {
  return content.replace(protectedText, (raw, code, hidden) =>
    hidden ? replacement : code && replacement === ' ' ? ' ' : raw
  );
}

export function chatSpoilers(content: string) {
  // Block parsers split paragraphs before inline syntax runs. Give each
  // nonempty line its own cover so no heading or blank line can break it.
  return content.replace(protectedText, (raw, _code, hidden: string | undefined) =>
    hidden
      ? hidden
          .split(/\r?\n/)
          .map((line) => (line ? '||' + line + '||' : ''))
          .join('\n')
      : raw
  );
}

export function expandSpoilerCommand(text: string) {
  return text.replace(
    /^\/spoiler\s+([\s\S]+)$/i,
    (_, body: string) =>
      '||' +
      body
        .replace(/\|(?=\|)/g, '|\u200b')
        .replace(/^\|/gm, '\u200b|')
        .replace(/\|$/gm, '|\u200b') +
      '||'
  );
}

export function timestampText(seconds: number, style: string, locale?: string, now = Date.now()) {
  const date = new Date(seconds * 1000);
  if (style === 'R') {
    const diff = seconds - now / 1000;
    const units = [
      ['year', 31536000],
      ['month', 2592000],
      ['day', 86400],
      ['hour', 3600],
      ['minute', 60],
      ['second', 1]
    ] as const;
    const [unit, size] = units.find(([, size]) => Math.abs(diff) >= size) ?? units[5];
    return new Intl.RelativeTimeFormat(locale, { numeric: 'auto' }).format(
      Math.round(diff / size),
      unit
    );
  }
  const options: Record<string, Intl.DateTimeFormatOptions> = {
    t: { timeStyle: 'short' },
    T: { timeStyle: 'medium' },
    d: { dateStyle: 'short' },
    D: { dateStyle: 'long' },
    s: { dateStyle: 'short', timeStyle: 'short' },
    S: { dateStyle: 'short', timeStyle: 'medium' },
    f: { dateStyle: 'long', timeStyle: 'short' },
    F: { dateStyle: 'full', timeStyle: 'short' }
  };
  return new Intl.DateTimeFormat(locale, options[style] ?? options.f).format(date);
}

export function refreshTimestamps(root: ParentNode, locale?: string) {
  for (const time of root.querySelectorAll<HTMLTimeElement>('time[datetime]')) {
    const seconds = Date.parse(time.getAttribute('datetime')!) / 1000;
    time.title = timestampText(seconds, 'F', locale);
    time.textContent = timestampText(seconds, time.dataset.style ?? 'f', locale);
  }
}
