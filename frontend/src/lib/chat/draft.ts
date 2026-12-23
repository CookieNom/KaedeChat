import { draftLink } from './messageLink';

const formatting =
  /\\.|(`{1,3}|\|\||\*{1,3}|__?|~~)(?=\S)(.+?)(?<!\s)\1|^(#{1,3} |-# |>>> |> )(.+)$/gm;
const markup = new RegExp(formatting.source + '|' + draftLink.source, 'gmi');
const styles: Record<string, string> = {
  '*': 'italic',
  _: 'italic',
  '**': 'bold',
  '***': 'bold italic',
  __: 'underline',
  '~~': 'strike',
  '||': 'spoiler',
  '-# ': 'muted',
  '> ': 'muted',
  '>>> ': 'muted'
};

// Keep the native textarea in charge of input, selection, undo and IME.
// The presentation layer never parses HTML or creates links/media.
function paint(parent: HTMLElement, text: string, depth = 0) {
  let cursor = 0;
  for (const match of text.matchAll(markup)) {
    const marker = match[1] ?? match[3];
    if (match[5]) {
      const label = document.createElement('span');
      label.className = 'draft-link';
      label.textContent = match[5];
      parent.append(text.slice(cursor, match.index), '[', label, '](' + match[6] + ')');
      cursor = match.index + match[0].length;
      continue;
    }
    if (!marker) continue;
    const body = match[2] ?? match[4];
    const delimiter = document.createElement('span');
    delimiter.className = 'draft-marker';
    delimiter.textContent = marker;
    const span = document.createElement('span');
    span.className = styles[marker] ?? (marker.startsWith('#') ? 'bold' : 'code');
    if (depth === 5 || marker.startsWith('`')) span.textContent = body;
    else paint(span, body, depth + 1);
    parent.append(text.slice(cursor, match.index), delimiter, span);
    if (match[1]) parent.append(delimiter.cloneNode(true));
    cursor = match.index + match[0].length;
  }
  parent.append(text.slice(cursor));
}

export function draftFormatting(field: HTMLTextAreaElement, value: string) {
  const mirror = document.createElement('div');
  mirror.className = 'draft-preview';
  mirror.setAttribute('aria-hidden', 'true');
  field.after(mirror);
  function sync() {
    mirror.style.width = field.clientWidth + 'px';
    mirror.scrollTop = field.scrollTop;
  }
  function update(text: string) {
    mirror.replaceChildren();
    if (/[*_`~|#>]/.test(text) || text.includes('](')) paint(mirror, text);
    field.classList.toggle('styled-draft', mirror.childElementCount > 0);
    sync();
  }
  const resize = new ResizeObserver(sync);
  resize.observe(field);
  field.addEventListener('scroll', sync);
  field.addEventListener('compositionstart', start);
  field.addEventListener('compositionend', end);
  function start() {
    field.classList.add('composing');
  }
  function end() {
    field.classList.remove('composing');
  }
  update(value);
  return {
    update,
    destroy() {
      resize.disconnect();
      field.removeEventListener('scroll', sync);
      field.removeEventListener('compositionstart', start);
      field.removeEventListener('compositionend', end);
      mirror.remove();
    }
  };
}
