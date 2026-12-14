import { translate } from '$lib/ui/locale';
import { canonicalReactionEmoji } from './reactions';
import { entityRef, parseCanonicalEntityRef } from './refs';
import type { CompletionOption } from './completion';
import type { Role } from './types';

export type EmojiCategory =
  | 'people'
  | 'nature'
  | 'food'
  | 'activity'
  | 'travel'
  | 'objects'
  | 'symbols'
  | 'flags';

export interface EmojiOption {
  value: string;
  name: string;
  shortcode: string;
  keywords: string[];
  category: EmojiCategory;
}

export interface CustomEmojiOption {
  id: string;
  origin_domain: string;
  name: string;
  url: string;
  /** Stable wire-format token to insert into the message composer. */
  value: string;
  animated?: boolean;
  guild_id: string;
  guild_domain: string;
  guild_name?: string;
  guild_icon_hash?: string | null;
}

export interface CustomEmojiGroup {
  key: string;
  name: string;
  emojis: CustomEmojiOption[];
}

export function groupCustomEmojis(emojis: CustomEmojiOption[]): CustomEmojiGroup[] {
  const groups = new Map<string, CustomEmojiGroup>();
  for (const emoji of emojis) {
    const key = `${emoji.guild_id}@${emoji.guild_domain.toLowerCase()}`;
    let group = groups.get(key);
    if (!group) {
      group = {
        key,
        name: emoji.guild_name?.trim() || emoji.guild_domain,
        emojis: []
      };
      groups.set(key, group);
    }
    group.emojis.push(emoji);
  }
  return [...groups.values()];
}

export function customEmojiToken(emoji: {
  id: string;
  origin_domain: string;
  name: string;
  animated?: boolean;
}): string {
  return (
    canonicalReactionEmoji(
      `<${emoji.animated ? 'a' : ''}:${emoji.name}:${emoji.id}@${emoji.origin_domain}>`
    ) ?? ''
  );
}

export function customEmojiUrl(id: string, domain: string, variant = 'thumbnail_128'): string {
  const canonicalDomain = domain.toLowerCase().replace(/\.+$/u, '');
  const ref = parseCanonicalEntityRef(`${id}@${canonicalDomain}`);
  if (!ref) return '';
  const safeVariant =
    variant === 'original' || variant === 'thumbnail_512' ? variant : 'thumbnail_128';
  const localDomain = typeof window === 'undefined' ? '' : window.location.hostname.toLowerCase();
  const path = `/media/emojis/${ref.id}/${safeVariant}`;
  return ref.origin_domain === localDomain ? path : `https://${ref.origin_domain}${path}`;
}

interface EmojiRecord {
  emoji: string;
  label: string;
  tags?: string[];
  group?: number;
  order?: number;
  skins?: EmojiRecord[];
}

const groupCategories: Record<number, EmojiCategory> = {
  0: 'people',
  1: 'people',
  2: 'people',
  3: 'nature',
  4: 'food',
  5: 'travel',
  6: 'activity',
  7: 'objects',
  8: 'symbols',
  9: 'flags'
};

export const emojiCategories: Array<{ id: EmojiCategory; label: string; icon: string }> = [
  { id: 'people', label: 'Smileys & people', icon: '😀' },
  { id: 'nature', label: 'Animals & nature', icon: '🐻' },
  { id: 'food', label: 'Food & drink', icon: '🍕' },
  { id: 'activity', label: 'Activities', icon: '🎮' },
  { id: 'travel', label: 'Travel & places', icon: '🚀' },
  { id: 'objects', label: 'Objects', icon: '💡' },
  { id: 'symbols', label: 'Symbols', icon: '✨' },
  { id: 'flags', label: 'Flags', icon: '🏳️' }
];

let emojiPromise: Promise<EmojiOption[]> | undefined;

