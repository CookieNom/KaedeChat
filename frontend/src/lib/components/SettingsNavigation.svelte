<script lang="ts">
  import Icon, { type IconName } from './Icon.svelte';

  interface Link {
    href: string;
    label: string;
    icon: IconName;
    visible?: boolean;
  }

  let {
    label,
    groups,
    ready
  }: {
    label: string;
    groups: { title: string; links: Link[] }[];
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
    const content = nav.closest('.settings-page')?.querySelector('.settings-content');
    if (!content) return;
    const dialog = nav.closest('dialog');
    const scroller = dialog ?? document.documentElement;
    const scrollTarget = dialog ?? window;
    const getSections = () =>
      Array.from(content.querySelectorAll<HTMLElement>(':scope > section[id]'));
    const initial = getSections().find((section) => '#' + section.id === window.location.hash);
    initial?.scrollIntoView({ block: 'start', behavior: 'instant' });

    function update() {
      const sections = getSections();
      const bottom =
        scroller.scrollHeight > scroller.clientHeight &&
        scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 1;
      const threshold = Math.max(90, scroller.clientHeight * 0.22);
      const active = bottom
        ? sections.at(-1)
        : (sections.findLast((section) => section.getBoundingClientRect().top <= threshold) ??
          sections[0]);
      if (active) current = '#' + active.id;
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
        {#if !link.href.startsWith('#')}<Icon name="chevron-right" size={15} />{/if}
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
