import adapter from '@sveltejs/adapter-static';
import { fileURLToPath } from 'node:url';
import { sveltekit } from '@sveltejs/kit/vite';
import { defineConfig } from 'vitest/config';

// Tilt publishes these development instances on checkout-specific ports.
// The upload ticket check still pins each request to an exact origin.
const developmentMedia = ['dev', 'alpha', 'beta'].map(
  (name) => `http://media.${name}.localhost:*` as const
);

export default defineConfig(({ command, isPreview }) => ({
  worker: { format: 'es' },
  plugins: [
    sveltekit({
      adapter: adapter({ fallback: 'index.html' }),
      // The static SPA fallback contains a small, build-specific inline bootstrap.
      // Hash mode lets SvelteKit place the exact script hash in a CSP meta tag
      // instead of weakening script-src with unsafe-inline. Caddy supplies the
      // header-only frame-ancestors directive at the production edge.
      csp: {
        mode: 'hash',
        directives: {
          'default-src': ['self'],
          'base-uri': ['none'],
          'object-src': ['none'],
          'form-action': ['self'],
          // OpenMLS loads its audited WebAssembly module at runtime. This CSP
          // keyword permits WebAssembly compilation without enabling JavaScript
          // string evaluation (`unsafe-eval`).
          'script-src': ['self', 'wasm-unsafe-eval', 'https://challenges.cloudflare.com'],
          'style-src': ['self'],
          // SvelteKit's accessibility announcer has one framework-owned static
          // style attribute. Authorize only that exact value rather than all
          // inline styles.
          'style-src-attr': [
            'unsafe-hashes',
            'sha256-S8qMpvofolR8Mpjy4kQvEm7m1q8clzU4dfDH0AmvZjo='
          ],
          'img-src': ['self', 'data:', 'blob:', 'https:'],
          'media-src': ['self', 'blob:', 'https:'],
          // Voice rooms are authoritative on the guild's home instance. A
          // federated member therefore connects directly to that instance's
          // secure LiveKit signaling endpoint after receiving a signed grant.
          // Federated soundboard capabilities can point at any guild authority's
          // exact media.<authority> host. Runtime validation narrows each fetch.
          'connect-src': [
            'self',
            'blob:',
            'wss:',
            'https:',
            'https://challenges.cloudflare.com',
            ...(command === 'serve' && !isPreview ? developmentMedia : [])
          ],
          // Directory videos use YouTube's privacy-enhanced player. Product-page
          // code constructs this origin from a validated 11-character video ID;
          // arbitrary publisher iframe origins are never accepted.
          'frame-src': [
            'https://challenges.cloudflare.com',
            'https://www.youtube-nocookie.com',
            'https://open.spotify.com'
          ],
          'font-src': ['self', 'data:']
        }
      }
    })
  ],
  resolve: {
    dedupe: ['mediabunny'],
    alias: { $lib: fileURLToPath(new URL('./src/lib', import.meta.url)) },
    ...(process.env.VITEST ? { conditions: ['browser'] } : {})
  },
  test: {
    include: ['src/**/*.test.ts'],
    // Unit tests inspect embeds without contacting third-party iframe servers.
    environmentOptions: { happyDOM: { settings: { disableIframePageLoading: true } } }
  }
}));
