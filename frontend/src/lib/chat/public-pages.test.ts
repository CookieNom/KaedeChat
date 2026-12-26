import { expect, it } from 'vitest';
import { profileOf, rebaseProfile, type PublicPages } from './public-pages';

it('keeps edited fields and takes everything else from the latest settings', () => {
  const saved = {
    name: 'Garden',
    description: 'Old',
    tags: ['plants'],
    listed: false,
    join_invite_code: null
  } as unknown as PublicPages;
  const draft = { ...profileOf({ ...saved, tags: ['plants'] }), description: 'Mine' };
  const latest = { ...saved, description: 'Theirs', tags: ['trees'], listed: true };
  expect(rebaseProfile(draft, saved, latest)).toMatchObject({
    description: 'Mine',
    tags: ['trees'],
    listed: true
  });
});