function makeOption(record: EmojiRecord, inheritedTags: string[] = []): EmojiOption | undefined {
  const category = record.group === undefined ? undefined : groupCategories[record.group];
  if (!category || !record.emoji) return undefined;

  return {
    value: record.emoji,
    name: record.label.toLowerCase(),
    shortcode: record.label
      .toLowerCase()
      .replace(/[^a-z0-9+_-]+/g, '_')
      .replace(/^_+|_+$/g, ''),
    keywords: [...new Set([record.label, ...inheritedTags, ...(record.tags ?? [])])].map(
      (keyword) => keyword.toLowerCase()
    ),
    category
  };
}

function mapEmojiData(records: EmojiRecord[]): EmojiOption[] {
  const options: EmojiOption[] = [];
  const seen = new Set<string>();

  for (const record of [...records].sort((left, right) => (left.order ?? 0) - (right.order ?? 0))) {
    const variants = [record, ...(record.skins ?? [])];
    for (const variant of variants) {
      if (seen.has(variant.emoji)) continue;
      const option = makeOption(variant, record.tags);
      if (!option) continue;
      seen.add(variant.emoji);
      options.push(option);
    }
  }

  return options;
}

/** Load the full Unicode/CLDR emoji catalog only when the picker is opened. */
export function loadUnicodeEmojis(): Promise<EmojiOption[]> {
  emojiPromise ??= import('emojibase-data/en/data.json').then(({ default: records }) =>
    mapEmojiData(records as EmojiRecord[])
  );
  return emojiPromise;
}

function emojiSearchScore(emoji: EmojiOption, needle: string): number {
  if (!needle) return 3;
  if (emoji.shortcode === needle) return 0;
  if (emoji.shortcode.startsWith(needle)) return 1;
  if (emoji.keywords.some((keyword) => keyword === needle || keyword.startsWith(needle))) return 2;
  if (
    emoji.shortcode.includes(needle) ||
    emoji.name.includes(needle) ||
    emoji.keywords.some((keyword) => keyword.includes(needle))
  )
    return 3;
  return Number.POSITIVE_INFINITY;
}

export function unicodeEmojiCompletions(
  emojis: EmojiOption[],
  query: string,
  limit = 40
): CompletionOption[] {
  const needle = query.trim().toLocaleLowerCase();
  return emojis
    .map((emoji, index) => ({ emoji, index, score: emojiSearchScore(emoji, needle) }))
    .filter((item) => Number.isFinite(item.score))
    .sort((left, right) => left.score - right.score || left.index - right.index)
    .slice(0, limit)
    .map(({ emoji }) => ({
      value: emoji.value,
      label: `:${emoji.shortcode}:`,
      detail: emoji.name,
      emoji: emoji.value,
      kind: 'unicode-emoji' as const
    }));
}

export interface EmojiRoleRulesInput {
  roles?: readonly string[];
  denied_roles?: readonly string[];
}

export interface EmojiRoleDraft {
  roles: string[];
  denied_roles: string[];
}

export interface EmojiRoleGuildContext {
  id: string;
  origin_domain: string;
  roles?: readonly Role[];
}

export function emojiEveryoneRef(
  guild: Pick<EmojiRoleGuildContext, 'id' | 'origin_domain'>
): string {
  return `${guild.id}@${guild.origin_domain}`;
}

export function isEmojiEveryoneAllowed(
  guild: Pick<EmojiRoleGuildContext, 'id' | 'origin_domain'>,
  rule: EmojiRoleRulesInput
): boolean {
  const everyoneRef = emojiEveryoneRef(guild);
  return (rule.roles?.length ?? 0) === 0 && !(rule.denied_roles ?? []).includes(everyoneRef);
}

export function isEmojiRoleAllowed(
  guild: Pick<EmojiRoleGuildContext, 'id' | 'origin_domain'>,
  roleRef: string,
  rule: EmojiRoleRulesInput
): boolean {
  const everyoneAllowed = isEmojiEveryoneAllowed(guild, rule);
  if (roleRef === emojiEveryoneRef(guild)) return everyoneAllowed;
  if (everyoneAllowed) return !(rule.denied_roles ?? []).includes(roleRef);
  return (rule.roles ?? []).includes(roleRef);
}

