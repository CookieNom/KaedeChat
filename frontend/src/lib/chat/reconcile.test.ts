import { describe, expect, it } from 'vitest';
import type { Message } from './types';
import {
  applyMessageDeliveryUpdate,
  failPendingMessage,
  LoadFence,
  mergeMessageSnapshot,
  mergeMessageUpdate,
  messageDeliveryFailure,
  messageSendFailure,
  messageReferenceTarget,
  resolvedReferencedMessage,
  reconcileMessage
} from './reconcile';
import { applyContentSafetyUpdate, protectMessage } from './content-safety.svelte';

function message(id: string, nonce: string | null = null, pending = false): Message {
  return {
    id,
    origin_domain: id.startsWith('pending-') ? '' : 'chat.example',
    channel_id: '1',
    channel_domain: 'chat.example',
    author_id: '2',
    author_domain: 'chat.example',
    author: null,
    content: id,
    message_type: 0,
    flags: 0,
    client_nonce: nonce,
    referenced_message_id: null,
    referenced_message_domain: null,
    mention_user_refs: [],
    edited_at: null,
    deleted_at: null,
    created_at: '2026-07-20T00:00:00Z',
    pending
  };
}

describe('chat completion races', () => {
  it('restores the authored timestamp only after a pending safety hold is released', () => {
    const original = {
      ...message('9301'),
      edited_at: '2026-07-20T00:01:00Z',
      safety_state: null,
      safety_locked: false,
      safety_updated_at: '2026-07-20T02:00:00Z'
    };
    const event = {
      message_refs: ['9301@chat.example'],
      attachment_refs: [],
      reason: 'Review'
    };
    applyContentSafetyUpdate({ ...event, state: 'pending_review' });
    const pending = protectMessage({
      ...original,
      edited_at: '2026-07-20T01:00:00Z',
      safety_updated_at: '2026-07-20T01:00:00Z'
    });
    expect(mergeMessageUpdate(pending, original)).toBe(pending);
    applyContentSafetyUpdate({ ...event, state: 'released' });
    expect(mergeMessageUpdate(pending, original)).toMatchObject({
      content: '9301',
      edited_at: original.edited_at,
      safety_state: null,
      safety_locked: false
    });
    expect(reconcileMessage([pending], original)).toEqual([original]);
    expect(mergeMessageUpdate(original, pending)).toBe(original);
    expect(mergeMessageSnapshot([original], [pending], { authoritative: true })).toEqual([
      original
    ]);
  });

  it('upgrades an encrypted gateway echo when local verification finishes later', () => {
    const echo = { ...message('12', 'a'), content: null, e2ee: { ciphertext: 'sealed' } };
    const verified = { ...echo, e2ee_verified: true, decrypted_content: 'hello' };
    const afterGateway = reconcileMessage([message('pending-a', 'a', true)], echo);
    const afterVerification = reconcileMessage(afterGateway, verified);
    expect(afterVerification).toEqual([verified]);
    expect(reconcileMessage(afterVerification, echo)).toEqual([verified]);
    const edited = { ...echo, e2ee: { ciphertext: 'edited' } };
    expect(reconcileMessage([edited], verified)).toEqual([edited]);
    const deleted = { ...echo, deleted_at: '2026-07-20T01:00:00Z' };
    expect(reconcileMessage([deleted], verified)).toEqual([deleted]);
    expect(reconcileMessage([verified], { ...verified, decrypted_content: 'duplicate' })).toEqual([
      verified
    ]);
  });

  it('reconciles a gateway echo with an optimistic REST send exactly once', () => {
    const optimistic = message('pending-a', 'a', true);
    const saved = message('12', 'a');
    const afterGateway = reconcileMessage([message('10'), optimistic], saved);
    const afterRest = reconcileMessage(afterGateway, saved);
    expect(afterRest.map((item) => item.id)).toEqual(['10', '12']);
  });

  it('keeps a type-21 wrapper clean while resolving its nested source message', () => {
    const source = { ...message('12'), channel_id: '1', content: 'Original body' };
    const starter = {
      ...message('12'),
      channel_id: '20',
      content: null,
      message_type: 21,
      message_reference: {
        type: 0,
        message_id: '12',
        message_domain: 'chat.example',
        channel_id: '1',
        channel_domain: 'chat.example'
      },
      referenced_message: source
    };

    expect(resolvedReferencedMessage(starter, [])).toEqual(source);
    expect(messageReferenceTarget(starter)).toEqual({
      id: '12',
      origin_domain: 'chat.example',
      channel_id: '1',
      channel_domain: 'chat.example'
    });
  });

  it('does not mark a gateway-confirmed message failed when the REST response is lost', () => {
    const optimistic = message('pending-a', 'a', true);
    const confirmed = message('12', 'a');
    const afterGateway = reconcileMessage([optimistic], confirmed);

    expect(failPendingMessage(afterGateway, 'a')).toEqual([confirmed]);
    expect(failPendingMessage([optimistic], 'a')[0]).toMatchObject({
      pending: false,
      failed: true
    });
  });

  it('shows the AutoMod author message without offering a retry', () => {
    const code = 'MESSAGE_BLOCKED_BY_AUTO_MOD';
    const failure = messageSendFailure(code, { message: 'QA block test' });
    expect(messageDeliveryFailure({ code, reason: 'QA block test' })).toEqual(failure);
    expect(failPendingMessage([message('pending-a', 'a', true)], 'a', failure)[0]).toMatchObject({
      pending: false,
      failed: true,
      failure_reason: 'QA block test',
      retryable: false
    });
    expect(messageDeliveryFailure({ code: 'MESSAGE_BLOCKED_BY_AUTO_MOD' })).toEqual({
      reason: 'This message was blocked by AutoMod.',
      retryable: false
    });
  });

  it('retains an actionable failure reason and can disable futile retries', () => {
    const reason = 'Moderator timeout: spam';
    const failed = failPendingMessage([message('pending-a', 'a', true)], 'a', {
      reason,
      retryable: false
    })[0];

    expect(failed).toMatchObject({
      pending: false,
      failed: true,
      failure_reason: reason,
      retryable: false
    });
  });

  it('does not regress a terminal delivery update when the original POST response arrives later', () => {
    const delivered = { ...message('12', 'a'), delivery_status: 'delivered' as const };
    const originalResponse = { ...message('12', 'a'), delivery_status: 'pending' as const };

    expect(reconcileMessage([delivered], originalResponse)).toEqual([delivered]);
  });

  it('fences a history completion after navigation starts', () => {
    const fence = new LoadFence();
    const first = fence.begin();
    const second = fence.begin();
    expect(fence.isCurrent(first)).toBe(false);
    expect(fence.isCurrent(second)).toBe(true);
  });

  it('recovered confirmed/pending nonce reconciliation', () => {
    const pending = message('pending-a', 'a', true);
    const confirmed = message('14', 'b');
    const recovered = message('12', 'a');

    const merged = mergeMessageSnapshot([message('10'), pending, confirmed], [recovered]);

    expect(merged.map((item) => item.id)).toEqual(['10', '12', '14']);
    expect(merged.some((item) => item.id === 'pending-a')).toBe(false);
  });

  it('treats the latest recovery window as authoritative without dropping older history', () => {
    const locallyConfirmed = message('15', 'local');
    const pending = message('pending-b', 'b', true);
    const merged = mergeMessageSnapshot(
      [message('5'), message('10'), message('11'), message('12'), locallyConfirmed, pending],
      [message('10'), message('12')],
      {
        authoritative: true,
        preserveNonces: new Set(['local'])
      }
    );

    expect(new Set(merged.map((item) => item.id))).toEqual(
      new Set(['5', '10', '12', '15', 'pending-b'])
    );
  });

  it('removes confirmed rows missing from a complete recovery snapshot', () => {
    expect(
      mergeMessageSnapshot([message('5'), message('10')], [message('10')], {
        authoritative: true,
        complete: true
      }).map((item) => item.id)
    ).toEqual(['10']);
  });

  it('reports whether a delivery update had a server message to update', () => {
    const update = {
      message_id: '12',
      message_domain: 'chat.example',
      channel_id: '1',
      channel_domain: 'chat.example',
      status: 'failed' as const,
      code: 'KAED_FED_DELIVERY_EXPIRED'
    };

    const missing = applyMessageDeliveryUpdate([message('pending-a', 'a', true)], update);
    expect(missing.matched).toBe(false);

    const applied = applyMessageDeliveryUpdate([message('12', 'a')], update);
    expect(applied.matched).toBe(true);
    expect(applied.messages[0]).toMatchObject({ delivery_status: 'failed', failed: true });
  });

  it('turns an asynchronous timeout rejection into a non-retryable explanation', () => {
    const applied = applyMessageDeliveryUpdate([message('12', 'a')], {
      message_id: '12',
      message_domain: 'chat.example',
      channel_id: '1',
      channel_domain: 'chat.example',
      status: 'failed',
      code: 'MEMBER_TIMED_OUT',
      timeout_indefinite: true,
      reason: 'Repeated spam'
    });

    expect(applied.messages[0]).toMatchObject({
      failed: true,
      failure_reason: expect.stringMatching(/timed out.*indefinite.*Repeated spam/i),
      retryable: false
    });
  });

  it('explains a remote DM capacity rejection on the failed message', () => {
    const applied = applyMessageDeliveryUpdate([message('12', 'a')], {
      message_id: '12',
      message_domain: 'chat.example',
      channel_id: '1',
      channel_domain: 'chat.example',
      status: 'failed',
      code: 'KAED_FED_DM_STORAGE_QUOTA_EXCEEDED'
    });

    expect(applied.messages[0]).toMatchObject({
      failed: true,
      failure_reason: expect.stringMatching(/direct.message.*(cache|storage|capacity)/i),
      retryable: true
    });
  });

  it('resolves terminal federation delivery failures with actionable retry state', () => {
    const expired = applyMessageDeliveryUpdate([message('12', 'a')], {
      message_id: '12',
      message_domain: 'chat.example',
      channel_id: '1',
      channel_domain: 'chat.example',
      status: 'failed',
      code: 'KAED_FED_DELIVERY_EXPIRED'
    });
    expect(expired.messages[0]).toMatchObject({
      failed: true,
      failure_reason: expect.stringMatching(/delivery.*(ended|expired)/i),
      retryable: true
    });

    const oversized = applyMessageDeliveryUpdate([message('13', 'b')], {
      message_id: '13',
      message_domain: 'chat.example',
      channel_id: '1',
      channel_domain: 'chat.example',
      status: 'failed',
      code: 'KAED_FED_EVENT_TOO_LARGE'
    });
    expect(oversized.messages[0]).toMatchObject({
      failed: true,
      failure_reason: expect.stringMatching(/(too large|size.*limit)/i),
      retryable: false
    });
  });

  it('explains remote identity capacity and keeps automatic retries non-actionable', () => {
    const applied = applyMessageDeliveryUpdate([message('12', 'a')], {
      message_id: '12',
      message_domain: 'chat.example',
      channel_id: '1',
      channel_domain: 'chat.example',
      status: 'retrying',
      code: 'KAED_FED_IDENTITY_STORAGE_QUOTA_EXCEEDED'
    });

    expect(applied.messages[0]).toMatchObject({
      delivery_status: 'retrying',
      failed: false,
      failure_reason: expect.stringMatching(/remote.*account/i)
    });
    expect(applied.messages[0].failure_reason).toMatch(/retry.*automatic/i);
    expect(applied.messages[0].failure_reason).not.toContain('try again');
    expect(applied.messages[0].retryable).toBeUndefined();
  });
});

