import type { FederatedIdentity } from './refs';
import type { GuildMemberSummary, Message, Role } from './types';
import type { RichMessageMentionIntent } from '$lib/e2ee/client';

type LooseIdentityRef =
  | FederatedIdentity
  | { id: string; origin_domain?: string; domain?: string }
  | string;

function matchesIdentityRef(ref: LooseIdentityRef, user: FederatedIdentity): boolean {
  if (typeof ref === 'string') {
    return ref === `${user.id}@${user.origin_domain}`;
  }
  if (!ref || typeof ref !== 'object') return false;
  const domain =
    'origin_domain' in ref && typeof ref.origin_domain === 'string'
      ? ref.origin_domain
      : 'domain' in ref && typeof ref.domain === 'string'
        ? ref.domain
        : undefined;
  return ref.id === user.id && domain === user.origin_domain;
}

/** Use the delivered recipients, including opt-in reply pings without an @ in the text. */
export function isMentionRecipient(message: Message, user: FederatedIdentity): boolean {
  // Older gateway events may encode an empty list as {}.
  return (
    Array.isArray(message.mention_user_refs) &&
    message.mention_user_refs.some((ref) => matchesIdentityRef(ref, user))
  );
}

export function hasReplyReference(message: Message): boolean {
  return (
    message.message_type !== 21 &&
    Boolean(
      message.referenced_message_id ||
      message.message_reference?.message_id ||
      message.referenced_message
    )
  );
}

export function isPingedReply(message: Message, user: FederatedIdentity | null): boolean {
  return Boolean(
    user &&
    hasReplyReference(message) &&
    (message.author_id !== user.id || message.author_domain !== user.origin_domain) &&
    isMentionRecipient(message, user)
  );
}

interface MentionableUser {
  id: string;
  origin_domain: string;
  username: string;
  handle: string;
}

const mentionTokenCharacter = /[a-z0-9_.@-]/i;

function hasTokenEndBoundary(content: string, offset: number): boolean {
  const after = content[offset];
  if (after === undefined || !mentionTokenCharacter.test(after)) return true;
  // A final period is normally sentence punctuation; a period followed by a
  // token character is still part of a longer username or federated handle.
  return after === '.' && !mentionTokenCharacter.test(content[offset + 1] ?? '');
}

function containsMentionToken(content: string, token: string): boolean {
  const haystack = content.toLowerCase();
  const needle = token.toLowerCase();
  let offset = haystack.indexOf(needle);
  while (offset >= 0) {
    const before = haystack[offset - 1];
    if (
      (before === undefined || !mentionTokenCharacter.test(before)) &&
      hasTokenEndBoundary(haystack, offset + needle.length)
    ) {
      return true;
    }
    offset = haystack.indexOf(needle, offset + 1);
  }
  return false;
}

/** Match an explicit @username or federated @handle without prefix collisions. */
export function mentionsUser(
  content: string,
  user: MentionableUser,
  localDomain?: string
): boolean {
  return (
    content.includes(`<@${user.id}@${user.origin_domain}>`) ||
    content.includes(`<@!${user.id}@${user.origin_domain}>`) ||
    (user.origin_domain === localDomain &&
      (content.includes(`<@${user.id}>`) || content.includes(`<@!${user.id}>`))) ||
    containsMentionToken(content, `@${user.handle}`) ||
    containsMentionToken(content, `@${user.username}`)
  );
}

export interface EffectiveMentionOptions {
  suppressEveryone?: boolean;
  suppressRoles?: boolean;
  memberRoleIds?: readonly string[] | null;
  localDomain?: string;
}

export interface MentionClassification {
  isRecipient: boolean;
  isDirect: boolean;
  isEveryone: boolean;
  isRole: boolean;
  effective: boolean;
}

function extractMessageRoleRefs(message: Message): Array<{ id: string; domain: string }> {
  const roles: Array<{ id: string; domain: string }> = [];
  if (Array.isArray(message.mention_role_refs)) {
    for (const ref of message.mention_role_refs) {
      if (ref && typeof ref === 'object' && typeof ref.id === 'string') {
        const domain =
          ref.origin_domain ?? (ref as { domain?: string }).domain ?? message.channel_domain ?? '';
        roles.push({ id: ref.id, domain });
      }
    }
  }
  const e2ee =
    message.e2ee && typeof message.e2ee === 'object'
      ? (message.e2ee as Record<string, unknown>)
      : null;
  if (Array.isArray(e2ee?.message_mention_role_refs)) {
    for (const entry of e2ee.message_mention_role_refs) {
      if (typeof entry !== 'string') continue;
      const separator = entry.indexOf('@');
      if (separator > 0) {
        roles.push({ id: entry.slice(0, separator), domain: entry.slice(separator + 1) });
      } else {
        roles.push({ id: entry, domain: message.channel_domain ?? '' });
      }
    }
  }
  return roles;
}

