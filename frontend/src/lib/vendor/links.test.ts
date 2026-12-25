import { describe, expect, it } from 'vitest';
import cases from './links.cases.json';
import { shoppingDestination, type LinkRule, type ShoppingMode } from './links';

describe('shopping link destinations', () => {
  // Flutter consumes these exact cases too.
  const rules = cases.rules as unknown as LinkRule[];

  it.each(cases.changes)(
    'applies just one eligible rule to $original',
    ({ original, mode, expected, privacyExpected }) => {
      expect(shoppingDestination(original, rules, mode as ShoppingMode)).toBe(expected);
      expect(shoppingDestination(original, rules, 'disabled')).toBe(original);
      expect(shoppingDestination(original, [], 'extended')).toBe(original);
      expect(shoppingDestination(expected, rules, 'extended')).toBe(expected);
      if (new URL(original).hostname !== new URL(expected).hostname)
        expect(shoppingDestination(original, rules, 'privacy')).toBe(privacyExpected ?? original);
    }
  );

  it.each(cases.unchanged)('preserves ineligible links including %s', (original) => {
    expect(shoppingDestination(original, rules, 'extended')).toBe(original);
  });

  it('rejects unsafe overrides, mixed actions and tracking parameters', () => {
    const original = 'https://shop.test/en/product';
    const [redirect, direct] = rules;
    for (const rule of [
      { ...direct, replacement_host: 'track.test' },
      { ...direct, redirect_template: redirect.redirect_template },
      { ...direct, kind: 'redirect', replacement_host: 'shop.test@other.test' },
      { ...direct, parameters: { customid: 'alice' } },
      { ...redirect, redirect_template: 'http://track.test/?u={url}' },
      { ...redirect, redirect_template: 'https://127.0.0.1/?u={url}' },
      { ...redirect, redirect_template: 'https://host.local/?u={url}' },
      { ...redirect, redirect_template: 'https://shop.test@track.test/?u={url}' },
      { ...redirect, redirect_template: 'https://track.test/?u={url}&dest={url}' },
      { ...redirect, redirect_template: 'https://track.test/?u={url}&clickref=alice' },
      {
        ...redirect,
        redirect_template: 'https://prf.hn/click/camref:abc/pubref:alice/destination:{url}'
      },
      { ...redirect, redirect_template: 'https://track.test/clickref/alice/{url}' },
      { ...redirect, redirect_template: 'https://track.test/customid=alice/{url}' },
      { ...redirect, redirect_template: 'https://track.test/?u={url}&clickref={user}' }
    ] satisfies LinkRule[]) {
      expect(shoppingDestination(original, [rule], 'extended')).toBe(original);
    }
  });

  it('never treats private or tracking hosts as retailers even with matching rules', () => {
    for (const host of [
      'shop.local',
      '192.168.0.10',
      'www.awin1.com',
      'af.gog.com',
      'a.co',
      'rover.ebay.com',
      'track.adtraction.com'
    ]) {
      const original = 'https://' + host + '/en/product';
      expect(shoppingDestination(original, [{ ...rules[1], host }], 'extended')).toBe(original);
    }
  });
});
