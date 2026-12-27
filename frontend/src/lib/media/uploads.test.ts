import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { uploadObject, type UploadTicket } from './uploads';

class FakeXMLHttpRequest {
  static latest: FakeXMLHttpRequest | null = null;
  upload = { onprogress: null as ((event: ProgressEvent) => void) | null };
  onload: (() => void) | null = null;
  onerror: (() => void) | null = null;
  ontimeout: (() => void) | null = null;
  onabort: (() => void) | null = null;
  status = 0;
  timeout = 0;
  aborted = false;

  constructor() {
    FakeXMLHttpRequest.latest = this;
  }

  open(): void {}
  setRequestHeader(): void {}
  send(): void {}

  abort(): void {
    this.aborted = true;
    this.onabort?.();
  }
}

function ticket(): UploadTicket {
  return {
    id: '9223372036854775807',
    origin_domain: 'alpha.localhost',
    filename: 'paper.png',
    content_type: 'image/png',
    size: 8,
    upload_url: 'https://media.alpha.localhost/object',
    upload_method: 'PUT',
    expires_at: new Date(0).toISOString()
  };
}

describe('media upload contracts', () => {
  beforeEach(() => {
    vi.stubGlobal('fetch', async () =>
      Response.json({ KAEDE_MEDIA_PUBLIC_BASE_URL: 'https://media.alpha.localhost' })
    );
  });

  it('rejects another origin before sending the file', async () => {
    vi.stubGlobal('XMLHttpRequest', FakeXMLHttpRequest);
    await expect(
      uploadObject(
        { ...ticket(), upload_url: 'https://media.beta.localhost/object' },
        new File(['content'], 'paper.bin'),
        vi.fn()
      )
    ).rejects.toThrow(/upload address/);
    expect(FakeXMLHttpRequest.latest).toBeNull();
  });

  it('binds a remote guild asset to the requested authority and exact ticket origin', async () => {
    vi.stubGlobal('XMLHttpRequest', FakeXMLHttpRequest);
    const remote = {
      ...ticket(),
      origin_domain: 'beta.localhost',
      media_origin: 'https://media.beta.localhost:18443',
      upload_url: 'https://media.beta.localhost:18443/object'
    };
    const file = new File(['content'], 'paper.bin');
    for (const [value, authority] of [
      [remote, undefined],
      [remote, '1@other.localhost'],
      [{ ...remote, media_origin: 'https://media.beta.localhost' }, '1@beta.localhost'],
      [
        {
          ...remote,
          media_origin: 'https://other.localhost',
          upload_url: 'https://other.localhost/object'
        },
        '1@beta.localhost'
      ]
    ] as const) {
      await expect(uploadObject(value, file, vi.fn(), undefined, authority)).rejects.toThrow(
        /upload address/
      );
      expect(FakeXMLHttpRequest.latest).toBeNull();
    }
    const request = uploadObject(remote, file, vi.fn(), undefined, '1@beta.localhost');
    await vi.waitFor(() => expect(FakeXMLHttpRequest.latest).not.toBeNull());
    const xhr = FakeXMLHttpRequest.latest!;
    xhr.status = 200;
    xhr.onload?.();
    await request;
  });

  afterEach(() => {
    FakeXMLHttpRequest.latest = null;
    vi.unstubAllGlobals();
  });

  it('aborts an in-flight object upload with its route signal', async () => {
    vi.stubGlobal('XMLHttpRequest', FakeXMLHttpRequest as unknown as typeof XMLHttpRequest);
    const controller = new AbortController();
    const request = uploadObject(
      ticket(),
      new File(['content'], 'paper.bin', { type: 'application/octet-stream' }),
      vi.fn(),
      controller.signal
    );

    await vi.waitFor(() => expect(FakeXMLHttpRequest.latest).not.toBeNull());
    controller.abort();

    await expect(request).rejects.toMatchObject({ name: 'AbortError' });
    expect(FakeXMLHttpRequest.latest?.aborted).toBe(true);
  });

  it('gives connection guidance when media storage is unreachable', async () => {
    vi.stubGlobal('XMLHttpRequest', FakeXMLHttpRequest as unknown as typeof XMLHttpRequest);
    const request = uploadObject(
      ticket(),
      new File(['content'], 'paper.bin', { type: 'application/octet-stream' }),
      vi.fn()
    );

    await vi.waitFor(() => expect(FakeXMLHttpRequest.latest).not.toBeNull());

    FakeXMLHttpRequest.latest?.onerror?.();

    await expect(request).rejects.toThrow(/media storage.*connection.*(try|retry)/i);
  });

  it('explains an expired or rejected signed upload instead of showing only a status code', async () => {
    vi.stubGlobal('XMLHttpRequest', FakeXMLHttpRequest as unknown as typeof XMLHttpRequest);
    const request = uploadObject(
      ticket(),
      new File(['content'], 'paper.bin', { type: 'application/octet-stream' }),
      vi.fn()
    );
    await vi.waitFor(() => expect(FakeXMLHttpRequest.latest).not.toBeNull());
    if (FakeXMLHttpRequest.latest) FakeXMLHttpRequest.latest.status = 403;

    FakeXMLHttpRequest.latest?.onload?.();

    await expect(request).rejects.toThrow(/upload authorization.*file.*retry/i);
  });

  it('frames a JPEG guild icon upload for native_upload_object on native desktop', async () => {
    const invoke = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal('window', { __TAURI__: { core: { invoke } } });

    // Minimal valid baseline JPEG (SOI + SOS + scan data + EOI).
    const jpegBytes = new Uint8Array([0xff, 0xd8, 0xff, 0xda, 0x00, 0x02, 0x11, 0x22, 0xff, 0xd9]);
    const uploadTicket: UploadTicket = {
      ...ticket(),
      filename: 'server-icon.jpg',
      content_type: 'image/jpeg',
      size: jpegBytes.length
    };
    const file = new File([jpegBytes], 'server-icon.jpg', { type: 'image/jpeg' });
    const progress: number[] = [];

    await uploadObject(uploadTicket, file, (value) => progress.push(value));

    expect(progress).toEqual([1, 100]);
    expect(invoke).toHaveBeenCalledTimes(1);
    const [command, payload] = invoke.mock.calls[0];
    expect(command).toBe('native_upload_object');
    expect(payload).toBeInstanceOf(Uint8Array);
    const view = new DataView(payload.buffer, payload.byteOffset, payload.byteLength);
    const ticketLength = view.getUint32(0, true);
    const decodedTicket = JSON.parse(
      new TextDecoder().decode(payload.subarray(4, 4 + ticketLength))
    );
    expect(decodedTicket).toEqual(uploadTicket);
    expect(Array.from(payload.subarray(4 + ticketLength))).toEqual(Array.from(jpegBytes));
  });

  it('aborts a native desktop upload before invoking native_upload_object', async () => {
    const invoke = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal('window', { __TAURI__: { core: { invoke } } });
    const controller = new AbortController();
    controller.abort();

    await expect(
      uploadObject(
        ticket(),
        new File(['content'], 'paper.bin', { type: 'application/octet-stream' }),
        vi.fn(),
        controller.signal
      )
    ).rejects.toMatchObject({ name: 'AbortError' });
    expect(invoke).not.toHaveBeenCalled();
  });
});
