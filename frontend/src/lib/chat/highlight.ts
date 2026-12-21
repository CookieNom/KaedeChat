import hljs from 'highlight.js/lib/common';
import dart from 'highlight.js/lib/languages/dart';
import 'highlight.js/styles/github-dark.css';

hljs.registerLanguage('dart', dart);
export function highlightCode(root: HTMLElement) {
  for (const code of root.querySelectorAll<HTMLElement>('pre code[data-language]')) {
    const language = code.dataset.language!;
    if (!hljs.getLanguage(language) || code.dataset.highlighted) continue;
    code.classList.add('language-' + language);
    hljs.highlightElement(code);
  }
}
