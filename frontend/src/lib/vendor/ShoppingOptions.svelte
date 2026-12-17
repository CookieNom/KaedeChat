<script lang="ts">
  import Icon from '$lib/components/Icon.svelte';
  import type { ShoppingMode } from './links';

  let {
    mode,
    disabled,
    onchange
  }: {
    mode: ShoppingMode;
    disabled: boolean;
    onchange: (value: ShoppingMode) => void;
  } = $props();

  const group = $props.id();
  const options = [
    {
      value: 'disabled',
      title: 'Disabled',
      description:
        'Shopping links remain unchanged and generate no affiliate revenue for Kaede through this feature.'
    },
    {
      value: 'privacy',
      title: 'Privacy-first',
      description:
        'Support Kaede through eligible direct retailer links, without intermediary tracking redirects. Fewer retailers are supported.'
    },
    {
      value: 'extended',
      title: 'Extended support',
      description:
        'Support Kaede across a wider range of retailers, potentially generating more revenue. External affiliate networks may use cookies and device tracking after you click.'
    }
  ] as const;
</script>

<fieldset {disabled}>
  <legend id={group}>Support Kaede through shopping links</legend>
  {#each options as option (option.value)}
    <label>
      <input
        type="radio"
        name={group}
        value={option.value}
        checked={mode === option.value}
        onchange={() => onchange(option.value)}
      />
      <span>
        <strong>
          {option.title}
          {#if option.value === 'privacy'}<span class="badge">Recommended</span>{/if}
        </strong>
        <small>{option.description}</small>
      </span>
    </label>
  {/each}
  <p>
    <span><Icon name="shield" size={18} /></span>
    Kaede never attaches your account identity or conversation information to affiliate links. Supporting
    Kaede is entirely optional and does not affect your access to features.
  </p>
</fieldset>

<style>
  fieldset {
    min-width: 0;
    border: 0;
    padding: 0;
    margin: 0;
  }
  legend {
    float: left;
    padding: 0;
    margin-bottom: var(--space-xs);
    font-size: var(--text-base);
    font-weight: var(--weight-semibold);
    line-height: 1.4;
  }
  label,
  p {
    clear: both;
    display: flex;
    align-items: flex-start;
    gap: var(--space-sm);
    padding: var(--space-sm) var(--space-xs);
    line-height: 1.45;
  }
  label {
    border-radius: var(--radius-sm);
    cursor: pointer;
  }
  fieldset:disabled label {
    opacity: 0.65;
    cursor: wait;
  }
  label:has(input:checked) {
    background: var(--surface-subtle);
  }
  fieldset:enabled label:hover {
    background: var(--surface-hover);
  }
  input {
    flex-shrink: 0;
    margin: 0.12rem 0 0;
    cursor: inherit;
  }
  strong {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2xs) var(--space-xs);
    align-items: center;
    font-size: var(--text-label);
    font-weight: var(--weight-semibold);
  }
  .badge {
    padding: 0.1rem 0.5rem;
    border-radius: 999px;
    background: var(--pine-soft);
    color: var(--pine);
    font-size: var(--text-xs);
  }
  small,
  p {
    color: var(--text-soft);
    font-size: var(--text-sm);
    font-weight: var(--weight-regular);
  }
  small {
    display: block;
    margin-top: var(--space-2xs);
  }
  p {
    border-top: 1px solid var(--line-soft);
    padding-bottom: 0;
    margin: var(--space-2xs) 0 0;
  }
  p span {
    flex: 0 0 18px;
    color: var(--pine);
  }
</style>