it('does not let late edits resurrect tombstones or replace newer edits', async () => {
  const { mergeMessageUpdate } = await import('./reconcile');
  const deleted = { ...message('12'), deleted_at: '2026-09-25T10:00:00Z' };
  expect(mergeMessageUpdate(deleted, message('12'))).toBe(deleted);
  const latest = { ...message('12'), edited_at: '2026-09-25T11:00:00Z' };
  expect(mergeMessageUpdate(latest, { ...message('12'), edited_at: '2026-09-25T10:00:00Z' })).toBe(
    latest
  );
});

it('never inherits verification across encrypted edits or accepts server verification fields', async () => {
  const { mergeMessageUpdate, verifiedMessageContent } = await import('./reconcile');
  const original = {
    ...message('12'),
    e2ee: { ciphertext: 'old' },
    e2ee_verified: true,
    decrypted_content: 'old secret'
  };
  const forged = {
    ...message('12'),
    e2ee: { ciphertext: 'new' },
    e2ee_verified: true,
    decrypted_content: 'forged'
  };
  expect(verifiedMessageContent(mergeMessageUpdate(original, forged))).toBeNull();
  expect(
    verifiedMessageContent(mergeMessageUpdate(original, { ...forged, e2ee: null }))
  ).toBeNull();
  expect(
    verifiedMessageContent(
      mergeMessageUpdate(original, { ...forged, decrypted_content: 'verified' }, true)
    )
  ).toBe('verified');
});
