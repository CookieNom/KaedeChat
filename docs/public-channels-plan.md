# Public channels and community discovery

**Proposed design · 2026-12-26 · One production release**

Public forums let people read parts of a Kaede community without an account.
A visitor clicks **Discover communities** on the custom homepage, finds a guild,
reads its forum topics and decides whether to join.

The first launch covers whole forums only. The rules are simple:

- Anyone can read, share and report. Posting, replying and reacting need a
  signed-in account.
- The guild owner makes a whole forum public with one switch.
- Everyone confirms that a forum is public before their first post there.
- Posts go live immediately. There's no approval queue.
- Anything posted before the forum became public stays private unless its author or the
  guild owner chooses to publish it.

Everything ships together: discovery, publishing, withdrawal, reporting, media
and the optional shopping integration. All of it starts switched off after an
upgrade. It must work with bundled Garage or external S3, with or without
Cloudflare, and with or without vendor extensions.

**Implementation order**

1. Build the data model and permission checks.
2. Connect publishing, live edits, withdrawal and reporting to one service.
3. Add the public pages, Discover button, media delivery and shopping links.
4. Complete the deployment and recovery checks.

The release is ready when an owner can make a forum public and a signed-out visitor
can find it. Turning it off must then remove its listing, topics and media together.

### Not in the first launch

Announcement channels are the natural next addition. Text channels, threads outside
forums, publishing individual messages and publishing older topics can also wait.
Voice, stage and task channels aren't planned. DMs, private threads, and encrypted or
restricted channels must never become public.

## What visitors see

### A prominent Discover button

Put **Discover communities** first in the hero's `.cl-cta` in
[CustomLanding.svelte](../frontend/src/lib/components/landing/CustomLanding.svelte),
above the chat preview. Use the large filled primary button with a globe icon.
Underneath, add “Browse public forums without an account.”

**Create an account** becomes an outlined button and **Sign in** a clear link.
Add **Discover** to the desktop navigation too. That navigation is hidden on small
screens, so the hero button has to work on its own.

- On phones, Discover gets the full first row, with the account actions together
  below it. Aim for a 48 px touch target, visible keyboard focus and strong
  contrast in both themes. Don't use flashing or looping animation.
- Fetch only `discover_available` from `GET /api/v1/public/status`. Show the links
  when discovery is on and has at least one live listing.
- Keep the account actions usable while loading, after an error and when there's
  nothing to discover. Don't move a button under someone's pointer.
- Use a real link to `/discover` with `data-sveltekit-reload`.
- Translate controls, notices and errors. Check at least English and Japanese.
- Leave the default project homepage unchanged.

### Public routes

| Route | Contents |
| --- | --- |
| `/discover` | Search, categories, language, tags and **Popular** or **New** sorting. Communities and Topics have separate results. |
| `/communities/{guild}` | Public name, description, rules, optional artwork, featured topics and listed forums. |
| `/communities/{guild}/{forum}` | Paginated forum topics and their tags. Sort by **New** (default) or **Popular**. |
| `/communities/{guild}/{forum}/{topic}` | A permanent topic page with its public replies, dates, bylines and a share link. |
| `/media/public/{publication}/{asset}/{variant.ext}` | One exact published image, poster or video rendition. |
| `/robots.txt` and `/sitemap.xml` | Crawler instructions and the canonical URLs of pages that can currently be indexed. |

Public slugs are stable and unique, with opaque identifiers where needed. Reserve
retired URLs so nobody else can take them over. Generated URLs must never contain
private channel or category names, account IDs, invite codes or storage keys. Share links point
to the canonical page, without search or tracking parameters.

Show **Join community** only if the owner chose a valid, revocable invite for it.
Check the invite again when it's clicked, then use the existing signed-in
[invite flow](../backend/app/api/invites.py). Reading or listing a page never grants
membership, message history or posting rights. Neither does search indexing.

List a guild in Discover only once it has at least three live public topics, so visitors
don't land on an empty community. Its direct link works before then.

