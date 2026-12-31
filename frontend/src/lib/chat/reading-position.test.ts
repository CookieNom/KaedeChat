// @vitest-environment happy-dom
import { afterEach, describe, expect, it } from 'vitest';
import {
  bottomReadingPosition,
  captureViewportPosition,
  clearReadingPosition,
  readReadingPosition,
  readingPositionKey,
  resetReadingPositionsForTests,
  restoreViewportPosition,
  saveReadingPosition
} from './reading-position';

afterEach(() => {
  resetReadingPositionsForTests();
});

describe('reading-position store', () => {
  it('saves, reads, and clears positions scoped by account and channel', () => {
    const aliceKey = readingPositionKey('1@a.example', '10@a.example');
    const bobKey = readingPositionKey('2@a.example', '10@a.example');
    const pos = {
      atBottom: false,
      anchorKey: 'message:42@a.example',
      anchorOffset: -12,
      messageRef: '42@a.example',
      scrollTop: 320
    };

    saveReadingPosition(aliceKey, pos);
    expect(readReadingPosition(aliceKey)).toEqual(pos);
    expect(readReadingPosition(bobKey)).toBeNull();

    saveReadingPosition(aliceKey, bottomReadingPosition(900));
    expect(readReadingPosition(aliceKey)).toEqual(bottomReadingPosition(900));

    clearReadingPosition(aliceKey);
    expect(readReadingPosition(aliceKey)).toBeNull();
  });

  it('captures and restores the anchored message offset without snapping to bottom', () => {
    const viewport = document.createElement('div');
    const row1 = document.createElement('div');
    row1.dataset.virtualKey = 'message:1@a.example';
    const row2 = document.createElement('div');
    row2.dataset.virtualKey = 'message:2@a.example';
    viewport.append(row1, row2);
    document.body.append(viewport);

    viewport.scrollTop = 250;
    viewport.getBoundingClientRect = () => ({ top: 100, bottom: 500 }) as DOMRect;
    row1.getBoundingClientRect = () => ({ top: 40, bottom: 90 }) as DOMRect;
    row2.getBoundingClientRect = () => ({ top: 88, bottom: 160 }) as DOMRect;

    const captured = captureViewportPosition(viewport, false);
    expect(captured).toEqual({
      atBottom: false,
      anchorKey: 'message:2@a.example',
      anchorOffset: -12,
      messageRef: '2@a.example',
      scrollTop: 250
    });

    // Simulate layout shift where row2 moved down by 40px after reloading.
    viewport.scrollTop = 0;
    row2.getBoundingClientRect = () => ({ top: 128, bottom: 200 }) as DOMRect;
    expect(restoreViewportPosition(viewport, captured)).toBe(true);
    expect(viewport.scrollTop).toBe(40);

    viewport.remove();
  });

  it('falls back to saved scrollTop when the anchor element is absent', () => {
    const viewport = document.createElement('div');
    viewport.scrollTop = 0;
    const restored = restoreViewportPosition(viewport, {
      atBottom: false,
      anchorKey: 'message:missing@a.example',
      anchorOffset: 0,
      messageRef: 'missing@a.example',
      scrollTop: 410
    });
    expect(restored).toBe(true);
    expect(viewport.scrollTop).toBe(410);
  });

  it('does not restore when the saved position was at bottom', () => {
    const viewport = document.createElement('div');
    viewport.scrollTop = 123;
    expect(restoreViewportPosition(viewport, bottomReadingPosition(500))).toBe(false);
    expect(viewport.scrollTop).toBe(123);
  });
});
