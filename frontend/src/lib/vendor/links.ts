export type ShoppingMode = 'disabled' | 'privacy' | 'extended';

// Only the signed-in reader's home instance supplies these rules. No rule fields
// come from messages, preview metadata, the sender or the reader's profile.
export interface LinkRule {
  host: string;
  paths: string[];
  parameters: Record<string, string>;
  replacement_host: string | null;
  redirect_template: string | null;
  kind: 'direct' | 'redirect';
  priority: number;
  payout_rank?: number;
  attribution: string[];
}

const domain = /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/;
const privateHost = /(?:^|\.)(?:localhost|local|internal|lan|home|arpa|onion|invalid)$/;
const tracker =
  /(?:^|\.)(?:awin1\.com|anrdoezrs\.net|dpbolvw\.net|jdoqocy\.com|kqzyfj\.com|tkqlhce\.com|linksynergy\.com|viglink\.com|skimresources\.com|adtraction\.com|af\.gog\.com|pxf\.io|sjv\.io|prf\.hn|admitad\.com|a8\.net|amzn\.to|a\.co|rover\.ebay\.com|ebay\.us)$/;
const privatePath =
  /(?:^|\/)(?:accounts?|my-account|your-account|auth|oauth2?|sso|token|signed|secret|sign-?in|login|logout|reset|password|checkout|cart|orders?|payment|profile|private|invite|session|wishlist|redirect|out|go|ref|referral|affiliate)(?:[/.;=_-]|$)/i;
const attributed =
  /^(?:tag|tagid|ref|refid|referrer|referral|partner|partnerid|rfsn|as|aff|affiliate|affid|affiliateid|affiliatetag|campid|mkevt|mkcid|mkrid|toolid|awinmid|awinaffid|awc|clickid|irclickid|irgwc|cjevent|ranmid|ransiteid|raneaid|srsltid|subid\d*|utm(?:source|medium))$/;
const userTracking =
  /customid|clickref|clickid|cuid|subid|subtag|affsub|afftrack|memberid|userid|useragent|username|deviceid|session|accountid|messageid|channelid|communityid|guildid|conversation|chatid|threadid|deviceuuid|email|publisherref|sharedid|^(?:uid|user|account|sid|u1|awc|irgwc|cjevent|epi\d*|xcust|sourceid|pubref|refid\d+|s[1-5]|ip|idfa|gaid|fbclid|gclid|msclkid|externalid|trackingid|fingerprint)$/;
const sensitive =
  /(?:token|auth|password|passwd|secret|signature|credential|shared?key|xamz|xgoog|keypairid|awsaccesskeyid)|^(?:jwt|key|apikey|sig|code|expires?|exp|nonce|hash|state|ticket|policy|hmac|pwd|sso|otp|url|u|link|next|continue|return.*|callback|target|dest|destination|redirect.*|goto|murl|ued)$/;

function privateKey(name: string) {
  return sensitive.test(name) || userTracking.test(name);
}

function publicHost(host: string) {
  return host.length <= 253 && domain.test(host) && !privateHost.test(host);
}

function keyName(key: string) {
  return key.toLowerCase().replace(/[_.-]/g, '');
}

function publicDestination(url: URL, keys: Set<string>) {
  const path = decodeURIComponent(url.pathname);
  const fragment = decodeURIComponent(url.hash.slice(1));
  if (
    privatePath.test(path) ||
    privatePath.test(fragment) ||
    /[?=#]/.test(fragment) ||
    /[@\\\p{Cc}]|%[\da-f]{2}|\/\//iu.test(
      [path, fragment, decodeURIComponent(url.search)].join(' ')
    )
  )
    return false;
  for (const key of url.searchParams.keys()) {
    const name = keyName(key);
    if (!/^[\w.-]+$/.test(key) || privateKey(name) || attributed.test(name) || keys.has(name))
      return false;
  }
  return true;
}

