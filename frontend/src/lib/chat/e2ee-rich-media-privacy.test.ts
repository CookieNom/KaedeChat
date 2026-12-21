// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, tick } from 'svelte';
import { createClassComponent } from 'svelte/legacy';
import RichEmbed from '$lib/components/RichEmbed.svelte';
import MessageComponents from '$lib/components/MessageComponents.svelte';
import MessageRow from '$lib/components/MessageRow.svelte';
import ForwardedMessage from '$lib/components/ForwardedMessage.svelte';
import EphemeralInteractionTray from '$lib/components/EphemeralInteractionTray.svelte';
import {
  interactionResponses,
  type InteractionRequestContext
} from './interaction-responses.svelte';
import type { Message } from './types';
import { desktopDiagnostics } from '$lib/platform/diagnostics.svelte';
const calls = vi.hoisted(() => ({ api: vi.fn(), media: vi.fn(), decrypt: vi.fn() }));
vi.mock('$lib/api/client', async (original) => ({
  ...(await original<typeof import('$lib/api/client')>()),
  api: calls.api
}));
vi.mock('$lib/media/authenticated', async (original) => ({
  ...(await original<typeof import('$lib/media/authenticated')>()),
  authenticatedMedia: calls.media
}));
vi.mock('$lib/e2ee/media', async (original) => ({
  ...(await original<typeof import('$lib/e2ee/media')>()),
  downloadEncryptedFile: calls.decrypt
}));
let component: ReturnType<typeof createClassComponent> | undefined;
const urls = ['author', 'image', 'thumbnail', 'footer'].map(
  (part) => `https://external.example/${part}.png`
);
const embed = {
  author: { name: 'Author', icon_url: urls[0] },
  image: { url: urls[1] },
  thumbnail: { url: urls[2] },
  footer: { text: 'Footer', icon_url: urls[3] }
};
const layout = {
  type: 12 as const,
  items: [{ media: { url: urls[1] }, description: 'Authored image' }]
};
const message = {
  id: '3',
  origin_domain: 'chat.example',
  channel_id: '2',
  channel_domain: 'chat.example',
  content: '',
  flags: 0,
  message_type: 0,
  created_at: '2026-01-01T00:00:00Z',
  edited_at: null,
  author: {
    id: '7',
    origin_domain: 'chat.example',
    username: 'author',
    display_name: null,
    avatar_hash: null
  },
  attachments: [],
  embeds: [embed],
  components: [layout],
  sticker_items: [],
  reactions: []
} as unknown as Message;
const previews = () => calls.api.mock.calls.filter(([path]) => path === '/link-previews');
beforeEach(() => {
  calls.api.mockReset().mockImplementation(async (path, options) =>
    path === '/link-previews'
      ? {
          url: JSON.parse(options.body).url,
          media_url: `/api/v1/link-previews/media/${encodeURIComponent(JSON.parse(options.body).url)}`,
          media_type: 'image'
        }
      : { source_channel_ref: '2@chat.example', source_message_ref: '3@chat.example' }
  );
  calls.media.mockClear();
  calls.decrypt.mockClear();
});
afterEach(() => {
  component?.$destroy();
  component = undefined;
  document.body.replaceChildren();
  interactionResponses.reset();
});
const noExternalActivity = () => {
  expect(previews()).toEqual([]);
  expect(document.querySelector('img[src], video[src], audio[src], iframe[src]')).toBeNull();
  expect(calls.media).not.toHaveBeenCalled();
  expect(calls.decrypt).not.toHaveBeenCalled();
};
it('distinguishes an empty row from a rejected attachment in opt-in desktop logs without leaking content', async () => {
  const invoke = vi.fn();
  vi.stubGlobal('__TAURI__', { core: { invoke } });
  const enabled = vi.spyOn(desktopDiagnostics, 'enabled', 'get').mockReturnValue(false);
  const empty = { ...message, embeds: [], components: [] };
  const rejected = {
    ...empty,
    content: 'private caption',
    attachments: [
      {
        id: '8',
        origin_domain: 'chat.example',
        filename: 'private.png',
        content_type: 'image/png',
        size: 40,
        width: null,
        height: null,
        blurhash: null,
        variants: {},
        scan_status: 'rejected' as const
      }
    ]
  };
  try {
    component = createClassComponent({
      component: MessageRow,
      target: document.body,
      props: { message: { ...empty, id: '1' } }
    });
    flushSync();
    enabled.mockReturnValue(true);
    for (const next of [
      empty,
      rejected,
      empty,
      rejected,
      { ...rejected, id: '9', e2ee: {}, e2ee_verified: true, decrypted_content: 'private' }
    ]) {
      component.$set({ message: next });
      await tick();
    }
    await desktopDiagnostics.flush();
    const batch = invoke.mock.calls.find(
      ([command]) => command === 'native_diagnostics_record'
    )?.[1];
    expect(
      batch?.events.map(({ name, data }: { name: string; data: unknown }) => ({ name, data }))
    ).toEqual([
      {
        name: 'attachment.empty_message',
        data: { message_id: '3', encrypted: false, attachment_count: 0 }
      },
      {
        name: 'attachment.rejected',
        data: {
          message_id: '3',
          encrypted: false,
          attachment_count: 1,
          attachment_id: '8',
          scan_status: 'rejected',
          content_type: 'image/png',
          size_bytes: 40,
          width: null,
          height: null
        }
      },
      {
        name: 'attachment.rejected',
        data: { message_id: '9', encrypted: true, attachment_count: 1 }
      }
    ]);
  } finally {
    enabled.mockRestore();
    vi.unstubAllGlobals();
    desktopDiagnostics.dispose();
  }
});

