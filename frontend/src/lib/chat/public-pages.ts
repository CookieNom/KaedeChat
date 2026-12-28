import { api, ApiError } from '$lib/api/client';
import { translate } from '$lib/ui/locale';

export interface PublicForumSettings {
  channel_ref: string;
  name: string;
  eligible: boolean;
  ineligible_reason: string | null;
  public: boolean;
  listed: boolean;
  indexable: boolean;
  version: number;
  url: string | null;
  suspended: boolean;
  suspend_reason: string | null;
  enabled_at: string | null;
  /** Posts from before the forum was public that the owner can still publish. */
  older_posts: number;
}

export interface PublicProfile {
  name: string;
  description: string;
  rules: string;
  category: string;
  language: string;
  tags: string[];
  show_artwork: boolean;
  listed: boolean;
  indexable: boolean;
  allow_shopping_links: boolean;
  join_invite_code: string | null;
}

export interface PublicPages extends PublicProfile {
  available: boolean;
  unavailable_reason: string | null;
  published: boolean;
  needs_owner_confirmation: boolean;
  version: number;
  shopping_available: boolean;
  public_url: string | null;
  suspended: boolean;
  suspend_reason: string | null;
  live_topics: number;
  discover_minimum: number;
  categories: string[];
  forums: PublicForumSettings[];
}

const path = (guildRef: string) => `/guilds/${encodeURIComponent(guildRef)}/public-pages`;

export const fetchPublicPages = (guildRef: string) => api<PublicPages>(path(guildRef));

export function savePublicPages(
  guildRef: string,
  version: number,
  published: boolean,
  profile: PublicProfile
): Promise<PublicPages> {
  return api<PublicPages>(path(guildRef), {
    method: 'PUT',
    body: JSON.stringify({ version, published, ...profile })
  });
}

export function savePublicForum(
  guildRef: string,
  forum: Pick<PublicForumSettings, 'channel_ref' | 'version' | 'public' | 'listed' | 'indexable'>,
  includeOlder = false
): Promise<PublicPages> {
  return api<PublicPages>(`${path(guildRef)}/forums/${encodeURIComponent(forum.channel_ref)}`, {
    method: 'PUT',
    body: JSON.stringify({
      version: forum.version,
      public: forum.public,
      listed: forum.listed,
      indexable: forum.indexable,
      include_older: includeOlder
    })
  });
}

export function profileOf(pages: PublicPages): PublicProfile {
  return {
    name: pages.name,
    description: pages.description,
    rules: pages.rules,
    category: pages.category,
    language: pages.language,
    tags: [...pages.tags],
    show_artwork: pages.show_artwork,
    listed: pages.listed,
    indexable: pages.indexable,
    allow_shopping_links: pages.allow_shopping_links,
    join_invite_code: pages.join_invite_code
  };
}

const same = (left: unknown, right: unknown) => JSON.stringify(left) === JSON.stringify(right);

export function profileChanged(draft: PublicProfile, pages: PublicPages): boolean {
  return !same(draft, profileOf(pages));
}

/** Take the latest saved values, keeping only the fields this person edited. */
export function rebaseProfile(
  draft: PublicProfile,
  previous: PublicPages,
  latest: PublicPages
): PublicProfile {
  const before = profileOf(previous);
  const next = profileOf(latest);
  const edited = (Object.keys(next) as (keyof PublicProfile)[]).filter(
    (key) => !same(draft[key], before[key])
  );
  return { ...next, ...Object.fromEntries(edited.map((key) => [key, draft[key]])) };
}

export function isStalePublicPages(caught: unknown): boolean {
  return caught instanceof ApiError && caught.code === 'PUBLIC_PAGES_STALE';
}

/** Server reasons are short codes. Staff-written reasons are shown as they are. */
export function publicReason(reason: string | null | undefined): string {
  if (!reason) return '';
  const key = `public_reason_${reason.toLowerCase()}`;
  const message = translate(key);
  if (message !== key) return message;
  return /^[A-Za-z0-9]+(?:_[A-Za-z0-9]+)*$/.test(reason) && /_|^[A-Z0-9]+$/.test(reason)
    ? translate('public_reason_other')
    : reason;
}
