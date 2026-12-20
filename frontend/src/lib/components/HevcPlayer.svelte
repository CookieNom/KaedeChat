<script lang="ts">
  import { onMount } from 'svelte';
  import type { VideoSample } from 'mediabunny';
  import type { HevcClip } from '$lib/media/hevc';
  import { t } from '$lib/ui/locale';
  import Icon from './Icon.svelte';

  let {
    clip,
    label,
    viewer = false,
    onready,
    onfailure
  }: {
    clip: HevcClip;
    label: string;
    viewer?: boolean;
    onready: () => void;
    onfailure: () => void;
  } = $props();

  let root: HTMLDivElement;
  let canvas: HTMLCanvasElement;
  let playing = $state(false);
  let loading = $state(true);
  let position = $state(0);
  let scrub = $state<number>();
  const shownPosition = $derived(scrub ?? position);
  let muted = $state(false);
  let volume = $state(1);
  let audioFailed = $state(false);
  let fullscreen = $state(false);
  let generation = 0;
  let audio: AudioContext | undefined;
  let gain: GainNode | undefined;
  let start = 0;
  let animation = 0;
  let releaseFrames: (() => void) | undefined;

  const time = (s: number) =>
    `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, '0')}`;
  function draw(frame: VideoSample) {
    if (canvas.width !== frame.displayWidth || canvas.height !== frame.displayHeight) {
      canvas.width = frame.displayWidth;
      canvas.height = frame.displayHeight;
    }
    frame.draw(canvas.getContext('2d')!, 0, 0);
  }

  // Only the open viewer keeps a decoder warm. Inline chat previews must
  // release their sessions immediately, even in a long list of attachments.
  let previewStream: AsyncIterator<VideoSample> | undefined;
  let previewFrame: VideoSample | undefined;
  let expiry: ReturnType<typeof setTimeout> | undefined;

  function releasePreview() {
    clearTimeout(expiry);
    previewFrame?.close();
    previewFrame = undefined;
    void previewStream?.return?.().catch(() => {});
    previewStream = undefined;
  }

  async function* playback(at: number) {
    if (!previewStream || !previewFrame || at !== 0) {
      yield* clip.video.samples(at + clip.offset);
      return;
    }
    clearTimeout(expiry);
    const stream = previewStream;
    const first = previewFrame;
    previewStream = undefined;
    previewFrame = undefined;
    try {
      yield first;
      while (true) {
        const next = await stream.next();
        if (next.done) break;
        yield next.value;
      }
    } finally {
      await stream.return?.();
    }
  }

  function stop(keepPreview = false) {
    if (!keepPreview) releasePreview();
    ++generation;
    cancelAnimationFrame(animation);
    releaseFrames?.();
    releaseFrames = undefined;
    playing = false;
    if (audio) void audio.close();
    audio = undefined;
    gain = undefined;
  }

  function failed(id: number) {
    if (id !== generation) return;
    stop();
    onfailure();
  }

  async function preview(at: number) {
    stop();
    const id = generation;
    position = at;
    loading = true;
    try {
      const timestamp = Math.max(clip.firstFrame, at + clip.offset);
      if (viewer && at === 0) {
        previewStream = clip.video.samples(timestamp)[Symbol.asyncIterator]();
        const first = await previewStream.next();
        if (first.done) throw new Error('No video frame');
        if (id !== generation) {
          first.value.close();
          return;
        }
        previewFrame = first.value;
        draw(previewFrame);
        expiry = setTimeout(releasePreview, 10000);
      } else {
        const frame = await clip.video.getSample(timestamp);
        if (!frame) throw new Error('No video frame');
        try {
          if (id !== generation) return;
          draw(frame);
        } finally {
          frame.close();
        }
      }
      loading = false;
      onready();
    } catch {
      failed(id);
    }
  }

  // AudioContext is the presentation clock. Queue at most half a second ahead.
  async function schedule(id: number, at: number, context: AudioContext, output: GainNode) {
    if (!clip.audio || audioFailed) return;
    for await (const { buffer, timestamp } of clip.audio.buffers(at)) {
      while (id === generation && timestamp + start > context.currentTime + 0.5) {
        await new Promise((resolve) => setTimeout(resolve, 50));
      }
      if (id !== generation) break;
      const when = timestamp + start;
      const skip = Math.max(0, context.currentTime - when, at - timestamp);
      if (skip >= buffer.duration) continue;
      const source = context.createBufferSource();
      source.buffer = buffer;
      source.connect(output);
      source.start(when + skip, skip);
    }
  }

  async function play(at: number) {
    stop(at === 0);
    const id = generation;
    playing = true;
    position = at;
    try {
      const context = new AudioContext();
      audio = context;
      const output = context.createGain();
      gain = output;
      gain.gain.value = muted ? 0 : volume;
      gain.connect(context.destination);
      await context.resume();
      if (id !== generation) return;
      const frames: VideoSample[] = [];
      let wake: (() => void) | undefined;
      let ended = false;
      let started = false;
      let buffering = false;
      let lastFrameEnd = at;
      releaseFrames = () => {
        for (const frame of frames) frame.close();
        frames.length = 0;
        wake?.();
      };

      // Start quickly, then build a deeper reserve during playback. Account
      // for changes in output size as the decoder adapts to a slow device.
      const budget =
        ((navigator as Navigator & { deviceMemory?: number }).deviceMemory ?? 8) <= 4
          ? 32 << 20
          : 64 << 20;
      let bytes = 0;
      let refill = 0.4;
      let firstArrival = 0;
      let firstTimestamp = 0;
      let lastArrival = 0;
      const size = (frame: VideoSample) =>
        frame.codedWidth *
        frame.codedHeight *
        (frame.format === 'I420' || frame.format === 'NV12' ? 1.5 : 4);
      const take = () => {
        const frame = frames.shift()!;
        bytes -= size(frame);
        return frame;
      };
      const lead = () => (frames.length ? frames.at(-1)!.timestamp - frames[0].timestamp : 0);
      const full = () => frames.length >= 120 || bytes >= budget || lead() >= 2;
      const ready = () => {
        if (ended || full()) return true;
        if (!frames.length) return false;
        // Some hardware decoders stop producing until a surface is returned.
        if (performance.now() - lastArrival > 1200) return true;
        const buffered = lead();
        const minimum = started ? refill : 0.3;
        if (buffered < minimum && (started || frames.length < 12)) return false;
        // Reserve the predicted shortfall up front on slow devices. Measure
        // only continuous production while the presentation clock is held.
        const elapsed = (lastArrival - firstArrival) / 1000;
        const span = frames.at(-1)!.timestamp - firstTimestamp;
        if (firstTimestamp !== frames[0].timestamp && span < 0.3) return false;
        if (elapsed < 0.15) return true;
        const remaining = clip.duration - position;
        const deficit = remaining * (1 - (0.85 * span) / elapsed);
        return buffered >= Math.min(2, deficit);
      };
      const tick = () => {
        if (id !== generation) return;
        try {
          if ((!started || buffering) && ready()) {
            if (!started) {
              start = context.currentTime + 0.08 - at - clip.offset;
              started = true;
              void schedule(id, at + clip.offset, context, output).catch(() => {
                if (id === generation) audioFailed = true;
              });
            } else {
              buffering = false;
              void context.resume().catch(() => failed(id));
            }
          }
          if (started && !buffering) {
            const now = context.currentTime - start;
            // Present only the newest due frame. Drawing stale frames in sequence
            // costs another canvas upload for each frame and compounds the lag.
            while (frames.length > 1 && frames[1].timestamp <= now) take().close();
            if (frames.length && frames[0].timestamp <= now) {
              const frame = take();
              try {
                draw(frame);
                lastFrameEnd = frame.timestamp - clip.offset + (frame.duration || 0);
              } finally {
                frame.close();
              }
              wake?.();
              wake = undefined;
            }
            position = Math.min(clip.duration, Math.max(at, now - clip.offset));
            if (!frames.length && ended && position >= clip.duration) {
              stop();
              return;
            }
            // Freeze the presentation clock and already scheduled audio together.
            // The decoder keeps running until there is enough video to resume.
            if (!frames.length && !ended && now - clip.offset > lastFrameEnd + 0.1) {
              refill = Math.min(2, refill * 2);
              buffering = true;
              void context.suspend().catch(() => failed(id));
            }
          }
          animation = requestAnimationFrame(tick);
        } catch {
          failed(id);
        }
      };
      tick();
      for await (const frame of playback(at)) {
        if (id !== generation) {
          frame.close();
          break;
        }
        frames.push(frame);
        bytes += size(frame);
        lastArrival = performance.now();
        // A new output resolution can require a one-off HDR lookup table.
        // Predict ongoing throughput from the new frames, not setup time.
        const previous = frames.at(-2);
        if (
          !previous ||
          previous.codedWidth !== frame.codedWidth ||
          previous.codedHeight !== frame.codedHeight
        ) {
          firstArrival = lastArrival;
          firstTimestamp = frame.timestamp;
        }
        if (full())
          await new Promise<void>((resolve) => {
            wake = resolve;
          });
        if (id !== generation) break;
      }
      ended = true;
      if (!started && !frames.length) failed(id);
    } catch {
      failed(id);
    }
  }

  function toggle() {
    if (playing) stop();
    else void play(position >= clip.duration ? 0 : position);
  }
  function seek(at: number) {
    scrub = undefined;
    if (playing && at < clip.duration) void play(at);
    else void preview(at);
  }
  onMount(() => {
    void preview(0);
    const update = () => (fullscreen = document.fullscreenElement === root);
    document.addEventListener('fullscreenchange', update);
    return () => {
      document.removeEventListener('fullscreenchange', update);
      stop();
    };
  });
  const action = $derived(playing ? $t('video_pause') : $t('ui_play_video_43e3c3b1'));