Every page includes **Report**, operator contact, terms and privacy links.

### Popular and New

**New** sorts by first publication time, so editing a topic can't bump it.

**Popular** combines reactions and public replies from signed-in accounts, then
lets the score fade with age. Each account counts once per topic. Ignore the author,
bots, and disabled or blocked accounts. Anonymous page views don't count because
they're easy to inflate and would mean tracking visitors.

Calculate scores in a worker. Drop withdrawn or hidden posts immediately.

## Who can publish

| Control | Scope and default |
| --- | --- |
| **Administration → Public pages** | Staff with `instances.manage` enable publishing and, optionally, Discover. Both start off. This page also shows the policy, reporting setup, reported posts and delivery readiness. |
| **Guild settings → Community → Public pages** | The guild owner opts in, writes a public profile, previews it as a visitor and publishes it. Discover listing, search engine indexing and the join button are separate choices, all initially off. |
| **Forum settings → Public visibility** | The owner turns on **Make this forum public**. Every forum starts as members only. A public forum can be unlisted or shown on the guild page. Indexing is a separate choice, limited by the guild's settings. |
| **Author controls** | A one-time confirmation before someone's first post in each public forum. **My public posts** lets authors withdraw one post or everything without deleting private messages. |

### Settings behavior

In [guild settings](../frontend/src/routes/(app)/g/%5BguildId%5D/settings/+page.svelte),
use a direct child section with an ID so desktop and mobile navigation both find it.

The server enforces the [qualified owner check](../backend/app/api/guild_lifecycle.py)
under the guild mutation lock and repeats it after ownership changes. Show why a
control is disabled, whether the page is published, and the reason for any staff
suspension. Offer **View public page** and **Unpublish** when they apply. Prevent
duplicate submissions and reject stale settings changes.

### Making a forum public

Before turning the switch on, show the owner what will change: new topics and replies
become public, while everything already there stays private by default. Record the time it was
turned on.

Topics created before then stay members only, including any new replies to them. Label
those topics so nobody mistakes them for public ones. Editing an old topic doesn't make
it public.

Older posts can be published in two ways:

- Authors choose **Make my posts public** inside a topic. This covers their own messages
  there, after the usual confirmation. Replies need a topic that's already public.
- The owner includes existing posts when making the forum public, or later with **Make
  older posts public**. Other members aren't asked or notified, so the dialog says so.
  These posts are never indexed and never carry shopping links, because their authors
  didn't agree to either.

Older posts keep their original dates. Skip anything that was public before, and skip
authors who have taken down a post in that guild when the owner publishes. The usual
eligibility rules still apply.

Turning the switch off removes all the forum's public pages immediately. Turning it on
again starts fresh: old pages and URLs don't come back.

### Posting in a public forum

Show a globe and “Anyone on the internet can read this forum” above the composer. This
notice stays visible every time.

Before someone's first post in the forum, ask them to confirm that their posts and
replies will be public. Show how their name will appear, whether search engines can
index the forum, and whether shopping links are allowed. Save the confirmation for that
account and forum. After that, they post normally. There's no per-post choice between
public and members only.

Each write to a public topic must also state that it's meant to be public. If that field
is missing or the account hasn't confirmed, the server rejects the post without saving
it. Older apps get a clear “Update your app to post in this public forum” message. They
can still read the forum and post in its members-only topics.

Posts go live without review, and staff act on reports afterwards. Existing AutoMod,
upload scanning, slow mode and rate limits still apply.

### What's eligible

- The guild must belong to this instance, and the author must have a signed-in local
  human account. People from other Kaede instances can keep posting, but their topics
  and replies stay members only at first.
- The channel must be a forum that every guild member can read. The server refuses to
  make encrypted, age-restricted or role-restricted forums public.
- Authors don't need adult verification. The instance's normal signup age still
  applies.
- Bot, bridge and webhook messages stay members only. So do forwards, moderation
  material and remote copies. Check parent permissions and encryption changes too.