describe('encrypted rich media privacy', () => {
  it('loads only the selected invitation and requests consent again for another message or edit', async () => {
    const decrypted = {
      ...message,
      e2ee: {},
      e2ee_verified: true,
      content: 'https://forged.example/invite/Ab12Cd34',
      decrypted_content: [
        'https://guild.example/invite/Ab12Cd34',
        'https://home.example/applications/123%40apps.example/install/weather',
        '||Join https://spoiler.example/invite/Hidd3n01 ||',
        'https://example.org/article'
      ].join('\n'),
      embeds: [],
      components: []
    };
    calls.api.mockImplementation(async (path) => {
      if (path === '/invites/Ab12Cd34%40guild.example')
        return {
          guild: { name: 'Garden', origin_domain: 'guild.example', icon_hash: 'a'.repeat(64) },
          channel_id: null
        };
      if (path === '/bot-invites/123%40apps.example/weather')
        return {
          application: {
            name: 'Weather',
            origin_domain: 'apps.example',
            bot_user: { avatar_hash: 'b'.repeat(64), origin_domain: 'apps.example' }
          },
          template: { name: 'Forecast', scopes: [], e2ee_mode: 'disabled' }
        };
      throw new Error(`Unexpected request: ${path}`);
    });
    component = createClassComponent({
      component: MessageRow,
      target: document.body,
      props: { message: decrypted }
    });
    flushSync();
    const prompts = () => [...document.querySelectorAll<HTMLElement>('.invite-prompt')];
    expect(prompts()).toHaveLength(2);
    expect(prompts()[0].textContent).toContain('guild.example');
    expect(prompts()[1].textContent).toContain('apps.example');
    for (const card of prompts()) {
      card.dispatchEvent(new MouseEvent('mouseover', { bubbles: true }));
      card.querySelector('button')!.focus();
    }
    await tick();
    expect(calls.api).not.toHaveBeenCalled();
    noExternalActivity();
    prompts()[0].querySelector('button')!.click();
    await vi.waitFor(() =>
      expect(document.querySelector('.invite-join')?.textContent).toContain('Join')
    );
    expect(prompts()).toHaveLength(1);
    expect(calls.api.mock.calls).toEqual([['/invites/Ab12Cd34%40guild.example']]);
    prompts()[0].querySelector('button')!.click();
    await vi.waitFor(() =>
      expect(document.querySelector('.bot-invite')?.textContent).toContain('Weather')
    );
    expect(calls.api.mock.calls).toEqual([
      ['/invites/Ab12Cd34%40guild.example'],
      ['/bot-invites/123%40apps.example/weather']
    ]);
    noExternalActivity();
    calls.api.mockClear();
    const second = { ...decrypted, id: '4' };
    component.$set({ message: second });
    await tick();
    expect(prompts()).toHaveLength(2);
    expect(calls.api).not.toHaveBeenCalled();
    prompts()[1].querySelector('button')!.click();
    await vi.waitFor(() =>
      expect(document.querySelector('.bot-invite')?.textContent).toContain('Weather')
    );
    calls.api.mockClear();
    component.$set({
      message: { ...second, decrypted_content: second.decrypted_content + '\nEdit' }
    });
    await tick();
    expect(prompts()).toHaveLength(2);
    expect(calls.api).not.toHaveBeenCalled();
  });

  it('suppresses encrypted invitations in unavailable messages and preserves automatic plaintext invitations', async () => {
    const content = 'https://guild.example/invite/Publ1c02';
    const encrypted = {
      ...message,
      e2ee: {},
      e2ee_verified: true,
      decrypted_content: content,
      embeds: [],
      components: []
    };
    component = createClassComponent({
      component: MessageRow,
      target: document.body,
      props: { message: { ...encrypted, e2ee_verified: false } }
    });
    flushSync();
    expect(document.querySelector('.invite-prompt')).toBeNull();
    for (const restricted of [
      { flags: 4 },
      { safety_hidden: true },
      { content_unavailable: true },
      { deleted_at: message.created_at }
    ]) {
      component.$set({ message: { ...encrypted, ...restricted } });
      await tick();
      expect(document.querySelector('.invite-prompt')).toBeNull();
    }
    expect(calls.api).not.toHaveBeenCalled();
    calls.api.mockRejectedValue(new Error('Invite no longer available'));
    component.$set({ message: { ...message, content, embeds: [], components: [] } });
    await vi.waitFor(() =>
      expect(document.querySelector('.invite-embed.unavailable')).not.toBeNull()
    );
    expect(calls.api.mock.calls).toEqual([['/invites/Publ1c02%40guild.example']]);
  });

  it('shows Spotify only for unencrypted messages with previews enabled', async () => {
    const content = 'https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl?si=tracking';
    const spotifyMessage = { ...message, content, embeds: [], components: [] };
    component = createClassComponent({
      component: MessageRow,
      target: document.body,
      props: { message: spotifyMessage }
    });
    flushSync();
    await tick();
    expect(document.querySelector('iframe')?.src).toBe(
      'https://open.spotify.com/embed/track/11dFghVXANMlKmJXsNCbNl'
    );
    expect(previews()).toEqual([]);
    component.$set({ message: { ...spotifyMessage, flags: 4 } });
    await tick();
    noExternalActivity();
    component.$set({
      message: { ...spotifyMessage, e2ee: {}, e2ee_verified: true, decrypted_content: content }
    });
    await tick();
    expect(document.body.textContent).toContain(content);
    noExternalActivity();
  });
  it('gates every automatic embed preview behind the external-media policy', async () => {
    component = createClassComponent({
      component: RichEmbed,
      target: document.body,
      props: { embed, allowExternalMedia: false }
    });
    flushSync();
    await tick();
    noExternalActivity();
    expect(
      Array.from(document.querySelectorAll('a'))
        .map((a) => a.href)
        .sort()
    ).toEqual([...urls].sort());
    component.$set({ allowExternalMedia: true });
    await tick();
    await vi.waitFor(() => expect(calls.media).toHaveBeenCalledTimes(4));
    expect(document.querySelectorAll('img')).toHaveLength(4);
    expect(
      previews()
        .map(([, options]) => JSON.parse(options.body).url)
        .sort()
    ).toEqual([...urls].sort());
    calls.api.mockClear();
    calls.media.mockClear();
    component.$set({ allowExternalMedia: false });
    await tick();
    noExternalActivity();
  });
  it('never auto-loads authored V2 media while the policy is disabled', async () => {
    component = createClassComponent({
      component: MessageComponents,
      target: document.body,
      props: { components: [layout], channel: '2@chat.example', allowExternalMedia: false }
    });
    flushSync();
    await tick();
    noExternalActivity();
    expect(document.querySelector('a')?.href).toBe(urls[1]);
    component.$set({ allowExternalMedia: true });
    await tick();
    expect(document.querySelector('img')?.src).toBe(urls[1]);
    component.$set({ allowExternalMedia: false });
    await tick();
    noExternalActivity();
  });
  it('passes a fail-closed policy through messages, forwards, and private responses', async () => {
    component = createClassComponent({
      component: MessageRow,
      target: document.body,
      props: {
        message: {
          ...message,
          e2ee: {},
          e2ee_verified: false,
          decrypted_content: 'Untrusted plaintext'
        }
      }
    });
    flushSync();
    await tick();
    noExternalActivity();
    expect(document.body.textContent).not.toContain('Untrusted plaintext');
    component.$set({
      message: {
        ...message,
        e2ee: {},
        e2ee_verified: true,
        decrypted_content: 'Verified plaintext'
      }
    });
    await tick();
    expect(document.body.textContent).toContain('Verified plaintext');
    expect(document.querySelector(`a[href="${urls[1]}"]`)).not.toBeNull();
    noExternalActivity();
    component.$destroy();
    document.body.replaceChildren();
    component = createClassComponent({
      component: ForwardedMessage,
      target: document.body,
      props: {
        message: {
          ...message,
          message_snapshots: [
            {
              message: {
                ...message,
                embeds: [embed],
                components: [layout],
                sticker_items: [],
                attachments: []
              }
            }
          ]
        },
        allowExternalMedia: false,
        allowEncryptedManifests: false
      }
    });
    flushSync();
    await tick();
    expect(document.querySelector(`a[href="${urls[1]}"]`)).not.toBeNull();
    noExternalActivity();
    component.$destroy();
    document.body.replaceChildren();
    interactionResponses.contexts['10@chat.example'] = {
      channelRef: '2@chat.example',
      applicationRef: '11@chat.example',
      e2ee: {}
    } as InteractionRequestContext;
    interactionResponses.byResponse['12@chat.example'] = {
      interaction_id: '10',
      interaction_ref: '10@chat.example',
      response_ref: '12@chat.example',
      ephemeral: true,
      callback_type: 4,
      data: { embeds: [embed], components: [layout] }
    };
    component = createClassComponent({
      component: EphemeralInteractionTray,
      target: document.body,
      props: { channelRef: '2@chat.example' }
    });
    flushSync();
    await tick();
    expect(document.querySelector('[aria-label="Private bot responses"]')).not.toBeNull();
    expect(document.querySelector(`a[href="${urls[1]}"]`)).not.toBeNull();
    noExternalActivity();
  });
});

