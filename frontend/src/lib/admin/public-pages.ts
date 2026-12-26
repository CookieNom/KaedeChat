import { api, ApiError } from '$lib/api/client';

export interface AdminPublicForum {
  id: string;
  name: string;
  url: string | null;
  public: boolean;
  suspended: boolean;
  suspend_reason: string | null;
}

export interface AdminPublicPages {
  enabled: boolean;
  discover_enabled: boolean;
  version: number;
  can_manage: boolean;
  can_moderate: boolean;
  can_manage_shopping: boolean;
  shopping: {
    available: boolean;
    enabled: boolean;
    /** How many approved programs can be used on public pages. */
    programs: number;
    reason: string | null;
  };
  readiness: { policies: boolean; contact: boolean; turnstile: boolean; ready: boolean };
  cdn: {
    enabled: boolean;
    configured: boolean;
    verified_at: string | null;
    pending: number;
    oldest_seconds: number | null;
    last_error: string | null;
  };
  counts: { communities: number; forums: number; posts: number; open_reports: number };
  communities: {
    guild_ref: string;
    name: string;
    url: string | null;
    published: boolean;
    suspended: boolean;
    suspend_reason: string | null;
    forums: AdminPublicForum[];
  }[];
  suspended_authors: { user_ref: string; username: string | null; reason: string | null }[];
  suspended_posts: { id: string; title: string | null; reason: string | null }[];
}

export type SuspensionTarget = 'guild' | 'forum' | 'post' | 'author';

const path = '/administration/public-pages';

export const fetchAdminPublicPages = () => api<AdminPublicPages>(path);

export const saveAdminPublicPages = (version: number, enabled: boolean, discover: boolean) =>
  api<AdminPublicPages>(path, {
    method: 'PUT',
    body: JSON.stringify({ version, enabled, discover_enabled: discover })
  });

export const setPublicSuspension = (
  targetType: SuspensionTarget,
  target: string,
  suspended: boolean,
  reason: string
) =>
  api<AdminPublicPages>(`${path}/suspensions`, {
    method: 'POST',
    body: JSON.stringify({ target_type: targetType, target, suspended, reason: reason.trim() })
  });

export const testPublicCdn = () => api<AdminPublicPages>(`${path}/cdn-test`, { method: 'POST' });

/** Turning shopping links off always goes through, even if someone else just saved. */
export async function savePublicShopping(
  version: number,
  enabled: boolean
): Promise<AdminPublicPages> {
  const save = (current: number) =>
    api<AdminPublicPages>(`${path}/shopping`, {
      method: 'PUT',
      body: JSON.stringify({ version: current, enabled })
    });
  try {
    return await save(version);
  } catch (caught) {
    if (enabled || !(caught instanceof ApiError) || caught.code !== 'PUBLIC_PAGES_STALE')
      throw caught;
    const latest = await fetchAdminPublicPages();
    return latest.shopping.enabled ? save(latest.version) : latest;
  }
}