function validTemplate(template: string) {
  if (!/^https:\/\/[a-z0-9.-]+[/?][\w.~/?=&*:-]+$/.test(template.replace('{url}', 'url')))
    return false;
  const url = new URL(template);
  if (!publicHost(url.hostname) || url.pathname.includes('//') || template.includes('..'))
    return false;
  // Partnerize uses named path segments. Only the approved campaign and
  // encoded destination are supported, never publisher sub-identifiers.
  if (url.pathname.includes(':')) {
    return /^https:\/\/[a-z0-9.-]+\/click\/camref:[\w.~-]+\/destination:\{url\}$/.test(template);
  }
  if (!/(?:[?&][\w-]+=\{url\}(?:&|$)|\/\{url\}$)/.test(template)) return false;
  if (url.pathname.split('/').some((part) => userTracking.test(keyName(part.split('=')[0]))))
    return false;
  const names = new Set<string>();
  for (const [key, value] of url.searchParams) {
    const name = keyName(key);
    if (!/^[\w-]{1,64}$/.test(key) || names.has(name)) return false;
    names.add(name);
    if (value === '{url}') {
      if (!/^(?:url|murl|u|ued|ul|dest|destination|a8redirect)$/.test(name)) return false;
    } else if (
      !/^[\w.~*-]{1,256}$/.test(value) ||
      (privateKey(name) && !(key === 'key' && url.hostname === 'redirect.viglink.com'))
    )
      return false;
  }
  return true;
}

function matchesPath(path: string, prefixes: string[]) {
  return (
    !prefixes.length ||
    prefixes.some(
      (prefix) =>
        /^\/[\w./~-]{0,255}$/.test(prefix) &&
        (path === prefix || path.startsWith(prefix.endsWith('/') ? prefix : prefix + '/'))
    )
  );
}

// Keep the raw spelling of existing query fields, including repeats, and the
// fragment. URLSearchParams is used only for inspection, never serialization.
export function shoppingDestination(
  raw: string,
  rules: readonly LinkRule[],
  mode: ShoppingMode
): string {
  if (
    (mode !== 'privacy' && mode !== 'extended') ||
    !Array.isArray(rules) ||
    !rules.length ||
    !/^https:\/\/[a-z0-9.-]+(?::443)?(?:[/?#]|$)/i.test(raw) ||
    /\/(?:\.|%2e){1,2}(?:[/?#]|$)|%2f/i.test(raw.split(/[?#]/, 1)[0]) ||
    /[\s\\;]/.test(raw)
  )
    return raw;
  try {
    const url = new URL(raw);
    if (!publicHost(url.hostname) || tracker.test(url.hostname)) return raw;
    const matches = rules.filter((item) => item.host === url.hostname);
    if (!matches.length) return raw;

    const keys = new Set<string>();
    let rule: LinkRule | undefined;
    let bestRank = -1;
    for (const item of matches) {
      for (const key of [...item.attribution, ...Object.keys(item.parameters)])
        keys.add(keyName(key));
      if (
        (item.kind !== 'direct' && (item.kind !== 'redirect' || mode !== 'extended')) ||
        !matchesPath(url.pathname, item.paths) ||
        !Number.isInteger(item.priority)
      )
        continue;
      const rank = item.payout_rank ?? 0;
      if (!Number.isSafeInteger(rank) || rank < 0) continue;
      if (
        !rule ||
        rank > bestRank ||
        (rank === bestRank &&
          (item.kind === rule.kind ? item.priority < rule.priority : item.kind === 'direct'))
      ) {
        rule = item;
        bestRank = rank;
      }
    }
    if (!rule || !publicDestination(url, keys)) return raw;
    const { replacement_host: host, redirect_template: template, kind } = rule;
    const params = Object.entries(rule.parameters);
    if (template != null) {
      if (kind !== 'redirect' || host || params.length || !validTemplate(template)) return raw;
      return template.replace('{url}', encodeURIComponent(raw));
    }
    if (host != null && (kind !== 'redirect' || !publicHost(host))) return raw;
    if (
      !params.length ||
      params.some(
        ([key, value]) =>
          !/^[\w-]{1,64}$/.test(key) ||
          typeof value !== 'string' ||
          !/^[\w.~-]{1,128}$/.test(value) ||
          privateKey(keyName(key))
      )
    )
      return raw;
    const hash = raw.indexOf('#');
    const base = hash < 0 ? raw : raw.slice(0, hash);
    const fragment = hash < 0 ? '' : raw.slice(hash);
    const target = host ? base.replace(/^https:\/\/[a-z0-9.-]+/i, 'https://' + host) : base;
    const separator = !base.includes('?')
      ? '?'
      : base.indexOf('?') === base.length - 1 || base.endsWith('&')
        ? ''
        : '&';
    return (
      target + separator + params.map(([key, value]) => key + '=' + value).join('&') + fragment
    );
  } catch {
    // A malformed escape, URL or rule must not interrupt normal navigation.
    return raw;
  }
}
