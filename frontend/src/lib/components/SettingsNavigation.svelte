<script lang="ts">
  import Icon, { type IconName } from './Icon.svelte';

  interface Link {
    href: string;
    label: string;
    icon: IconName;
    visible?: boolean;
    separate?: boolean;
  }

  let {
    label,
    groups,
    activePage,
    ready
  }: {
    label: string;
    groups: { title: string; links: Link[] }[];
    activePage?: string;
    ready: boolean;
  } = $props();

  const navigation = $derived(
    groups
      .map(({ title, links }) => ({
        title,
        links: links.filter((link) => link.visible !== false)
      }))
      .filter((group) => group.links.length)
  );
  let nav: HTMLElement;
  let current = $state('');

  $effect(() => {
    if (!ready) return;
    if (activePage) {
      current = activePage;
      return;
    }
    const content = nav.closest('.settings-page')?.querySelector('.settings-content');
    if (!content) return;
    const dialog = nav.closest('dialog');
    const scrollTarget = dialog ?? window;
    const getSections = () =>
      Array.from(content.querySelectorAll<HTMLElement>(':scope > section[id]'));

    const initial = getSections().find((section) => '#' + section.id === window.location.hash);
    initial?.scrollIntoView({ block: 'start', behavior: 'instant' });

    function update() {
      const sections = getSections();
      if (!sections.length) return;
      // Match the anchor offset, including the sticky navigation on narrow screens.
      const margin = parseFloat(getComputedStyle(sections[0]).scrollMarginTop) || 0;
      const threshold = (dialog?.getBoundingClientRect().top ?? 0) + margin + 1;
      const active =
        sections.findLast((section) => section.getBoundingClientRect().top <= threshold) ??
        sections[0];
      current = '#' + active.id;
    }
    update();
    const observer = new ResizeObserver(update);
    observer.observe(content);
    scrollTarget.addEventListener('scroll', update, { passive: true });
    return () => {
      observer.disconnect();
      scrollTarget.removeEventListener('scroll', update);
    };
  });

  // Keep the selected link visible without moving the settings document.
  $effect(() => {
    if (!current) return;
    const link = nav.querySelector<HTMLElement>('a[aria-current]');
    if (!link) return;
    const observer = new ResizeObserver(() => {
      if (nav.scrollHeight <= nav.clientHeight) return;
      const bounds = nav.getBoundingClientRect();
      const item = link.getBoundingClientRect();
      if (item.top < bounds.top) nav.scrollTop -= bounds.top - item.top + 12;
      else if (item.bottom > bounds.bottom) nav.scrollTop += item.bottom - bounds.bottom + 12;
    });
    observer.observe(nav);
    return () => observer.disconnect();
  });

  function jump(menu: HTMLSelectElement) {
    const link = Array.from(nav.querySelectorAll('a')).find(
      (item) => item.getAttribute('href') === menu.value
    );
    menu.value = current;
    link?.click();
  }
</script>

<nav bind:this={nav} aria-label={label}>
  {#each navigation as group (group.title)}
    <p>{group.title}</p>
    {#each group.links as link (link.href)}
      <!-- eslint-disable-next-line svelte/no-navigation-without-resolve -- Section anchors or paths resolved by the settings page. -->
      <a href={link.href} aria-current={current === link.href ? 'location' : undefined}>
        <Icon name={link.icon} size={18} />{link.label}
        {#if link.separate || !link.href.startsWith('#')}<Icon
            name="chevron-right"
            size={15}
          />{/if}
      </a>
    {/each}
  {/each}
</nav>

<select
  class="settings-jump"
  aria-label={label}
  value={current}
  disabled={!ready}
  onchange={(event) => jump(event.currentTarget)}
>
  {#each navigation as group (group.title)}
    <optgroup label={group.title}>
      {#each group.links as link (link.href)}
        <option value={link.href}>{link.label}</option>
      {/each}
    </optgroup>
  {/each}
</select>
