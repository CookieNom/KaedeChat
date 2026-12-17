// @vitest-environment happy-dom
import { mount, tick, unmount } from 'svelte';
import { expect, it, vi } from 'vitest';
import Administration from '../../routes/(app)/administration/+page.svelte';

const api = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/client', async (original) => ({
  ...(await original<typeof import('$lib/api/client')>()),
  api
}));

it('moves a false report to history only after saving and keeps it separate from enforcement', async () => {
  const report = {
    id: '42',
    status: 'submitted',
    category: 'spam',
    target_type: 'user',
    target_ref: '5@home.test',
    created_at: '2026-10-01T12:00:00Z',
    prior_reports: { action_taken: 1, open: 0, closed_no_action: 0, false_report: 2, duplicate: 0 },
    evidence: {}
  };
  const mutations: string[] = [];
  api.mockImplementation(async (path: string, init?: RequestInit) => {
    if (path.endsWith('/@me'))
      return {
        user: { username: 'admin', origin_domain: 'home.test' },
        roles: [],
        capabilities: ['reports.read', 'reports.manage']
      };
    if (init?.method) {
      mutations.push(path);
      Object.assign(report, JSON.parse(String(init.body)));
      return { ...report };
    }
    if (path.includes('/reports/queue?')) {
      const query = new URL(path, 'https://home.test').searchParams;
      const matches = (query.get('scope') === 'closed') === (report.status === 'false_report');
      return {
        items: matches ? [{ ...report }] : [],
        counts: { [report.status]: 1 },
        page: 1,
        size: 25,
        total: matches ? 1 : 0
      };
    }
    return {};
  });
  const component = mount(Administration, { target: document.body });
  function button(label: string) {
    return [...document.querySelectorAll('button')].find((el) =>
      el.textContent?.trim().startsWith(label)
    )!;
  }
  try {
    await vi.waitFor(() => expect(button('Reports')).toBeDefined());
    button('Reports').click();
    await vi.waitFor(() => expect(document.querySelector('.case-summary')).not.toBeNull());
    document.querySelector<HTMLButtonElement>('.case-summary')!.click();
    await tick();
    const history = document.querySelector('.prior-reports')!;
    expect(history.querySelector('strong')?.textContent).toContain('Prior reports 3');
    expect(history.textContent).toContain('Action taken 1');
    expect(history.textContent).toContain('False report 2');
    expect(document.querySelector('.enforcement-panel')).not.toBeNull();
    button('False report').click();
    await tick();
    expect(mutations).toEqual([]);
    expect(document.querySelector('.enforcement-panel')).toBeNull();
    button('Close case').click();
    await vi.waitFor(() => expect(document.body.textContent).toContain('No open reports'));
    expect(mutations).toEqual(['/administration/reports/42']);
    button('History').click();
    await vi.waitFor(() =>
      expect(document.querySelector('.case-summary')?.textContent).toContain('False report')
    );
  } finally {
    await unmount(component);
  }
});