Tell authors privately when something isn't eligible, and why.

### Replies and privacy

If a topic's first post is withdrawn or members only, hide the whole topic from public
pages. If replies are missing, say “Some replies are
only visible to members” without giving a count or names.

Public pages leave out references to unpublished replies, mentions, individual
reactions, member lists, profile links, presence and embedded previews. Posts show
the author's display name so visitors can follow the discussion. Authors can choose a
public alias instead when they confirm. Never show their username or account ID.

### Unlisted pages and indexing

Anyone with an unlisted link can open and share it. Unlisted forums don't appear
in navigation, related items, search, counts or sitemaps. An unlisted guild and all
its posts stay out of Discover.

A page can be indexed only if every parent allows it. Other public pages and their
media send `X-Robots-Tag: noindex`, and crawlers must be able to fetch them to see
that header. Warn authors that copies on other sites may survive withdrawal.

### Permission records

When an author confirms, record the audience, byline, policy version, indexing and
commercial-use permission. If the owner later widens the audience, turns on indexing or
adds commercial use, ask again before that person's next post. Their earlier posts keep
the permission they were published with. Guild membership never counts as permission.
Older posts published by the owner are recorded as having no author permission.

### Live edits

Public pages read the current message, so an edit appears on the next page load at
the same URL. This includes topic titles and tags. The original permission covers later edits by the same author. Remind
them on the edit screen that the post is public.

| Change | What visitors see |
| --- | --- |
| Text edited | The new text, marked as edited. Never show the old text or an edit history. |
| Attachment added | The attachment once scanning and conversion finish. The post stays up meanwhile. |
| Attachment removed | It disappears from the page and its media URL returns 410. |
| AutoMod or safety hold | A generic 404 while held. The same URL returns if it is cleared. |
| Withdrawn or deleted | It disappears. A withdrawn topic returns 410, and its URL is never reused. |

## Publication and search implementation

### 1. Extend the schema with Alembic

Store:

- instance controls, plus public guild and forum settings;
- author confirmations for each forum, and publications;
- the exact attachments bound to each publication;
- popularity scores and pending cache purges.

A publication points to its source message and never keeps a second copy of the text.
Use domain-qualified source references, unique public IDs and version checks. Index
source lookups for withdrawal and live listings for pagination. Don't create public
records from existing guilds or messages.

### 2. Build one publication service

| Users | Route |
| --- | --- |
| Guild owners | `/api/v1/guilds/{guild}/public-pages` |
| Authors | `/api/v1/users/@me/public-posts` |
| Staff | `/api/v1/administration/public-pages` |

All three require sign-in. Leave [chat authorization](../backend/app/api/channels.py)
as it is. Web publishing also needs its own lifecycle, because `Message.published_at`
already tracks announcement crossposts.

Settings writes include the current version, and retries are idempotent. Return 409
for conflicting updates and show the current state before another attempt.

### 3. Moderate through reports

Staff with `reports.manage` can suspend a post, author, forum or guild from public
pages without deleting private messages. Record an audit reason and tell the owner or
author. Child-safety cases stay on their existing restricted path.

Don't hide posts automatically after a number of reports, since groups could use that
to silence people. Operators can publish original guides through their own
public forum in the same way.

### 4. Use one live eligibility check

Pages, snippets, media, join actions, sitemaps and sharing metadata all use the same
check. It covers:

- operator policy and staff suspensions;
- the guild owner, forum, topic, author and permissions;
- when the forum became public, and the author's confirmation;
- deletion and safety state.

Search gets a separate public index in the existing
[Meilisearch service](../backend/app/search/meili.py). This avoids adding Japanese
word splitting to PostgreSQL. Feed the index from its own outbox, using public fields
only. Check every result in SQL before showing it, and avoid exact totals.

Never query the private chat index or copy publications to other instances. If search
is down, people can still browse Popular and New.

### 5. Render public HTML in FastAPI

