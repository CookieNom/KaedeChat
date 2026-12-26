// @vitest-environment happy-dom
import { afterEach, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';
import ShoppingAdmin from './ShoppingAdmin.svelte';
import {
  newAccount,
  newMerchant,
  parseCatalog,
  type AffiliatePane,
  type Preset
} from './affiliate';

const network = vi.hoisted(() => ({ api: vi.fn() }));
vi.mock('$lib/api/client', () => network);
const publicPages = vi.hoisted(() => ({
  fetchAdminPublicPages: vi.fn(),
  savePublicShopping: vi.fn()
}));
vi.mock('$lib/admin/public-pages', () => publicPages);

const provider: Preset = {
  id: 'awin',
  name: 'Awin',
  kind: 'redirect',
  parameters: {},
  hosts: [],
  replacement_host: '',
  redirect_template:
    'https://www.awin1.com/cread.php?awinmid={program}&awinaffid={publisher}&ued={url}',
  discovery: true,
  notes: ''
};
let component: ReturnType<typeof mount>;

function pane(): AffiliatePane {
  const account = newAccount(provider);
  account.credential = 'configured';
  account.publisher_id = '456';
  account.status = 'success';
  account.enabled = true;
  account.merchants = ['Eligible', 'Unreviewed', 'Suspended'].map((name, i) => ({
    ...newMerchant(provider),
    name,
    program_id: String(i),
    hosts: ['shop.test'],
    source: 'api',
    status: i === 2 ? 'suspended' : 'approved',
    authorized: i !== 1,
    platforms: ['web']
  }));
  return {
    id: 'affiliate',
    title: 'Shopping links',
    description: '',
    actions: [],
    fields: [],
    presets: [provider],
    credentials: [{ provider: provider.id, key: account.credential }],
    tracking_hosts: ['www.awin1.com'],
    version: 2,
    records: [account]
  };
}

function button(name: string) {
  return Array.from(document.querySelectorAll('button')).find(
    (b) => b.textContent?.trim() === name
  )!;
}

function input(name: string) {
  return Array.from(document.querySelectorAll('label'))
    .find((l) => l.textContent?.trim().startsWith(name))!
    .querySelector('input')!;
}

afterEach(async () => {
  if (component) await unmount(component);
  document.body.replaceChildren();
  network.api.mockReset();
  publicPages.fetchAdminPublicPages.mockReset();
  publicPages.savePublicShopping.mockReset();
  vi.useRealTimers();
});

it('imports only catalog facts, ignoring claimed authority and tracking settings', () => {
  const row = {
    program_id: '17',
    name: 'Shop',
    source: 'api',
    status: 'approved',
    hosts: ['shop.test'],
    authorized: true,
    enabled: true,
    platforms: ['web'],
    redirect_template: 'https://other.test/?u={url}'
  };
  const imported = parseCatalog(JSON.stringify([row]), provider, []);
  expect(imported[0]).toMatchObject({
    program_id: '17',
    status: 'approved',
    hosts: ['shop.test'],
    source: 'import',
    authorized: false,
    enabled: false,
    platforms: [],
    redirect_template: provider.redirect_template
  });
  expect(() => parseCatalog(JSON.stringify([row]), provider, imported)).toThrow('Duplicate');
});

it('enables only approved programs in a bulk edit and sends just those changes', async () => {
  const config = pane();
  const account = config.records[0];
  network.api.mockResolvedValue({ records: config.records, version: 3 });
  component = mount(ShoppingAdmin, { target: document.body, props: { pane: config } });
  input('Select page').click();
  await tick();
  button('Enable approved (1)').click();
  await tick();
  expect(button('Sync now').disabled).toBe(true);
  button('Save changes').click();
  button('Save changes').click();
  expect(network.api).toHaveBeenCalledOnce();
  expect(JSON.parse(network.api.mock.calls[0][1].body)).toEqual({
    version: 2,
    records: [
      {
        ...account,
        merchants: [{ ...account.merchants[0], enabled: true }],
        removed_program_ids: []
      }
    ]
  });
  expect(account.merchants[0].enabled).toBe(false);
  await tick();
});

it('derives the eBay rotation ID from imported and edited markets and resets approval', async () => {
  const ebay: Preset = {
    ...provider,
    id: 'ebay',
    name: 'eBay',
    kind: 'direct',
    discovery: false,
    hosts: ['www.ebay.com'],
    redirect_template: '',
    parameters: { mkevt: '1', mkcid: '1', campid: '', mkrid: 'US', toolid: '10001' },
    marketplaces: { 'ebay.com': 'US', 'ebay.co.uk': 'UK', 'ebay.ca': 'CA' }
  };
  const config = pane();
  config.presets = [ebay];
  const [uk, mixed] = parseCatalog(
    JSON.stringify([
      { name: 'UK', program_id: '1', hosts: ['www.ebay.co.uk'] },
      { name: 'Mixed', program_id: '2', hosts: ['www.ebay.ca', 'www.ebay.com'] }
    ]),
    ebay,
    []
  );
  expect(uk.parameters.mkrid).toBe('UK');
  expect(mixed.parameters.mkrid).toBe('');
  uk.parameters.campid = '12345';
  uk.platforms = ['web'];
  uk.status = 'approved';
  uk.enabled = uk.authorized = true;
  config.records = [{ ...newAccount(ebay), merchants: [uk] }];
  network.api.mockResolvedValue({ records: config.records, version: 3 });
  component = mount(ShoppingAdmin, { target: document.body, props: { pane: config } });
  button('Edit').click();
  await tick();
  const select = Array.from(document.querySelectorAll('label'))
    .find((l) => l.textContent?.trim().startsWith('eBay marketplace'))!
    .querySelector('select')!;
  expect(select.value).toBe('ebay.co.uk');
  const earnings = input('Estimated earnings');
  earnings.value = '0.125';
  earnings.dispatchEvent(new Event('input', { bubbles: true }));
  await tick();
  expect(input('I verified').checked).toBe(true);
  select.value = 'ebay.ca';
  select.dispatchEvent(new Event('change', { bubbles: true }));
  await tick();
  expect(input('I verified').checked).toBe(false);
  button('Apply changes').click();
  await tick();
  button('Save changes').click();
  expect(JSON.parse(network.api.mock.calls[0][1].body).records[0].merchants[0]).toMatchObject({
    enabled: false,
    authorized: false,
    hosts: ['www.ebay.ca', 'ebay.ca'],
    epc_usd: 0.125,
    parameters: { ...uk.parameters, mkrid: 'CA' }
  });
  await tick();
});

it.each([
  ['Downloadable software prohibited', true],
  ['Mobile tracking not certified', false]
] as const)(
  'enforces %s and requires a fresh review after editing',
  async (restriction, noDesktop) => {
    const config = pane();
    const merchant = config.records[0].merchants[0];
    merchant.restrictions = [restriction];
    merchant.enabled = true;
    component = mount(ShoppingAdmin, { target: document.body, props: { pane: config } });
    button('Edit').click();
    await tick();
    expect(input('Desktop').disabled).toBe(noDesktop);
    expect(input('Android').disabled).toBe(true);
    expect(input('iOS').disabled).toBe(true);
    input('Web').click();
    await tick();
    expect(input('I verified').disabled).toBe(true);
    expect(input('Merchant enabled').checked).toBe(false);
    input('Web').click();
    await tick();
    expect(input('I verified').disabled).toBe(false);
    expect(input('Merchant enabled').disabled).toBe(true);
    input('I verified').click();
    await tick();
    expect(input('Merchant enabled').disabled).toBe(false);
    button('Cancel').click();
    await tick();
    expect(merchant.enabled).toBe(true);
  }
);

it('disables manual sync until the running job completes and shows server errors', async () => {
  vi.useFakeTimers();
  const config = pane();
  const account = config.records[0];
  network.api
    .mockResolvedValueOnce({ records: [{ ...account, status: 'running' }], version: 3 })
    .mockResolvedValueOnce({
      records: [{ ...account, status: 'error', error: 'Provider unavailable.' }],
      version: 4
    });
  component = mount(ShoppingAdmin, { target: document.body, props: { pane: config } });
  button('Sync now').click();
  await vi.advanceTimersByTimeAsync(1);
  expect(network.api).toHaveBeenCalledWith('/administration/extensions/affiliate/sync', {
    method: 'POST',
    body: JSON.stringify({ id: account.id, version: 2 })
  });
  expect(button('Syncing…').disabled).toBe(true);
  await vi.advanceTimersByTimeAsync(4000);
  expect(network.api).toHaveBeenCalledWith('/administration/extensions/affiliate/status?version=3');
  expect(document.body.textContent).toContain('Provider unavailable.');
  expect(button('Sync now').disabled).toBe(false);
  await vi.advanceTimersByTimeAsync(8000);
  expect(network.api).toHaveBeenCalledTimes(2);
});

it('lets an operator disable all accounts during sync without deleting merchant settings', async () => {
  const config = pane();
  config.records[0].status = 'running';
  config.records.push({ ...newAccount(provider), name: 'Another market', enabled: true });
  network.api.mockResolvedValue({ records: [], version: 3 });
  component = mount(ShoppingAdmin, { target: document.body, props: { pane: config } });
  button('Disable all accounts').click();
  await tick();
  expect(network.api).not.toHaveBeenCalled();
  expect(input('Account enabled').checked).toBe(false);
  button('Save changes').click();
  expect(JSON.parse(network.api.mock.calls[0][1].body).records).toEqual(
    config.records.map((account) => ({
      ...account,
      enabled: false,
      merchants: [],
      removed_program_ids: []
    }))
  );
  await tick();
});

it('hides the public shopping switch when unsupported, but always lets it be turned off', async () => {
  const config = (enabled: boolean, available = false) => ({
    version: 4,
    can_manage_shopping: true,
    shopping: { available, enabled, programs: 0, reason: null }
  });
  const name = 'Use shopping links on all public pages';
  publicPages.fetchAdminPublicPages.mockResolvedValue(config(true));
  publicPages.savePublicShopping.mockResolvedValue(config(false));
  component = mount(ShoppingAdmin, { target: document.body, props: { pane: pane() } });
  await vi.waitFor(() => expect(document.body.textContent).toContain(name));
  input(name).click();
  await vi.waitFor(() => expect(document.body.textContent).not.toContain(name));
  expect(publicPages.savePublicShopping).toHaveBeenCalledExactlyOnceWith(4, false);
});

it('approves an account for public pages on this hostname only', async () => {
  const config = pane();
  config.records[0].public_hosts = [];
  network.api.mockResolvedValue({ records: config.records, version: 3 });
  component = mount(ShoppingAdmin, { target: document.body, props: { pane: config } });
  input('Approved for public pages on').click();
  await tick();
  button('Save changes').click();
  expect(JSON.parse(network.api.mock.calls[0][1].body).records[0].public_hosts).toEqual([
    location.hostname
  ]);
});