it('shows only verified plaintext in encrypted pins', async () => {
  const { default: PinnedMessagesPanel } =
    await import('$lib/components/PinnedMessagesPanel.svelte');
  component = createClassComponent({
    component: PinnedMessagesPanel,
    target: document.body,
    props: {
      messages: [
        {
          ...message,
          e2ee: {},
          content: 'forged',
          decrypted_content: 'secret',
          e2ee_verified: false
        }
      ],
      onClose: () => {},
      onJump: () => {}
    }
  });
  flushSync();
  expect(document.body.textContent).not.toContain('forged');
  expect(document.body.textContent).not.toContain('secret');
  component.$set({
    messages: [
      { ...message, e2ee: {}, content: 'forged', decrypted_content: 'secret', e2ee_verified: true }
    ]
  });
  flushSync();
  expect(document.body.textContent).toContain('secret');
  expect(document.body.textContent).not.toContain('forged');
});

it('does not request link previews or invite cards from plaintext spoilers', async () => {
  component = createClassComponent({
    component: MessageRow,
    target: document.body,
    props: {
      message: {
        ...message,
        embeds: [],
        components: [],
        content: '||https://hidden.example/path\n\nhttps://hidden.example/invite/Ab12Cd34||'
      }
    }
  });
  flushSync();
  await tick();
  expect(document.querySelectorAll('.chat-spoiler')).toHaveLength(2);
  expect(calls.api).not.toHaveBeenCalled();
});