Pages must be complete without JavaScript. Use autoescaped templates, Kaede styling,
semantic headings, and a small allowlist of formatted text and safe links. Include
canonical URLs, titles, descriptions and published sharing images. Strip raw HTML,
arbitrary embeds and tracking pixels.

- Return a generic 404 for private or unknown pages and 410 for retired public URLs.
- Use `noindex` on filtered results.
- Keep HTML, previews, reports and preference responses out of shared caches.
- Don't start a signed-in chat session, and ignore chat cookies on public GETs.

Public pages share a hostname with chat, so they need a strict CSP. Start from
`default-src 'none'` and allow only same-origin styles, images, media and forms. No
scripts run on these pages. The one exception is the report page, which may load
Turnstile from `https://challenges.cloudflare.com`. Check Origin and a CSRF token on
report and preference forms.

### 6. Wire the edge

Add the exact public roots, their descendants and the crawler files to the API matcher
in [Caddy](../deploy/Caddyfile), before the SPA fallback. Keep the fallback block that
the [Kubernetes renderer](../deploy/kubernetes/stack.py) replaces.

`/g/*` stays reserved for signed-in chat and native deep links. Test real ingress
routing, CSP, HEAD requests, reloads and copied links.

## Public media without a local disk cache

Public media uses the existing three private buckets and points to files that have
already been scanned. It doesn't need a fourth bucket, public ACL, S3 endpoint change,
object copy or local media cache. Existing uploads, scans and conversions keep their
current storage and worker scratch requirements.

### Choosing what to serve

When a post is published or edited, bind each file to its exact local source,
publication, variant, type, size and immutable object identity. Support:

- WebP images with metadata removed, including animated versions;
- video posters;
- processed H.264/AAC MP4, where enabled.

Use the existing [image](../backend/app/media/processing.py) and
[video](../backend/app/media/transcode.py) pipelines. If a file isn't available, leave
it out and explain why in the preview. Never fall back to the original, convert during
a public GET or expose arbitrary uploads.

### Checking each request

If the CDN doesn't have the file, look up only its public binding. Then check:

- the exact message or published artwork;
- that the attachment is clean and unencrypted, with a current rendition;
- [safety holds](../backend/app/safety/media_access.py), digest revocation and
  tombstones.

An identical file used elsewhere doesn't grant access. Avoid the
[generic variant fallback](../backend/app/api/media.py), which can return originals.
Never accept a bucket, key, remote URL, filename or signed query string from the caller.

### Streaming safely

Close the database session before sending the first byte. A default FastAPI `yield`
session can stay open until the download ends, so releasing its locks isn't enough.

Run public media in a separate API process pool with its own database pool and a hard
limit on total streams. When it's full, return 503 with `Retry-After`. This keeps
public downloads from slowing down chat.

| Starting limit | Value |
| --- | --- |
| Storage connection timeout | 10 seconds |
| Stalled client timeout | 30 seconds |
| Total time per response | 5 minutes |

The total limit also stops clients that read just enough to stay connected. Video
players can resume with a range request.

Build on [S3Storage.open_get and ObjectStream.chunks](../backend/app/media/storage.py).
Use a bounded chunk size, backpressure and size checks, and close the stream on errors
or disconnects. Return the bytes directly with the expected MIME type, length and
`nosniff`. Don't use signed redirects, temporary files, full-object buffering or a
disk-backed proxy cache.

Add HEAD and single byte-range support for seeking. The current GET helper accepts
only 200, so extend it to validate 206 and Content-Range, limit returned bytes and
handle 416.

### nginx

Add a `/media/public/` location to the
[main nginx host](../deploy/nginx/kaede.conf.example) and preserve the trusted proxy
headers. The Garage media host's settings don't cover this path. Set:

```nginx
proxy_buffering off;
proxy_max_temp_file_size 0;
proxy_cache off;
send_timeout 30s;
```

Give it connection, request and bandwidth limits separate from chat. Leave private
downloads, uploads and federation media unchanged.