export function canonicalizeEmojiRoleRules(
  guild: EmojiRoleGuildContext,
  rule: EmojiRoleRulesInput
): EmojiRoleDraft {
  const everyoneRef = emojiEveryoneRef(guild);
  if (isEmojiEveryoneAllowed(guild, rule)) {
    return { roles: [], denied_roles: [...new Set(rule.denied_roles)].sort() };
  }
  const allowed = new Set(rule.roles);
  allowed.delete(everyoneRef);
  return { roles: [...allowed].sort(), denied_roles: [everyoneRef] };
}

export function setEmojiRoleAllowed(
  guild: EmojiRoleGuildContext,
  current: EmojiRoleRulesInput,
  targetRoleRef: string,
  allowed: boolean
): EmojiRoleDraft {
  const everyoneRef = emojiEveryoneRef(guild);
  const nextEveryoneAllowed =
    targetRoleRef === everyoneRef ? allowed : isEmojiEveryoneAllowed(guild, current);
  const customRoleRefs = new Set<string>();
  for (const role of guild.roles ?? []) {
    if (role.id !== guild.id) customRoleRefs.add(entityRef(role));
  }
  for (const ref of current.roles ?? []) {
    if (ref !== everyoneRef) customRoleRefs.add(ref);
  }
  for (const ref of current.denied_roles ?? []) {
    if (ref !== everyoneRef) customRoleRefs.add(ref);
  }

  const isNextAllowed = (ref: string) =>
    ref === targetRoleRef ? allowed : isEmojiRoleAllowed(guild, ref, current);

  if (nextEveryoneAllowed) {
    return {
      roles: [],
      denied_roles: [...customRoleRefs].filter((ref) => !isNextAllowed(ref)).sort()
    };
  }

  return {
    roles: [...customRoleRefs].filter((ref) => isNextAllowed(ref)).sort(),
    denied_roles: [everyoneRef]
  };
}

export function emojiRoleRulesEqual(
  guild: EmojiRoleGuildContext,
  left: EmojiRoleRulesInput,
  right: EmojiRoleRulesInput
): boolean {
  const canonicalLeft = canonicalizeEmojiRoleRules(guild, left);
  const canonicalRight = canonicalizeEmojiRoleRules(guild, right);
  return (
    JSON.stringify(canonicalLeft.roles) === JSON.stringify(canonicalRight.roles) &&
    JSON.stringify(canonicalLeft.denied_roles) === JSON.stringify(canonicalRight.denied_roles)
  );
}

export function sortEmojiPermissionRoles(guild: EmojiRoleGuildContext): Role[] {
  return [...(guild.roles ?? [])].sort((left, right) => {
    const leftEveryone = left.id === guild.id;
    const rightEveryone = right.id === guild.id;
    if (leftEveryone !== rightEveryone) return leftEveryone ? -1 : 1;
    if (left.position !== right.position) return right.position - left.position;
    try {
      const leftId = BigInt(left.id);
      const rightId = BigInt(right.id);
      return leftId === rightId ? 0 : leftId < rightId ? -1 : 1;
    } catch {
      return left.id.localeCompare(right.id);
    }
  });
}

export function summarizeEmojiRoleAccess(
  guild: EmojiRoleGuildContext,
  rule: EmojiRoleRulesInput,
  t: typeof translate = translate
): string {
  const canonical = canonicalizeEmojiRoleRules(guild, rule);
  const everyone = isEmojiEveryoneAllowed(guild, canonical);
  const exceptions = everyone ? canonical.denied_roles : canonical.roles;
  if (!exceptions.length) return t(everyone ? 'emoji_everyone_allowed' : 'emoji_nobody_allowed');
  if (exceptions.length === 1) {
    const role = guild.roles?.find((item) => entityRef(item) === exceptions[0]);
    if (role) return t(everyone ? 'emoji_role_disabled' : 'emoji_only_role', { role: role.name });
  }
  return t(everyone ? 'emoji_roles_disabled' : 'emoji_roles_allowed', { count: exceptions.length });
}
