<script lang="ts">
  import { formats, formatSelection, type Format } from '$lib/chat/formatSelection';
  import { t } from '$lib/ui/locale';
  import { selectedLink, messageLink } from '$lib/chat/messageLink';
  import Icon from './Icon.svelte';

  let { input }: { input: HTMLTextAreaElement | null } = $props();
  const labels = $derived([
    $t('formatBold'),
    $t('formatItalic'),
    $t('formatUnderline'),
    $t('formatStrike'),
    $t('formatQuote'),
    $t('formatCode'),
    $t('formatSpoiler')
  ]);
  let menu: HTMLDivElement;
  let active = $state<Format[]>([]);
  let unavailable = $state<Format[]>([]);
  let dismissed = false;
  let dialog: HTMLDialogElement;
  let addressInput: HTMLInputElement;
  let link = $state<ReturnType<typeof selectedLink>>();
  let label = $state('');
  let address = $state('');
  const result = $derived(messageLink(label, address));
  const tooLong = $derived(
    Boolean(
      input &&
      link &&
      result &&
      input.maxLength >= 0 &&
      link.value.length - link.to + link.from + result.length > input.maxLength
    )
  );

  const unchanged = $derived(label === link?.label && address === link?.url);
  function openLink() {
    const field = input;
    if (!field || field.disabled || field.readOnly || dialog.open) return;
    link = selectedLink(field.value, field.selectionStart, field.selectionEnd);
    if (!link) return;
    label = link.label;
    address = link.url;
    menu.hidePopover();
    dialog.showModal();
    addressInput.focus();
  }

  function saveLink(remove = false) {
    const field = input;
    if (
      !field ||
      !link ||
      field.value !== link.value ||
      field.disabled ||
      field.readOnly ||
      !dialog.open
    )
      return;
    const text = remove ? link.label : result;
    if (!text || (!remove && (tooLong || unchanged))) return;
    dialog.close();
    const end = link.from + text.length;
    insert(field, { from: link.from, to: link.to, text, start: end, end });
  }

  function linkKey(event: KeyboardEvent) {
    if (event.key === 'Enter' && !event.isComposing) {
      event.preventDefault();
      event.stopPropagation();
      saveLink();
    }
  }

  // Textareas don't expose selection geometry. Mirror their wrapping for one measurement.
  function anchor(field: HTMLTextAreaElement) {
    const box = field.getBoundingClientRect();
    const mirror = document.createElement('div');
    const style = getComputedStyle(field);
    for (const key of [
      'font',
      'letter-spacing',
      'line-height',
      'padding',
      'word-spacing',
      'tab-size',
      'direction',
      'text-align',
      'white-space',
      'overflow-wrap',
      'word-break'
    ]) {
      mirror.style.setProperty(key, style.getPropertyValue(key));
    }
    Object.assign(mirror.style, {
      position: 'fixed',
      visibility: 'hidden',
      boxSizing: 'border-box',
      left: box.left + field.clientLeft + 'px',
      top: box.top + field.clientTop - field.scrollTop + 'px',
      width: field.clientWidth + 'px'
    });
    mirror.append(field.value.slice(0, field.selectionStart));
    const span = document.createElement('span');
    span.textContent = field.value.slice(field.selectionStart, field.selectionEnd);
    mirror.append(span, field.value.slice(field.selectionEnd));
    document.body.append(mirror);
    const rect = Array.from(span.getClientRects()).find(
      (r) => r.bottom > box.top && r.top < box.bottom && r.width
    );
    mirror.remove();
    return rect;
  }

  function refresh() {
    const field = input;
    if (
      dialog.open ||
      dismissed ||
      !field ||
      field.disabled ||
      field.readOnly ||
      (document.activeElement !== field && !menu.contains(document.activeElement)) ||
      !field.value.slice(field.selectionStart, field.selectionEnd).trim()
    ) {
      menu.hidePopover();
      return;
    }
    const rect = anchor(field);
    if (!rect) {
      menu.hidePopover();
      return;
    }
    link = selectedLink(field.value, field.selectionStart, field.selectionEnd);
    active = formats.filter(
      (m) => formatSelection(field.value, field.selectionStart, field.selectionEnd, m)?.active
    );
    unavailable =
      field.maxLength < 0
        ? []
        : formats.filter((m) => {
            const edit = formatSelection(field.value, field.selectionStart, field.selectionEnd, m);
            return (
              edit && field.value.length - edit.to + edit.from + edit.text.length > field.maxLength
            );
          });
    menu.showPopover();
    const center = rect.left + rect.width / 2;
    const left = Math.max(
      6,
      Math.min(
        center - menu.offsetWidth / 2,
        document.documentElement.clientWidth - menu.offsetWidth - 6
      )
    );
    const below = rect.top < menu.offsetHeight + 14;
    menu.style.left = left + 'px';
    menu.style.top = (below ? rect.bottom + 9 : rect.top - menu.offsetHeight - 9) + 'px';
    menu.style.setProperty(
      '--arrow',
      Math.min(menu.offsetWidth - 12, Math.max(12, center - left)) + 'px'
    );
    menu.classList.toggle('below', below);
  }

  function apply(format: Format) {
    const field = input;
    if (!field || field.disabled || field.readOnly) return;
    const edit = formatSelection(field.value, field.selectionStart, field.selectionEnd, format);
    if (
      !edit ||
      (field.maxLength >= 0 &&
        field.value.length - edit.to + edit.from + edit.text.length > field.maxLength)
    )
      return;
    insert(field, edit);
  }

  function insert(
    field: HTMLTextAreaElement,
    edit: { from: number; to: number; text: string; start: number; end: number }
  ) {
    field.focus({ preventScroll: true });
    field.setSelectionRange(edit.from, edit.to);
    // Native insertion keeps the browser's undo history.
    if (!document.execCommand?.('insertText', false, edit.text)) {
      field.setRangeText(edit.text, edit.from, edit.to);
      field.dispatchEvent(new Event('input', { bubbles: true }));
    }
    field.setSelectionRange(edit.start, edit.end);
    refresh();
  }

  function shortcut(event: KeyboardEvent) {
    if (event.isComposing || !input || input.selectionStart === input.selectionEnd) return;
    if (event.key === 'Escape' && menu.matches(':popover-open')) {
      event.preventDefault();
      event.stopImmediatePropagation();
      input.focus();
      dismissed = true;
      menu.hidePopover();
      return;
    }
    if (!(event.metaKey || event.ctrlKey) || event.altKey) return;
    const key = event.key.toLowerCase();
    if (key === 'k' && !event.shiftKey) {
      event.preventDefault();
      event.stopPropagation();
      openLink();
      return;
    }
    const shortcuts: Record<string, Format> = { b: '**', i: '*', u: '__', 'shift+x': '~~' };
    const format = shortcuts[event.shiftKey ? 'shift+' + key : key];
    if (format) {
      event.preventDefault();
      apply(format);
    }
  }

  $effect(() => {
    const field = input;
    if (!field) return;
    let frame = 0;
    function schedule(event: Event) {
      if (event.type !== 'scroll' && event.type !== 'resize' && event.type !== 'focusout')
        dismissed = false;
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(refresh);
    }
    const controller = new AbortController();
    const options = { signal: controller.signal };
    for (const name of ['select', 'selectionchange', 'input', 'focus', 'blur', 'scroll'])
      field.addEventListener(name, schedule, options);
    menu.addEventListener('focusout', schedule, options);
    field.addEventListener('keydown', shortcut, { ...options, capture: true });
    window.addEventListener('resize', schedule, options);
    window.addEventListener('scroll', schedule, { ...options, capture: true });
    return () => {
      controller.abort();
      cancelAnimationFrame(frame);
    };
  });
