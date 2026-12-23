// @vitest-environment happy-dom
import { messageLink, selectedLink } from './messageLink';
import { describe, expect, it } from 'vitest';
import {
  customEmojiTokenFromMailto,
  mentionPresentation,
  renderMessageMarkdown,
  roleMentionPresentation,
  roleMentionTokenFromMailto,
  splitSpoilers,
  tokenizeText,
  tokenKind,
  visibleInviteContent
} from './markdown';
import { inviteReferencesInMessage } from './invites';
import type { Role } from './types';

describe('message markdown tokenization', () => {
  it('classifies immutable handles, channels, and emoji without dropping text', () => {
    expect(tokenizeText('Hi @alice@chat.example in #general :kaede:')).toEqual([
      { text: 'Hi ', kind: 'text' },
      { text: '@alice@chat.example', kind: 'mention' },
      { text: ' in ', kind: 'text' },
      { text: '#general', kind: 'channel' },
      { text: ' ', kind: 'text' },
      { text: ':kaede:', kind: 'emoji' }
    ]);
    expect(tokenKind(':wave:')).toBe('emoji');
    expect(tokenizeText('Hi <@75512661369970688@chat.example>!')).toEqual([
      { text: 'Hi ', kind: 'text' },
      { text: '<@75512661369970688@chat.example>', kind: 'mention' },
      { text: '!', kind: 'text' }
    ]);
    expect(tokenKind('<@75512661369970688>')).toBe('mention');
    expect(tokenizeText('party <:party_blob:75512661369970689@chat.example> now')).toEqual([
      { text: 'party ', kind: 'text' },
      {
        text: '<:party_blob:75512661369970689@chat.example>',
        kind: 'emoji'
      },
      { text: ' now', kind: 'text' }
    ]);
    expect(tokenKind('<a:dance:75512661369970690@chat.example>')).toBe('emoji');
    expect(tokenizeText('hello <@&75512661369970691@chat.example>')).toEqual([
      { text: 'hello ', kind: 'text' },
      { text: '<@&75512661369970691@chat.example>', kind: 'mention' }
    ]);
  });

  it('separates multiple spoilers without consuming surrounding markdown text', () => {
    expect(splitSpoilers('before ||secret|| middle ||second line\ncontinues|| after')).toEqual([
      'before ',
      '||secret||',
      ' middle ',
      '||second line\ncontinues||',
      ' after'
    ]);
  });

  it('recognizes visible invite destinations while leaving hidden or illustrative links alone', () => {
    const link = 'https://guild.example/invite/Ab12Cd34';
    const content = [
      'local.example/invite/PuBlic42',
      `[alias.example/invite/Wr0ng123](${link})`,
      '||spoiler.example/invite/Hidd3n01||',
      '`code.example/invite/C0de1234`',
      '![image.example/invite/Image123](https://picture.example/cat.jpg)'
    ].join('\n');
    expect(inviteReferencesInMessage(visibleInviteContent(content))).toEqual([
      'PuBlic42@local.example',
      'Ab12Cd34@guild.example'
    ]);
    expect(
      inviteReferencesInMessage(visibleInviteContent(`Example <script>${link}</script>`))
    ).toEqual([]);
    expect(inviteReferencesInMessage(visibleInviteContent(`<em>Join us</em> ${link}`))).toEqual([
      'Ab12Cd34@guild.example'
    ]);
  });

  it('keeps an unresolved explicit mention actionable by ref without exposing its fake handle', () => {
    const mention = mentionPresentation(
      '<@42@remote.example>',
      [
        {
          id: '42',
          origin_domain: 'remote.example',
          username: 'history_deadbeef',
          display_name: null,
          avatar_hash: null,
          handle: 'history_deadbeef@remote.example',
          profile_resolved: false
        }
      ],
      'local.example'
    );

    expect(mention.text).toContain('remote.example');
    expect(mention.userRef).toBe('42@remote.example');
    expect(mention.userHandle).toBeUndefined();
    expect(mention.title).toContain('remote.example');
    expect(JSON.stringify(mention)).not.toContain('history_deadbeef');
  });

  it('renders a role mention with that role’s explicit color', () => {
    const role: Role = {
      id: '75512661369970691',
      origin_domain: 'chat.example',
      guild_id: '1',
      guild_domain: 'chat.example',
      name: 'Moderators',
      color: 0x8b5cf6,
      permissions: '0',
      position: 4,
      hoist: false,
      mentionable: true
    };

    const rendered = roleMentionPresentation('<@&75512661369970691@chat.example>', [role]);

    expect(rendered.text).toBe('@Moderators');
    expect(rendered.color).toBe('#8b5cf6');
  });

  it('reconstructs role tokens split apart by Markdown email autolinking', () => {
    expect(roleMentionTokenFromMailto('<@&', '83676044829147136@kaede.chat', '>')).toBe(
      '<@&83676044829147136@kaede.chat>'
    );
    expect(roleMentionTokenFromMailto('<@', '83676044829147136@kaede.chat', '>')).toBeUndefined();
  });

  it('reconstructs custom emoji split apart by Markdown email autolinking', () => {
    expect(
      customEmojiTokenFromMailto('<:cat_gun:', '85903466177765376@kaede.chat', '> after')
    ).toBe('<:cat_gun:85903466177765376@kaede.chat>');
    expect(
      customEmojiTokenFromMailto('before <a:party:', '85903466177765376@kaede.chat', '>')
    ).toBe('<a:party:85903466177765376@kaede.chat>');
    expect(customEmojiTokenFromMailto('<:x:', '85903466177765376@kaede.chat', '>')).toBeUndefined();
  });

  it('marks emoji-only custom emoji messages as jumbo and keeps inline ones normal', () => {
    const token = '<:cat_gun:85903466177765376@kaede.chat>';
    const single = document.createElement('div');
    single.innerHTML = renderMessageMarkdown(token);
    expect(single.querySelectorAll('img.chat-custom-emoji.chat-custom-emoji-jumbo')).toHaveLength(
      1
    );

    const multiple = document.createElement('div');
    multiple.innerHTML = renderMessageMarkdown(`${token} ${token}\n${token}`);
    expect(multiple.querySelectorAll('img.chat-custom-emoji.chat-custom-emoji-jumbo')).toHaveLength(
      3
    );

    const inline = document.createElement('div');
    inline.innerHTML = renderMessageMarkdown(`nice ${token}`);
    expect(inline.querySelectorAll('img.chat-custom-emoji')).toHaveLength(1);
    expect(inline.querySelectorAll('.chat-custom-emoji-jumbo')).toHaveLength(0);

    const formatted = document.createElement('div');
    formatted.innerHTML = renderMessageMarkdown(`**${token}**`);
    expect(formatted.querySelectorAll('img.chat-custom-emoji')).toHaveLength(1);
    expect(formatted.querySelectorAll('.chat-custom-emoji-jumbo')).toHaveLength(0);

    const spoilered = document.createElement('div');
    spoilered.innerHTML = renderMessageMarkdown(`||${token}||`);
    expect(spoilered.querySelectorAll('.chat-spoiler')).toHaveLength(1);
    expect(spoilered.querySelectorAll('.chat-custom-emoji-jumbo')).toHaveLength(0);

    const tooMany = document.createElement('div');
    tooMany.innerHTML = renderMessageMarkdown(Array.from({ length: 28 }, () => token).join(' '));
    expect(tooMany.querySelectorAll('img.chat-custom-emoji')).toHaveLength(28);
    expect(tooMany.querySelectorAll('.chat-custom-emoji-jumbo')).toHaveLength(0);
  });
});