/**
 * Classify an incoming message's mention kinds for `user` and evaluate Discord's
 * `effective_mention = is_direct || (is_role && !suppress_roles) || (is_everyone && !suppress_everyone)`.
 */
export function classifyMessageMention(
  message: Message,
  user: FederatedIdentity | null | undefined,
  options: EffectiveMentionOptions = {}
): MentionClassification {
  if (
    !user ||
    (message.author_id === user.id && message.author_domain === user.origin_domain) ||
    !isMentionRecipient(message, user)
  ) {
    return {
      isRecipient: false,
      isDirect: false,
      isEveryone: false,
      isRole: false,
      effective: false
    };
  }

  const e2ee =
    message.e2ee && typeof message.e2ee === 'object'
      ? (message.e2ee as Record<string, unknown>)
      : null;
  const e2eeEveryone =
    typeof e2ee?.message_mention_everyone === 'boolean' ? e2ee.message_mention_everyone : false;
  const isEveryone = Boolean(message.mention_everyone) || e2eeEveryone;
  const roleRefs = extractMessageRoleRefs(message);
  const hasMessageRoleMentions = roleRefs.length > 0;

  let isDirect = false;
  if (Array.isArray(message.direct_mention_user_refs)) {
    isDirect = message.direct_mention_user_refs.some((ref) => matchesIdentityRef(ref, user));
  } else if (
    e2ee &&
    (Array.isArray(e2ee.message_mention_user_refs) || 'message_replied_user_ref' in e2ee)
  ) {
    const qualified = `${user.id}@${user.origin_domain}`;
    isDirect =
      (Array.isArray(e2ee.message_mention_user_refs) &&
        e2ee.message_mention_user_refs.includes(qualified)) ||
      e2ee.message_replied_user_ref === qualified;
  } else {
    const text = message.decrypted_content ?? message.content ?? '';
    const localDomain = options.localDomain ?? message.channel_domain ?? user.origin_domain;
    const explicitToken =
      text.includes(`<@${user.id}@${user.origin_domain}>`) ||
      text.includes(`<@!${user.id}@${user.origin_domain}>`) ||
      (user.origin_domain === localDomain &&
        (text.includes(`<@${user.id}>`) || text.includes(`<@!${user.id}>`))) ||
      ('username' in user &&
        typeof (user as Partial<MentionableUser>).username === 'string' &&
        'handle' in user &&
        typeof (user as Partial<MentionableUser>).handle === 'string' &&
        mentionsUser(text, user as MentionableUser, localDomain));
    const directReply =
      hasReplyReference(message) &&
      (message.referenced_message
        ? message.referenced_message.author_id === user.id &&
          message.referenced_message.author_domain === user.origin_domain
        : !isEveryone && !hasMessageRoleMentions);
    isDirect = explicitToken || directReply || (!isEveryone && !hasMessageRoleMentions);
  }

  let isRole = false;
  if (options.memberRoleIds != null) {
    const held = new Set(options.memberRoleIds);
    const intersects = roleRefs.some(
      (role) => held.has(role.id) || (role.domain ? held.has(`${role.id}@${role.domain}`) : false)
    );
    isRole = intersects || (!isDirect && !isEveryone);
  } else {
    isRole = !isDirect && !isEveryone;
  }

  const effective =
    isDirect || (isRole && !options.suppressRoles) || (isEveryone && !options.suppressEveryone);

  return {
    isRecipient: true,
    isDirect,
    isEveryone,
    isRole,
    effective
  };
}

export function isEffectiveMention(
  message: Message,
  user: FederatedIdentity | null | undefined,
  options: EffectiveMentionOptions = {}
): boolean {
  return classifyMessageMention(message, user, options).effective;
}

/** Expand authenticated E2EE user/role/everyone intent against the current guild roster. */
export function expandedEncryptedGuildMentionRecipients(
  intent: RichMessageMentionIntent,
  members: readonly GuildMemberSummary[],
  roles: readonly Role[],
  repliedUserRef: string | null = null,
  canMentionEveryone = false
): string[] {
  const recipients = new Set(intent.userRefs);
  const memberRef = (member: GuildMemberSummary) =>
    `${member.user.id}@${member.user.origin_domain}`;
  if (intent.everyone && canMentionEveryone)
    members.forEach((member) => recipients.add(memberRef(member)));

  const roleByRef = new Map(roles.map((role) => [`${role.id}@${role.origin_domain}`, role]));
  for (const roleRef of intent.roleRefs) {
    const role = roleByRef.get(roleRef);
    if (!role || (!role.mentionable && !canMentionEveryone)) continue;
    const everyoneRole = role.id === role.guild_id && role.origin_domain === role.guild_domain;
    for (const member of members) {
      if (
        everyoneRole ||
        member.role_ids.includes(role.id) ||
        member.role_ids.includes(`${role.id}@${role.origin_domain}`)
      ) {
        recipients.add(memberRef(member));
      }
    }
  }
  if (repliedUserRef) recipients.add(repliedUserRef);
  return [...recipients].sort();
}