</script>

<div
  bind:this={menu}
  popover="manual"
  role="group"
  aria-label={$t('formatSelection')}
  class="format-menu"
>
  {#each formats as format, i (format)}
    <button
      type="button"
      disabled={unavailable.includes(format)}
      aria-label={labels[i]}
      title={labels[i]}
      aria-pressed={active.includes(format)}
      onkeydown={shortcut}
      onmousedown={(event) => event.preventDefault()}
      onclick={() => apply(format)}
    >
      {#if format === '**'}<b>B</b>
      {:else if format === '*'}<i>I</i>
      {:else if format === '__'}<u>U</u>
      {:else if format === '~~'}<s>S</s>
      {:else if format === '>'}<span>“</span>
      {:else if format === '`'}<Icon name="code" size={19} />
      {:else}<Icon name="eye" size={19} />{/if}
    </button>
  {/each}
  <button
    type="button"
    disabled={!link}
    aria-label={link?.url ? $t('editMessageLink') : $t('formatLink')}
    title={link?.url ? $t('editMessageLink') : $t('formatLink')}
    aria-pressed={Boolean(link?.url)}
    onmousedown={(event) => event.preventDefault()}
    onkeydown={shortcut}
    onclick={openLink}
  >
    <svg
      width="19"
      height="19"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      stroke-width="2"
      stroke-linecap="round"
      aria-hidden="true"
      ><path
        d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"
      /></svg
    >
  </button>
</div>
<dialog
  bind:this={dialog}
  aria-label={link?.url ? $t('editMessageLink') : $t('formatLink')}
  onclose={() => input?.focus({ preventScroll: true })}
>
  <h2>{link?.url ? $t('editMessageLink') : $t('formatLink')}</h2>
  <label class="form-field"
    ><span>{$t('messageLinkText')}</span><input bind:value={label} onkeydown={linkKey} /></label
  >
  <label class="form-field"
    ><span>{$t('messageLinkUrl')}</span><input
      inputmode="url"
      bind:this={addressInput}
      bind:value={address}
      placeholder="https://example.com"
      onkeydown={linkKey}
    /></label
  >
  {#if tooLong || (address.trim() && label.trim() && !result)}
    <p role="alert">{tooLong ? $t('longMessageLink') : $t('invalidMessageLink')}</p>
  {/if}
  <div class="link-actions">
    {#if link?.url}<button class="secondary-button" type="button" onclick={() => saveLink(true)}
        >{$t('removeMessageLink')}</button
      >{/if}
    <button type="button" class="secondary-button" onclick={() => dialog.close()}
      >{$t('ui_cancel_19766ed6')}</button
    >
    <button
      type="button"
      class="primary-button"
      disabled={!result || tooLong || unchanged}
      onclick={() => saveLink()}>{link?.url ? $t('saveMessageLink') : $t('formatLink')}</button
    >
  </div>
</dialog>

<style>
  dialog {
    margin: auto;
    width: min(420px, calc(100vw - 28px));
    padding: 20px;
    border: 1px solid var(--line);
    border-radius: 16px;
    color: var(--text);
    background: var(--surface-raised);
    box-shadow: 0 12px 40px #0003;
  }
  dialog::backdrop {
    background: #0007;
  }
  dialog h2 {
    font-size: 1.14rem;
    margin: 0;
  }
  dialog .form-field {
    margin: 16px 0 0;
  }
  dialog p {
    font-size: 0.85rem;
    color: var(--danger);
  }
  .link-actions {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    justify-content: flex-end;
    margin-top: 20px;
  }
  .link-actions button:first-child:nth-last-child(3) {
    margin-right: auto;
  }
  @media (max-width: 440px) {
    .link-actions button:first-child:nth-last-child(3) {
      width: 100%;
    }
  }
  .format-menu button:disabled {
    opacity: 0.45;
    cursor: default;
  }
  .format-menu {
    position: fixed;
    inset: auto;
    margin: 0;
    overflow: visible;
    padding: 4px;
    border: 1px solid var(--line);
    border-radius: 10px;
    background: var(--surface-raised);
    color: var(--text);
    box-shadow: 0 4px 16px #0003;
  }
  .format-menu:popover-open {
    display: flex;
    align-items: center;
  }
  .format-menu::after {
    content: '';
    position: absolute;
    width: 10px;
    height: 10px;
    bottom: -6px;
    left: var(--arrow);
    background: inherit;
    transform: translateX(-50%) rotate(45deg);
    border: solid var(--line);
    border-width: 0 1px 1px 0;
  }
  .format-menu:global(.below)::after {
    top: -6px;
    transform: translateX(-50%) rotate(225deg);
  }
  .format-menu button {
    display: grid;
    place-items: center;
    width: min(11vw, 36px);
    height: 36px;
    min-height: 0;
    padding: 0;
    border: none;
    border-radius: 6px;
    background: transparent;
    color: inherit;
    cursor: pointer;
    font:
      500 17px 'Inter Variable',
      sans-serif;
  }
  .format-menu button:hover {
    background: var(--surface-hover);
  }
  .format-menu button[aria-pressed='true'] {
    color: var(--accent-text);
    background: var(--accent-soft);
  }
  .format-menu button:nth-child(5) {
    margin-left: 9px;
    position: relative;
  }
  .format-menu button:nth-child(5)::before {
    content: '';
    position: absolute;
    left: -5px;
    height: 22px;
    border-left: 1px solid var(--line);
  }
  .format-menu span {
    font:
      bold 32px/20px Georgia,
      serif;
    transform: translateY(5px);
  }
  .format-menu i {
    font:
      italic bold 20px Georgia,
      serif;
  }
  @media (pointer: coarse) {
    .format-menu button {
      height: 42px;
      width: min(11vw, 42px);
    }
  }
</style>
