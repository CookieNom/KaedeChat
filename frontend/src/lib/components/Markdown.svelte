<script lang="ts">
  import { getContext } from 'svelte';
  import { messageActions, resolveReference, type MessageActions } from '$lib/chat/messageActions';
  import { animatedMedia } from '$lib/ui/animated-media.svelte';
  import { refreshTimestamps } from '$lib/chat/chatSyntax';
  import { t, activeLocale, preferredLocale } from '$lib/ui/locale';

  import { renderMessageMarkdown } from '$lib/chat/markdown';
  import type { Role, UserSummary } from '$lib/chat/types';
  import { tick } from 'svelte';

  let {
    content,
    mentionUsers = [],
    mentionRoles = []
  }: { content: string; mentionUsers?: UserSummary[]; mentionRoles?: Role[] } = $props();
  const actions = getContext<MessageActions | undefined>(messageActions);
  const localDomain = typeof window === 'undefined' ? '' : window.location.hostname;
  const rendered = $derived(
    renderMessageMarkdown(content, mentionUsers, localDomain, mentionRoles)
  );
  let container = $state<HTMLDivElement | null>(null);

  $effect(() => {
    const root = container;
    if (!root || !rendered) return;
    const locale = $activeLocale && preferredLocale();
    refreshTimestamps(root, locale);
    if (root.querySelector('pre code[data-language]')) {
      void import('$lib/chat/highlight')
        .then(({ highlightCode }) => {
          if (root.isConnected) highlightCode(root);
        })
        .catch(() => {
          /* Offline clients retain plain code. */
        });
    }
    if (root.querySelector('time[data-style="R"]')) {
      const timer = setInterval(() => refreshTimestamps(root, locale), 10000);
      return () => clearInterval(timer);
    }
  });

  $effect(() => {
    if (!container || !rendered) return;
    const reveal =
      animatedMedia.spoilers === 'always' ||
      (animatedMedia.spoilers === 'moderated' && actions?.canModerate === true);
    for (const el of container.querySelectorAll<HTMLElement>('.chat-spoiler')) {
      el.classList.toggle('revealed', reveal);
      el.setAttribute('aria-label', reveal ? 'Hide spoiler' : 'Reveal spoiler');
    }
  });

  $effect(() => {
    if (!container || !rendered || !actions) return;
    for (const el of container.querySelectorAll<HTMLElement>(
      '.chat-token-channel, .chat-reference'
    )) {
      const raw = el.dataset.reference ?? el.textContent ?? '';
      const action = resolveReference(raw, actions);
      const pages: Record<string, string> = {
        'id:browse': $t('chatBrowse'),
        'id:guide': $t('chatGuide'),
        'id:customize': $t('chatCustomize')
      };
      const page =
        actions.navigate && Object.hasOwn(pages, raw) && actions.pageAvailable?.(raw.slice(3))
          ? pages[raw]
          : undefined;
      if ((action || page) && !el.closest('a')) {
        el.setAttribute('role', 'button');
        el.tabIndex = 0;
        el.textContent = action?.label ?? page ?? raw;
        el.dataset.reference = raw;
      } else if (el.dataset.reference) {
        el.removeAttribute('role');
        el.removeAttribute('tabindex');
        el.textContent = el.tagName === 'KBD' ? '<' + raw + '>' : raw;
      }
    }
  });

  $effect(() => {
    const currentRendered = rendered;
    void tick().then(() => {
      if (!container || rendered !== currentRendered) return;
      for (const mention of container.querySelectorAll<HTMLElement>(
        '.chat-token-role-mention[data-role-color]'
      )) {
        const color = mention.dataset.roleColor;
        if (/^#[0-9a-f]{6}$/i.test(color ?? '')) {
          // Property-level CSSOM updates work with Kaede's strict style CSP;
          // serialized inline style attributes intentionally do not.
          mention.style.setProperty('--mention-role-color', color!);
        }
      }
    });
  });

  function activate(target: EventTarget | null) {
    if (!(target instanceof Element)) return;
    const spoiler = target.closest<HTMLElement>('.chat-spoiler');
    if (
      spoiler &&
      !(
        spoiler.classList.contains('revealed') &&
        target.closest('a, .chat-token-mention, [data-reference]')
      )
    ) {
      const revealed = spoiler.classList.toggle('revealed');
      spoiler.setAttribute('aria-label', revealed ? 'Hide spoiler' : 'Reveal spoiler');
      return;
    }
    const reference = target.closest<HTMLElement>('[data-reference][role=button]')?.dataset
      .reference;
    if (reference && actions) {
      if (reference.startsWith('id:')) actions.navigate?.(reference.slice(3));
      else resolveReference(reference, actions)?.run();
      return;
    }
    const mention = target.closest<HTMLElement>('[data-user-handle], [data-user-ref]');
    if (mention) {
      window.dispatchEvent(
        new CustomEvent('kaede:open-user-profile', {
          detail: { handle: mention.dataset.userHandle, reference: mention.dataset.userRef }
        })
      );
    }
  }

  function keydown(event: KeyboardEvent) {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    if (!(event.target instanceof Element)) return;
    if (event.target.closest('a')) return;
    if (
      !event.target.closest(
        '.chat-spoiler, [data-reference][role=button], [data-user-handle], [data-user-ref]'
      )
    )
      return;
    event.preventDefault();
    activate(event.target);
  }
</script>

<!-- svelte-ignore a11y_no_noninteractive_element_interactions (interaction is delegated only to keyboard-accessible spoiler and mention descendants created by the sanitizer) -->
<div
  bind:this={container}
  class="message-markdown"
  role="group"
  aria-label={$t('ui_message_content_148103de')}
  onclick={(event) => activate(event.target)}
  onkeydown={keydown}
>
  <!-- eslint-disable-next-line svelte/no-at-html-tags -- renderMessageMarkdown applies a strict DOMPurify allowlist before token decoration -->
  {@html rendered}
</div>