### Optional Cloudflare caching

By default, media uses `Cache-Control: private, no-cache` and a strong ETag. Browsers
check with Kaede each time, but an unchanged file returns a small 304 instead of
downloading again.

Operators can choose to enable Cloudflare caching. Cache only complete, successful
public renditions on the configured proxied host. Private content, redirects, errors
and partial responses must bypass it. The canonical path can't depend on cookies, and
URL variants are rejected. Never apply a zone-wide Cache Everything rule.

**Headers.** Start with a five-minute edge lifetime and browser revalidation. Send
these [Cloudflare-specific cache headers](https://developers.cloudflare.com/cache/concepts/cdn-cache-control/)
only on eligible responses:

```text
Cloudflare-CDN-Cache-Control: public, max-age=300, must-revalidate
Cache-Control: public, max-age=0, must-revalidate
```

Limit any change to the [global cache policy](../backend/app/core/errors.py) to this
route. Test the headers after middleware and both proxies. Disable stale serving and
any override that extends these lifetimes.

**Video.** Cache only media allowed by the operator's
[Cloudflare terms](https://www.cloudflare.com/service-specific-terms-application-services/).
Keep video off on proxied hosts without a suitable service. Bypassing the cache isn't
enough, because the traffic still goes through Cloudflare. Support direct, unproxied
delivery for operators who serve video themselves.

**Credentials.** Set the zone ID and a zone-scoped purge token through deployment
settings and worker secrets. Test a purge before enabling caching. Restore client IPs
only from trusted Cloudflare ingress. Keep authorization headers, cookies, query
strings and object credentials out of logs.

## Withdrawal and incident handling

| Who | What they can do |
| --- | --- |
| Author | Withdraw one contribution or all of them |
| Moderator | Delete a message, which also removes its public copy |
| Guild owner | Turn off a public forum or withdraw the whole guild |
| Instance staff | Suspend any listing or pause the entire public site |

Publications must also be hidden after changes to access, safety status, account
deletion, ownership transfer or encryption. Edits follow [Live edits](#live-edits).

### Catching every removal

Use a database trigger to record withdrawals, so new or bulk code paths can't skip
them. Run a regular reconciler to find anything missed.

When an author requests [account erasure](../backend/app/auth/deletion.py), withdraw
all their publications before the background batches start. Remove stored public copies
under the applicable retention policy. Keep any required restricted evidence
separately.

Stop serving the content in the same transaction as the withdrawal, and record each
affected publication in a durable outbox. For a large withdrawal, block the parent
forum or guild first, then list its publications in batches. Listings, search hits,
snippets and sitemap entries disappear immediately. Private chat and shared files
aren't touched. A retired URL never comes back, even if the forum is made public again.

### Clearing Cloudflare

Cloudflare can serve a cached file without asking Kaede. After blocking the content,
[purge by prefix](https://developers.cloudflare.com/cache/how-to/purge-cache/purge_by_prefix/)
using `/media/public/{publication}/`, which covers every file in the post. For one
removed attachment, purge only its asset prefix.

Batch prefixes to stay within Cloudflare's limits. Retry failures with backoff, and
purge again after in-flight requests end.

A successful purge response doesn't prove that every cached copy is gone. Show
**Removed from Kaede. Cached copies may take a few minutes to clear.** Change this to
**Removed** once Cloudflare has accepted the purge and five minutes have passed since
the last in-flight request ended.

Show staff the pending count, oldest age and last error. If purging stalls, alert them,
stop caching new files and provide a manual purge procedure. Operators who need a check
on every read can leave caching off. Withdrawal can't recall downloads or remove
third-party search results.

## Shopping links across public pages

If a compatible shopping extension is installed, add one switch in
**Administration → Shopping links**, above the account list:

> **Use shopping links on all public pages**
>
> Apply approved affiliate links to eligible retailer links across public
> communities and forums. Your instance can earn a commission.
> Private conversations keep their existing settings.

### Settings and permissions

- `public_shopping_links_enabled` defaults to false. Changing it requires
  `extensions.manage`, is audited and uses the
  [vendor API's version checks](../backend/app/api/vendor.py).
- Store it separately from merchant rows so syncs, imports and partial saves can't
  reset it.
- Hide the switch when the extension doesn't support it. Show available programs and
  explain missing prerequisites. Turning it off must always work.
- Add **Allow shopping links** to the guild's public settings when available. One
  choice covers eligible content in all its public forums. A guild that declines can
  still publish and appear in Discover.
- An extension failure must never stop someone from reading a page.

### Extension changes

Add an optional public rules callback to the [vendor contract](../backend/app/vendor.py).
Ship the separate shopping extension's update alongside core, and update
[ShoppingAdmin](../frontend/src/lib/vendor/ShoppingAdmin.svelte), the merchant editor
and bulk controls.

The publishing hostname and public placements need their own explicit approval.
Existing chat approval doesn't count. Stop using a merchant if it's suspended, expires,
fails verification or changes publisher credentials.

### Which links change

The switch covers **every eligible outbound retail link** in public content. This
includes profiles, directory excerpts, link cards, forum topics and replies. Nobody has to set up individual links, and both author and guild commercial
permissions still apply.

Use the publishing instance's approved rules. Never use a reader's home server, a tag
supplied by the guild or the signed-in chat endpoint.

Change links while rendering the page and keep the originals in storage. If anything is
uncertain, use the original. Match the
[existing URL safeguards](../frontend/src/lib/vendor/links.ts) and ranking, and skip:

- links with existing attribution, and signed or sensitive URLs;
- private destinations and unsupported hosts;
- internal navigation, media, reports, invitations and policy links.

Never add personal or conversation identifiers, prefetch tagged destinations or generate
automatic retailer previews.

### Visitor choice and disclosure

Public reading works equally well without shopping links. Offer **Shopping preferences**
without login, including an off choice. Use clearly marked direct links where permitted,
and ordinary links until any required consent is given. Tracking redirects through third
parties need separate, affirmative consent. Respect privacy signals.

Keep the visitor's choice first-party and separate from signed-in chat settings. Render
it per request with `no-store`. Turning off or removing the extension restores the
original links on the next page load.

Explain who earns commission near the recommendation. Mark paid links `rel="sponsored"`
and add `ugc` for user contributions. Update the
[privacy page](../frontend/src/routes/privacy/+page.svelte) to separate public placements
from the opt-in chat feature.

### Amazon US

Register the actual website, and keep automatic Amazon links off until Amazon confirms
the placement is allowed. Show the
[required disclosure](https://affiliate-program.amazon.com/help/node/topic/GHQNZAU6669EZS98)
and identify Amazon as the destination. Don't ask people to “support Kaede,” offer
incentives, hide redirects or scrape product details.

Kaede normally sends no referrer. For eligible Amazon links on public pages, set
`referrerpolicy="origin"` and omit `noreferrer`. Amazon then receives only
`https://kaede.chat/`, never the page path. Other instances use their own origin. Every
other link and all private chat keep `no-referrer`. Confirm with Amazon that this meets
its [program policies](https://affiliate-program.amazon.com/help/operating/policies).

Approval never extends automatically to other operators, private chat or native apps.

## Production release checklist

These checks all belong to the same release. Enable the feature only after the full path
works on the deployed versions.

### Operations and moderation

- [ ] Check the [operator policy configuration](operator.md#public-landing-and-operator-policies)
  and require a working reporting path before publishing can be enabled.
- [ ] Publish dated policies for publication rights, indexing, removal, commercial use
  and visitor choices. Review privacy, advertising and child safety duties for the
  operator's markets.
- [ ] Add rate-limited reporting under `/api/v1/public/reports` that works without an
  account and gives a receipt. Require
  [Turnstile](../backend/app/auth/turnstile.py) on signed-out reports whenever the
  instance has it enabled, and verify it on the server. When it's off, use strict rate
  limits.
- [ ] Staff a queue for privacy, copyright, abuse and urgent safety reports. Add a
  copyright category, and support guest reports in the
  [report schema](../backend/app/db/bot_models.py) and
  [safety cases](../backend/app/safety/models.py) without inventing a user.
- [ ] Validate public target IDs, prevent enumeration and restrict contact details.
  Never require people to upload the content they're reporting.
- [ ] Keep restricted routing for child-safety cases. Test escalation, takedown, appeal
  and audited restoration.

### Deploy and recover

- [ ] Update setup, preflight, role-specific
  [environment keys](../deploy/kubernetes/environment-keys.json), nginx, Caddy,
  development and Kubernetes configurations together.
- [ ] Document activation, limits, cache purge and recovery in the existing operator guide.
- [ ] Deploy in order: additive schema, API, workers, edge, frontend, then the compatible
  optional extension. Keep publishing off while versions are mixed.
- [ ] Test that an upgrade stays private by default. Test a restore with publishing paused
  until withdrawals are reconciled.
- [ ] Test rollback: block public routes, purge caches, drain jobs and revert compatible
  binaries without losing consent or deletion records.

### Authorization and privacy

- [ ] Test mismatched owner domains, signed-out writes, live and simultaneous edits, and
  missed trigger events.
- [ ] Test the first-post confirmation, rejected posts from older apps, and members-only
  posts from remote accounts, bots and webhooks. Check that topics from before the switch
  stay private until published, including their new replies, and that turning a forum off and on restores
  nothing.
- [ ] Test withdrawal, ownership transfer and reversal, role changes, encryption, safety
  holds, old clients, crossposts and bulk deletion.
- [ ] Check every URL, preview, count and search surface while signed out. Confirm private
  APIs and other instances expose nothing new.

### Storage and CDN

- [ ] Run the same scenarios on Garage and external S3, with and without a cache.
- [ ] Verify a cold miss and warm hit, blocked origins after withdrawal, and purge failure
  and recovery.
- [ ] Test shared private duplicates, missing renditions, interrupted and oversized
  streams, seeking and range errors.
- [ ] Under concurrent slow downloads, show bounded memory and zero media temp-file writes
  at the API and nginx. Stalled and trickling clients must be cut off, and no download may
  hold a database connection. Chat must stay responsive with every public stream slot full.

### Shopping

- [ ] Test absent, legacy, disabled and enabled extensions, with public-only and chat-only
  merchants.
- [ ] Test signed-out and signed-in readers, opt-out, invalidation on sync, existing tags
  and publisher isolation. Share [link cases](../frontend/src/lib/vendor/links.cases.json)
  across server and client tests.
- [ ] On every public page type, verify the rendered links, origin-only Amazon referrer,
  disclosure and off switch.

### User experience

- [ ] Inspect the custom homepage, directory, forum, topic, confirmation, settings and
  reports at 360, 768 and 1440 px.
- [ ] Test keyboard navigation, screen reader labels, zoom, long translations, empty
  results, loading, failures and double clicks.
- [ ] Check that Discover is prominent before scrolling, and that visitors can read, share,
  report and join as intended. Keep native builds and tests in CI.

### Reliability

- [ ] Load-test anonymous search and downloads alongside active chat. Set deployment limits
  for concurrency, bytes and request rates.
- [ ] Monitor response time, errors, origin bytes, cache hit rate, report backlog and purge
  delay without recording raw searches or private URLs.
- [ ] Test emergency shutdown during an origin, CDN and vendor outage.

### Applying to Amazon

For the [Amazon application](https://affiliate-program.amazon.com/help/node/topic/G8TW5AE9XL2VX9VM),
publish original operator guides and community topics that are useful without advertising.
Check the site while signed out and aim for at least ten substantive topics with recent
activity.

Apply once the audience could generate three qualifying sales within 180 days. Amazon
decides acceptance independently of the software release.
