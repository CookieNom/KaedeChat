// @vitest-environment happy-dom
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
