import { api } from '$lib/api/client';
import { isNativeDesktop } from '$lib/platform/native';
import { shoppingDestination, type LinkRule, type ShoppingMode } from './links';

interface State {
  available: boolean;
  mode: ShoppingMode;
  prompt: boolean;
  rules: LinkRule[];
}
const empty = (): State => ({ available: false, mode: 'disabled', prompt: false, rules: [] });
class ShoppingLinks {
  state = $state<State>(empty());
  busy = $state(false);
  error = $state('');
  private generation = 0;
  private request = 0;
  private loading = false;
  reset() {
    this.generation++;
    this.request++;
    this.state = empty();
    this.loading = false;
    this.busy = false;
    this.error = '';
  }
  private endpoint(open = false) {
    return (
      '/users/@me/shopping-links' +
      (open ? '/open' : '') +
      '?format=2&platform=' +
      (isNativeDesktop() ? 'desktop' : 'web')
    );
  }
  async load() {
    if (this.busy || this.loading || this.state.prompt) return;
    this.loading = true;
    const id = ++this.request;
    try {
      const state = await api<State>(this.endpoint(true), { method: 'POST' });
      if (id === this.request) {
        // Older instances lack a separate choice for network redirects.
        this.state = ['disabled', 'privacy', 'extended'].includes(state.mode) ? state : empty();
      }
    } catch {
      if (id === this.request) this.state = empty();
    } finally {
      if (id === this.request) this.loading = false;
    }
  }
  async choose(mode: ShoppingMode) {
    if (this.busy) return;
    const generation = this.generation;
    this.request++;
    this.loading = false;
    this.busy = true;
    this.error = '';
    try {
      const state = await api<State>(this.endpoint(), {
        method: 'PUT',
        body: JSON.stringify({ mode })
      });
      if (state.mode !== mode) throw new Error('Preference not saved');
      if (generation === this.generation) this.state = state;
    } catch {
      if (generation === this.generation)
        this.error = 'Could not save your choice. Please try again.';
    } finally {
      if (generation === this.generation) this.busy = false;
    }
  }
  activate = (event: MouseEvent) => {
    if (
      this.busy ||
      this.loading ||
      !event.isTrusted ||
      event.defaultPrevented ||
      !event.cancelable ||
      event.altKey ||
      (event.type !== 'click' && event.type !== 'auxclick') ||
      event.button > 1 ||
      !(event.target instanceof Element)
    )
      return;
    const anchor = event.target.closest<HTMLAnchorElement>('a[data-shopping-link]');
    const original = anchor?.getAttribute('href');
    if (!anchor || !original || anchor.hasAttribute('download')) return;
    const trackingProtection =
      navigator.doNotTrack === '1' ||
      ('globalPrivacyControl' in navigator && navigator.globalPrivacyControl === true);
    const mode = trackingProtection && this.state.mode === 'extended' ? 'privacy' : this.state.mode;
    const destination = shoppingDestination(original, this.state.rules, mode);
    if (destination === original) return;

    // Keep the message anchor unchanged even during activation. A separate
    // navigation suppresses the referrer without setting an opener or a ping.
    const link = document.createElement('a');
    link.href = destination;
    link.rel = 'noopener noreferrer nofollow';
    link.referrerPolicy = 'no-referrer';
    link.target = '_blank';
    link.dispatchEvent(
      new MouseEvent('click', {
        ctrlKey: event.ctrlKey || event.button === 1,
        metaKey: event.metaKey,
        shiftKey: event.shiftKey
      })
    );
    event.preventDefault();
  };
}
export const shopping = new ShoppingLinks();