describe('chat formatting', () => {
  it('distinguishes italic, bold, underline and strike, including combined styles', () => {
    const html = renderMessageMarkdown('*one* _two_ **three** __four__ ~~five~~ __***six***__');
    expect(html).toContain(
      '<em>one</em> <em>two</em> <strong>three</strong> <u>four</u> <del>five</del>'
    );
    expect(html).toContain('<u><em><strong>six</strong></em></u>');
  });

  it('limits subtext and single quotes to their lines and continues >>> through blank lines', () => {
    const root = document.createElement('div');
    root.innerHTML = renderMessageMarkdown('intro\n-# *note*\n> first\nplain\n>>> rest\n\nlast');
    expect(root.querySelector('small em')?.textContent).toBe('note');
    expect([...root.querySelectorAll('blockquote')].map((q) => q.textContent?.trim())).toEqual([
      'first',
      'rest\nlast'
    ]);
  });

  it('keeps formatted spoilers together and leaves code and escapes literal', () => {
    const root = document.createElement('div');
    root.innerHTML = renderMessageMarkdown(
      '||**hidden** [link](https://example.org)|| \x60__literal__\x60 \\*plain\\*\n\x60\x60\x60\n-# text\n>>> example\n\x60\x60\x60'
    );
    expect(root.querySelector('.chat-spoiler strong')?.textContent).toBe('hidden');
    expect(root.querySelector('.chat-spoiler a')?.textContent).toBe('link');
    expect(root.querySelector('code')?.textContent).toBe('__literal__');
    expect(root.querySelector('pre')?.textContent).toContain('-# text\n>>> example');
    expect(root.querySelector('em, u, small, blockquote')).toBeNull();
  });
});