</script>

<div class="software-video" bind:this={root} data-software-playing={playing ? 'true' : undefined}>
  <button class="picture" aria-label={action} onclick={toggle} disabled={loading}>
    <canvas bind:this={canvas} aria-label={label}></canvas>
  </button>
  <div class="controls">
    <input
      class="timeline"
      type="range"
      min="0"
      max={clip.duration}
      step="0.01"
      aria-label={$t('video_seek')}
      aria-valuetext={time(shownPosition)}
      value={shownPosition}
      oninput={(e) => (scrub = e.currentTarget.valueAsNumber)}
      onpointercancel={() => (scrub = undefined)}
      onblur={() => (scrub = undefined)}
      onchange={(e) => seek(e.currentTarget.valueAsNumber)}
      disabled={loading}
    />
    <button aria-label={action} onclick={toggle} disabled={loading}>
      <svg width="18" height="18" viewBox="0 0 18 18" fill="currentColor" aria-hidden="true">
        <path d={playing ? 'M4 2H8V16H4ZM10 2H14V16H10Z' : 'M4 2L16 9L4 16Z'} />
      </svg>
    </button>
    <span class="elapsed"
      >{time(shownPosition)}<span class="total"> / {time(clip.duration)}</span></span
    >
    {#if clip.audio && !audioFailed}
      <button
        class="mute"
        aria-label={muted || !volume ? $t('ui_unmute_ce4ee4ef') : $t('ui_mute_8dd6857b')}
        onclick={() => {
          muted = !muted && volume > 0;
          if (!volume) volume = 1;
          if (gain) gain.gain.value = muted ? 0 : volume;
        }}
      >
        <Icon name="volume" />
        {#if muted || !volume}<span class="slash"></span>{/if}
      </button>
      <input
        class="volume"
        type="range"
        min="0"
        max="1"
        step="0.01"
        aria-label={$t('ui_volume_b10fb966')}
        value={muted ? 0 : volume}
        oninput={(e) => {
          muted = false;
          volume = e.currentTarget.valueAsNumber;
          if (gain) gain.gain.value = muted ? 0 : volume;
        }}
      />
    {/if}
    {#if typeof document !== 'undefined' && document.fullscreenEnabled}
      <button
        aria-label={fullscreen ? $t('voice_screen_exit_fullscreen') : $t('voice_screen_fullscreen')}
        onclick={() => (fullscreen ? document.exitFullscreen() : root.requestFullscreen())}
      >
        <Icon name={fullscreen ? 'exit-fullscreen' : 'fullscreen'} />
      </button>
    {/if}
  </div>
</div>

<style>
  .software-video {
    position: relative;
    overflow: hidden;
    max-width: 100%;
    max-height: 100%;
    border-radius: var(--video-radius, var(--radius-md));
    background: black;
    color: white;
  }
  button {
    display: grid;
    place-items: center;
    cursor: pointer;
    padding: 0;
    border: 0;
    background: transparent;
    color: inherit;
    min-width: 34px;
    min-height: 34px;
  }
  button:disabled {
    cursor: wait;
    opacity: 0.65;
  }
  button:focus-visible {
    outline: 2px solid white;
    outline-offset: -3px;
  }
  .picture {
    width: 100%;
    min-height: 110px;
    grid-template-columns: minmax(0, 1fr);
  }
  canvas {
    display: block;
    max-width: 100%;
    width: auto;
    height: auto;
    max-height: var(--video-max-height, 380px);
  }
  :global(.video-player.viewer) canvas {
    max-height: 80dvh;
  }
  .software-video:fullscreen .picture {
    height: 100%;
  }
  .software-video:fullscreen canvas {
    width: 100%;
    height: 100dvh;
    max-height: 100dvh;
    object-fit: contain;
  }
  .controls {
    position: absolute;
    inset: auto 0 0;
    background: linear-gradient(transparent, #000c 40%);
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    padding: 16px 6px 4px;
    gap: 0 4px;
    container-type: inline-size;
    font-size: 12px;
    font-variant-numeric: tabular-nums;
  }
  .controls button:hover {
    background: #ffffff30;
    border-radius: 50%;
  }
  input {
    min-width: 0;
    height: 22px;
    accent-color: var(--accent);
    cursor: pointer;
    padding: 0;
    margin: 0;
  }
  .timeline {
    flex: 1 0 100%;
    width: 100%;
  }
  .total {
    margin-left: 3px;
  }
  .mute {
    position: relative;
  }
  .slash {
    position: absolute;
    width: 21px;
    height: 2px;
    background: white;
    box-shadow: 0 1px black;
    transform: rotate(45deg);
  }
  @container (width < 205px) {
    .total {
      display: none;
    }
  }
  @container (width < 255px) {
    .volume {
      display: none;
    }
  }
  .volume {
    flex: 1;
    width: 0;
    max-width: 84px;
  }
  .elapsed {
    margin-inline-end: auto;
    white-space: nowrap;
  }
</style>
