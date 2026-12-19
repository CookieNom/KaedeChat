// Store only the last connection reference. A fresh authenticated, policy-checked
// grant is required even if this browser has a matching reference.
const storageKey = 'kaede.voice.resume.v1';

export class VoiceResume {
  #current?: { scope: string; id: string };
  #release?: () => void;

  async previous(scope: string): Promise<string | undefined> {
    if (this.#current?.scope === scope) return this.#current.id;
    try {
      const saved = JSON.parse(localStorage.getItem(storageKey) ?? 'null');
      if (saved?.scope !== scope || typeof saved.id !== 'string' || !/^[\w-]{43}$/.test(saved.id))
        return;
      // An active tab retains the lock. Only a closed/crashed tab can be resumed.
      if (!navigator.locks) return;
      return await navigator.locks.request(storageKey + saved.id, { ifAvailable: true }, (lock) =>
        lock ? saved.id : undefined
      );
    } catch {
      return;
    }
  }

  remember(scope: string, id: string) {
    this.#release?.();
    this.#current = { scope, id };
    try {
      if (!navigator.locks) return;
      const held = new Promise<void>((resolve) => {
        this.#release = resolve;
      });
      void navigator.locks
        .request(storageKey + id, () => {
          if (this.#current?.id !== id) return;
          localStorage.setItem(storageKey, JSON.stringify({ scope, id }));
          return held;
        })
        .catch(() => undefined);
    } catch {
      // Private browsing may block persistent storage.
    }
  }

  clear() {
    const id = this.#current?.id;
    this.#current = undefined;
    this.#release?.();
    this.#release = undefined;
    try {
      if (id && JSON.parse(localStorage.getItem(storageKey) ?? 'null')?.id === id)
        localStorage.removeItem(storageKey);
    } catch {
      // No persistent record to clear.
    }
  }
}

export class VoiceRecovery {
  #timer?: ReturnType<typeof setTimeout>;
  #attempts = 0;
  #lastAttempt = 0;

  cancel() {
    clearTimeout(this.#timer);
    this.#timer = undefined;
  }

  reset() {
    this.cancel();
    this.#attempts = 0;
  }

  schedule(reconnect: () => void, retryAfter = 0): boolean {
    if (this.#timer !== undefined) return true;
    if (Date.now() - this.#lastAttempt > 60_000) this.#attempts = 0;
    if (this.#attempts >= 3 || retryAfter > 15_000) return false;
    this.#timer = setTimeout(
      () => {
        this.#timer = undefined;
        this.#attempts++;
        this.#lastAttempt = Date.now();
        reconnect();
      },
      Math.max(retryAfter, 1000 * 2 ** this.#attempts)
    );
    return true;
  }
}
