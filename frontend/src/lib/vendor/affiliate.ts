import type { BasePane } from './panes';

export interface LinkSettings {
  kind: 'direct' | 'redirect';
  parameters: Record<string, string>;
  hosts: string[];
  replacement_host: string;
  redirect_template: string;
}

export interface Preset extends LinkSettings {
  id: string;
  name: string;
  discovery: boolean;
  notes: string;
  marketplaces?: Record<string, string>;
}

export function marketplaceFor(preset: Preset, hosts: string[]): string {
  if (!preset.marketplaces || !hosts.length) return '';
  const markets = new Set(
    hosts.map((host) =>
      host
        .trim()
        .toLowerCase()
        .replace(/^www\./, '')
    )
  );
  const [market] = markets;
  return markets.size === 1 && Object.hasOwn(preset.marketplaces, market) ? market : '';
}

export const relationships = {
  unknown: 'Not verified',
  pending: 'Pending',
  approved: 'Approved',
  suspended: 'Suspended',
  terminated: 'Terminated',
  ineligible: 'Ineligible'
};

export const platforms = {
  web: 'Web',
  desktop: 'Desktop',
  android: 'Android',
  ios: 'iOS'
};

export interface Merchant extends LinkSettings {
  name: string;
  program_id: string;
  reported_epc_usd?: number | null;
  epc_usd?: number | null;
  paths: string[];
  regions: string[];
  restrictions: string[];
  status: keyof typeof relationships;
  source: 'manual' | 'api' | 'import';
  enabled: boolean;
  authorized: boolean;
  platforms: (keyof typeof platforms)[];
  attribution: string[];
  catalog_hosts?: string[];
}

export interface Account {
  id: string;
  provider: string;
  name: string;
  enabled: boolean;
  priority: number;
  publisher_id: string;
  credential: string;
  sync_hours: number;
  earnings_status?: string;
  last_sync: string | null;
  status: 'never' | 'running' | 'success' | 'error';
  error: string;
  merchants: Merchant[];
  /** Hostnames whose public pages may use this account. Missing on older extensions. */
  public_hosts?: string[];
}

export interface AffiliatePane extends BasePane {
  records: Account[];
  presets: Preset[];
  credentials: { provider: string; key: string }[];
  tracking_hosts: string[];
}

export function newAccount(preset: Preset): Account {
  return {
    id: crypto.randomUUID(),
    provider: preset.id,
    name: preset.name,
    enabled: false,
    priority: 100,
    publisher_id: '',
    credential: '',
    sync_hours: 24,
    last_sync: null,
    status: 'never',
    error: '',
    merchants: []
  };
}

export function newMerchant(preset: Preset): Merchant {
  return {
    program_id: '',
    name: '',
    kind: preset.kind,
    parameters: { ...preset.parameters },
    hosts: [...preset.hosts],
    replacement_host: preset.replacement_host,
    redirect_template: preset.redirect_template,
    paths: [],
    regions: [],
    restrictions: [],
    status: 'unknown',
    source: 'manual',
    enabled: false,
    authorized: false,
    platforms: [],
    attribution: []
  };
}

export const merchantLimit = 50_000;

// Send changed programs only. A discovery catalog can exceed the request body limit.
export function changes(accounts: Account[], previous: Account[]) {
  return accounts.map((account) => {
    const saved = previous.find((item) => item.id === account.id);
    if (!saved) return account;
    const old = new Map(saved.merchants.map((m) => [m.program_id, m]));
    const merchants = account.merchants.filter((merchant) => {
      const initial = old.get(merchant.program_id);
      old.delete(merchant.program_id);
      return initial !== merchant && JSON.stringify(initial) !== JSON.stringify(merchant);
    });
    return { ...account, merchants, removed_program_ids: [...old.keys()] };
  });
}

export function parseCatalog(text: string, preset: Preset, existing: Merchant[]): Merchant[] {
  const rows: unknown = JSON.parse(text);
  if (!Array.isArray(rows) || !rows.length) throw new Error('Choose a nonempty JSON array.');
  if (rows.length > 10_000) throw new Error('Select up to 10,000 merchants per import.');
  if (existing.length + rows.length > merchantLimit)
    throw new Error('An account can have up to 50,000 merchants.');
  const ids = new Set(existing.map((m) => m.program_id));
  return rows.map((row, index) => {
    const invalid = new Error(`Check the merchant details in row ${index + 1}.`);
    if (
      !row ||
      typeof row.name !== 'string' ||
      !row.name.trim() ||
      row.name.length > 253 ||
      typeof row.program_id !== 'string' ||
      !/^[A-Za-z0-9._~-]{1,128}$/.test(row.program_id)
    )
      throw invalid;
    if (ids.has(row.program_id)) throw new Error(`Duplicate program ID in row ${index + 1}.`);
    ids.add(row.program_id);
    // Catalog files can describe a program. Only an operator can choose how to promote it.
    const merchant = newMerchant(preset);
    merchant.source = 'import';
    merchant.program_id = row.program_id;
    merchant.name = row.name.trim();
    merchant.hosts = [];
    if (row.status !== undefined) {
      if (typeof row.status !== 'string' || !Object.hasOwn(relationships, row.status))
        throw invalid;
      merchant.status = row.status;
    }
    for (const key of ['hosts', 'paths', 'regions', 'restrictions'] as const) {
      if (row[key] === undefined) continue;
      if (
        !Array.isArray(row[key]) ||
        !row[key].every((value: unknown) => typeof value === 'string')
      )
        throw invalid;
      merchant[key] = row[key];
    }
    if (preset.marketplaces)
      merchant.parameters.mkrid = preset.marketplaces[marketplaceFor(preset, merchant.hosts)] ?? '';
    return merchant;
  });
}

export function canEnable(merchant: Merchant, account: Account): boolean {
  return (
    merchant.authorized &&
    merchant.status === 'approved' &&
    merchant.hosts.length > 0 &&
    merchant.platforms.length > 0 &&
    (!merchant.redirect_template.includes('{publisher}') || Boolean(account.publisher_id.trim()))
  );
}