it('keeps paragraph and header boundaries covered while leaving code literal', () => {
  const root = document.createElement('div');
  root.innerHTML = renderMessageMarkdown(
    '||first\n\n# second\n> third||\n\n```js\n||unchanged||\n```'
  );
  expect([...root.querySelectorAll('.chat-spoiler')].map((s) => s.textContent)).toEqual([
    'first',
    '# second',
    '> third'
  ]);
  expect(root.querySelector('pre code[data-language=js]')?.textContent?.trim()).toBe(
    '||unchanged||'
  );
});

it('renders chat headings, references and timestamps without interpreting tokens in code', () => {
  const root = document.createElement('div');
  root.innerHTML = renderMessageMarkdown(
    'intro\n# Big\n## Medium\n### Small\n#### plain\n>nospace\n~single~\n<#123> </poll start:25> <t:1618953630:R> `<t:1618953630>`'
  );
  expect([...root.querySelectorAll('h1,h2,h3')].map((h) => h.textContent)).toEqual([
    'Big',
    'Medium',
    'Small'
  ]);
  expect(root.querySelector('h4,blockquote,del')).toBeNull();
  expect(root.querySelectorAll('[data-reference]')).toHaveLength(2);
  expect(root.querySelectorAll('time')).toHaveLength(1);
  expect(root.querySelector('code')?.textContent).toBe('<t:1618953630>');
});

describe('composer links', () => {
  it('round trips a label with brackets and a destination with parentheses', () => {
    const url = 'https://example.com/docs_(v2)?a=1&b=2';
    const markup = messageLink('Guide [v2]', url)!;
    const root = document.createElement('div');
    root.innerHTML = renderMessageMarkdown('See ' + markup);
    const link = root.querySelector('a');
    expect(link?.textContent).toBe('Guide [v2]');
    expect(link?.getAttribute('href')).toBe('https://example.com/docs_%28v2%29?a=1&b=2');
    expect(link?.title).toBe(link?.getAttribute('href'));
    expect(selectedLink('See ' + markup, 5, 10)).toMatchObject({
      from: 4,
      to: 4 + markup.length,
      label: 'Guide [v2]'
    });
    expect(selectedLink('See ' + markup, 0, 10)).toBeUndefined();
    expect(selectedLink('See guide ', 3, 10)).toMatchObject({ from: 4, to: 9, label: 'guide' });
  });
  it('rejects invalid, non-web and credential-bearing URLs', () => {
    for (const url of ['javascript:alert(1)', 'https://me@host.com', 'https://', 'not a url']) {
      expect(messageLink('guide', url)).toBeUndefined();
    }
  });
});
