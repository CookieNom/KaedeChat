import {
  DisconnectReason,
  ExternalE2EEKeyProvider,
  Room,
  RoomEvent,
  Track,
  type Participant,
  type TrackPublishOptions
} from 'livekit-client';
import type {
  LocalTrackPublication,
  LocalVideoTrack,
  RemoteTrack,
  RemoteTrackPublication,
  VideoCaptureOptions
} from 'livekit-client';
import { playCallSound } from './call-sounds';
import { AdaptiveVideoController, managedTrackName } from './adaptive-video';
import { userErrorMessage } from '$lib/api/client';
import type { Channel } from '$lib/chat/types';
import {
  isNativeDesktop,
  nativeInvoke,
  nativePrioritySpeakerIdentities,
  type NativeVoiceStatus
} from '$lib/platform/native';
import { desktopDiagnostics } from '$lib/platform/diagnostics.svelte';
import { base64url } from '$lib/e2ee/encoding';
import {
  loadMediaQuality,
  saveMediaQuality,
  webAudioPublishOptions,
  webCameraDefaults,
  webScreenShareOptions,
  webVideoCodecOptions,
  type MediaQualityPreferences
} from './quality';

export interface VoiceToken {
  token: string;
  url: string;
  room: string;
  generation: number;
  connection_id: string;
  expires_at: string;
  can_speak: boolean;
  can_stream: boolean;
  can_use_vad: boolean;
  bitrate: number;
  user_limit: number;
  rtc_region: string | null;
  video_quality_mode: 1 | 2;
  move_session_id?: string | null;
  e2ee: boolean;
  channel_id?: string | null;
  channel_domain?: string | null;
  encryption_policy_generation?: string | null;
  encryption_epoch?: string | null;
  media_protocol?: 'livekit-e2ee-v1' | null;
  media_suite?: 'AES-256-GCM' | null;
  media_session_id?: string | null;
  media_epoch?: string | null;
}

export type VoiceChannelPolicy = Pick<
  Channel,
  | 'id'
  | 'origin_domain'
  | 'encryption_mode'
  | 'encryption_state'
  | 'encryption_policy_generation'
  | 'encryption_epoch'
  | 'bitrate'
  | 'user_limit'
  | 'rtc_region'
  | 'video_quality_mode'
>;

export interface VoiceMediaPolicy {
  bitrate: number;
  user_limit: number;
  rtc_region: string | null;
  video_quality_mode: 1 | 2;
}

export interface ExpectedVoicePolicy extends VoiceMediaPolicy {
  e2ee: boolean;
  room: string;
  channel_id: string;
  channel_domain: string;
  encryption_policy_generation: string | null;
  encryption_epoch: string | null;
  media_protocol: 'livekit-e2ee-v1' | null;
  media_suite: 'AES-256-GCM' | null;
  media_session_id: string | null;
  media_epoch: string | null;
}

export interface VoiceTile {
  key: string;
  identity: string;
  name: string;
  source: Track.Source | 'native_camera';
  track?: Track;
  nativeFrame?: NativeVideoFrame;
  local: boolean;
}

interface NativeVideoFrame {
  width: number;
  height: number;
  rgba: Uint8ClampedArray<ArrayBuffer>;
}

interface DecodedNativeVideo {
  participant: string;
  source: Track.Source;
  local: boolean;
  removed: boolean;
  image: NativeVideoFrame;
}

function videoTileOrder(left: VoiceTile, right: VoiceTile): number {
  return (
    Number(right.source === Track.Source.ScreenShare) -
      Number(left.source === Track.Source.ScreenShare) ||
    left.identity.localeCompare(right.identity)
  );
}

// Frames and publication status arrive independently in the dock and the detached window.
export class NativeVideoPresentation {
  #frames = new Map<string, DecodedNativeVideo>();
  #peers: NativeVoiceStatus['remote_participants'];
  #localScreen = false;
  #localCamera = false;

  setStatus(status: NativeVoiceStatus, localShareStarting = false): void {
    const connected = status.state === 'connected' || status.state === 'media_error';
    this.#peers = connected ? status.remote_participants : {};
    this.setLocalCamera(connected && status.camera === true);
    // A static desktop may produce its only frame before the start command resolves.
    if (!connected || status.screen || !localShareStarting) {
      this.setLocalScreen(connected && status.screen === true);
    }
    for (const [key, frame] of this.#frames) {
      if (frame.local || !this.#peers) continue;
      const peer = this.#peers[frame.participant];
      if (
        !peer ||
        (frame.source === Track.Source.ScreenShare ? !peer.screen : peer.camera === false)
      )
        this.#frames.delete(key);
    }
  }

  setLocalCamera(active: boolean): void {
    this.#localCamera = active;
    if (!active) this.#frames.delete('local-camera');
  }

  setLocalScreen(active: boolean): void {
    this.#localScreen = active;
    if (!active) this.#frames.delete('local-screen');
  }

  clearFrames(): void {
    this.#frames.clear();
  }

  applyFrame(frame: DecodedNativeVideo): void {
    if (frame.local && frame.source === Track.Source.Camera && !this.#localCamera) return;
    const key = frame.local
      ? frame.source === Track.Source.Camera
        ? 'local-camera'
        : 'local-screen'
      : `${frame.participant}:${frame.source}`;
    if (frame.removed) this.#frames.delete(key);
    else this.#frames.set(key, frame);
  }

  tiles(): VoiceTile[] {
    const tiles: VoiceTile[] = [];
    const camera = this.#frames.get('local-camera');
    if (this.#localCamera && camera) {
      tiles.push({
        key: 'local-camera',
        name: 'You',
        identity: camera.participant,
        source: Track.Source.Camera,
        nativeFrame: camera.image,
        local: true
      });
    }
    if (this.#localScreen) {
      const frame = this.#frames.get('local-screen');
      tiles.push({
        key: 'local-screen',
        name: 'You',
        identity: frame?.participant ?? 'native-local',
        source: Track.Source.ScreenShare,
        nativeFrame: frame?.image,
        local: true
      });
    }
    for (const [identity, peer] of Object.entries(this.#peers ?? {})) {
      if (!peer.screen) continue;
      const key = `${identity}:${Track.Source.ScreenShare}`;
      tiles.push({
        key,
        name: peer.name || identity,
        identity,
        source: Track.Source.ScreenShare,
        nativeFrame: this.#frames.get(key)?.image,
        local: false
      });
    }
    for (const [key, frame] of this.#frames) {
      // Older bridges only report frames. Keep their remote camera and screen tiles.
      const peer = this.#peers?.[frame.participant];
      if (
        frame.local ||
        (this.#peers &&
          (!peer || peer.camera === false || frame.source === Track.Source.ScreenShare))
      )
        continue;
      tiles.push({
        key,
        name: peer?.name || frame.participant,
        identity: frame.participant,
        source: frame.source,
        local: false,
        nativeFrame: frame.image
      });
    }
    return tiles.sort(videoTileOrder);
  }
}

export interface VoiceParticipant {
  key: string;
  identity: string;
  name: string;
  local: boolean;
  speaking: boolean;
  microphone: boolean;
  camera: boolean;
  screen: boolean;
}

export type VoiceRoomFactory = (options: ConstructorParameters<typeof Room>[0]) => Room;

export interface SelfVoiceState {
  self_mute: boolean;
  self_deaf: boolean;
}

export type VoiceStatePublisher = (state: SelfVoiceState) => Promise<void>;

export interface BrowserVoicePermissions {
  canConnect: boolean;
  canSpeak: boolean;
  canStream: boolean;
  canUseVad: boolean;
}

const VOICE_CONNECT_TIMEOUT_MS = 15_000;
const DEFAULT_VOICE_MEDIA_POLICY: VoiceMediaPolicy = {
  bitrate: 64_000,
  user_limit: 0,
  rtc_region: null,
  video_quality_mode: 1
};

function validRtcRegion(value: unknown): value is string | null {
  if (value === null) return true;
  if (typeof value !== 'string') return false;
  const length = [...value].length;
  return length >= 1 && length <= 64;
}

function parseVoiceMediaPolicy(value: {
  bitrate: unknown;
  user_limit: unknown;
  rtc_region: unknown;
  video_quality_mode: unknown;
}): VoiceMediaPolicy | null {
  if (
    typeof value.bitrate !== 'number' ||
    !Number.isInteger(value.bitrate) ||
    value.bitrate < 8_000 ||
    value.bitrate > 384_000 ||
    typeof value.user_limit !== 'number' ||
    !Number.isInteger(value.user_limit) ||
    value.user_limit < 0 ||
    value.user_limit > 10_000 ||
    !validRtcRegion(value.rtc_region) ||
    (value.video_quality_mode !== 1 && value.video_quality_mode !== 2)
  ) {
    return null;
  }
  return {
    bitrate: value.bitrate,
    user_limit: value.user_limit,
    rtc_region: value.rtc_region,
    video_quality_mode: value.video_quality_mode
  };
}

function voiceMediaPolicyFromGrant(grant: VoiceToken): VoiceMediaPolicy | null {
  return parseVoiceMediaPolicy(grant);
}

function voiceMediaPolicyFromChannel(channel: VoiceChannelPolicy): VoiceMediaPolicy | null {
  const policy = {
    bitrate: channel.bitrate ?? DEFAULT_VOICE_MEDIA_POLICY.bitrate,
    user_limit: channel.user_limit ?? DEFAULT_VOICE_MEDIA_POLICY.user_limit,
    rtc_region: channel.rtc_region ?? DEFAULT_VOICE_MEDIA_POLICY.rtc_region,
    video_quality_mode: channel.video_quality_mode ?? DEFAULT_VOICE_MEDIA_POLICY.video_quality_mode
  };
  return parseVoiceMediaPolicy(policy);
}

function sameVoiceMediaPolicy(left: VoiceMediaPolicy, right: VoiceMediaPolicy): boolean {
  return (
    left.bitrate === right.bitrate &&
    left.user_limit === right.user_limit &&
    left.rtc_region === right.rtc_region &&
    left.video_quality_mode === right.video_quality_mode
  );
}

export class VoiceConnectionFence {
  #generation = 0;

  begin(): number {
    this.#generation += 1;
    return this.#generation;
  }

  invalidate(): void {
    this.#generation += 1;
  }

  isCurrent(generation: number): boolean {
    return generation === this.#generation;
  }
}

export async function withVoiceConnectTimeout<T>(
  operation: Promise<T>,
  timeoutMs = VOICE_CONNECT_TIMEOUT_MS
): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      operation,
      new Promise<never>((_, reject) => {
        timer = setTimeout(
          () => reject(new Error('Voice connection timed out. Try again.')),
          timeoutMs
        );
      })
    ]);
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
}

async function enableBrowserMediaEncryption(room: Room): Promise<void> {
  let acknowledge!: () => void;
  const ready = new Promise<void>((resolve) => (acknowledge = resolve));
  const check = (enabled: boolean, participant?: Participant) => {
    if (enabled && participant === room.localParticipant) acknowledge();
  };
  room.on(RoomEvent.ParticipantEncryptionStatusChanged, check);
  try {
    // The SDK resolves setE2EEEnabled before the encryption worker acknowledges it.
    await withVoiceConnectTimeout(Promise.all([room.setE2EEEnabled(true), ready]));
    if (!room.isE2EEEnabled || !room.localParticipant.isE2EEEnabled) {
      throw new Error('This browser could not enable encrypted voice and video.');
    }
  } finally {
    room.off(RoomEvent.ParticipantEncryptionStatusChanged, check);
  }
}

export function isUsableVoiceToken(value: VoiceToken, now = Date.now()): boolean {
  const expires = Date.parse(value.expires_at);
  return (
    value.token.length > 20 &&
    /^wss?:\/\//.test(value.url) &&
    /^[gd]\.\d+\.\d+$/.test(value.room) &&
    Number.isInteger(value.generation) &&
    value.generation >= 0 &&
    /^[A-Za-z0-9_-]{43}$/.test(value.connection_id) &&
    (value.move_session_id == null ||
      (typeof value.move_session_id === 'string' &&
        /^[A-Za-z0-9_-]{32,64}$/.test(value.move_session_id))) &&
    typeof value.can_speak === 'boolean' &&
    typeof value.can_stream === 'boolean' &&
    typeof value.can_use_vad === 'boolean' &&
    typeof value.e2ee === 'boolean' &&
    voiceMediaPolicyFromGrant(value) !== null &&
    (!value.e2ee
      ? Boolean(value.channel_id) &&
        Boolean(value.channel_domain) &&
        value.encryption_policy_generation == null &&
        value.encryption_epoch == null &&
        value.media_protocol == null &&
        value.media_suite == null &&
        value.media_session_id == null &&
        value.media_epoch == null
      : Boolean(value.channel_id) &&
        Boolean(value.channel_domain) &&
        /^(0|[1-9][0-9]*)$/.test(value.encryption_policy_generation ?? '') &&
        /^(0|[1-9][0-9]*)$/.test(value.encryption_epoch ?? '') &&
        value.media_protocol === 'livekit-e2ee-v1' &&
        value.media_suite === 'AES-256-GCM' &&
        /^[A-Za-z0-9_-]{43}$/.test(value.media_session_id ?? '') &&
        value.media_epoch === value.encryption_epoch) &&
    Number.isFinite(expires) &&
    expires > now
  );
}

export function voiceGrantMatchesChannelPolicy(
  grant: VoiceToken,
  channel: VoiceChannelPolicy
): boolean {
  const grantMedia = voiceMediaPolicyFromGrant(grant);
  const channelMedia = voiceMediaPolicyFromChannel(channel);
  if (!grantMedia || !channelMedia || !sameVoiceMediaPolicy(grantMedia, channelMedia)) return false;
  if (channel.encryption_mode !== 'plaintext' && channel.encryption_mode !== 'e2ee') return false;
  if (grant.e2ee !== (channel.encryption_mode === 'e2ee')) return false;
  if (`${grant.channel_id}@${grant.channel_domain}` !== `${channel.id}@${channel.origin_domain}`)
    return false;
  if (!grant.e2ee) {
    return (
      grant.encryption_policy_generation == null &&
      grant.encryption_epoch == null &&
      grant.media_protocol == null &&
      grant.media_suite == null &&
      grant.media_session_id == null &&
      grant.media_epoch == null
    );
  }
  return (
    channel.encryption_state === 'active' &&
    grant.encryption_policy_generation === channel.encryption_policy_generation &&
    grant.encryption_epoch === channel.encryption_epoch &&
    grant.media_protocol === 'livekit-e2ee-v1' &&
    grant.media_suite === 'AES-256-GCM' &&
    /^[A-Za-z0-9_-]{43}$/.test(grant.media_session_id ?? '') &&
    grant.media_epoch === grant.encryption_epoch
  );
}

export function expectedVoicePolicy(
  grant: VoiceToken,
  channel: VoiceChannelPolicy
): ExpectedVoicePolicy {
  if (!isUsableVoiceToken(grant) || !voiceGrantMatchesChannelPolicy(grant, channel)) {
    throw new Error('The voice grant did not match this channel policy. Nothing connected.');
  }
  return {
    e2ee: grant.e2ee,
    room: grant.room,
    channel_id: channel.id,
    channel_domain: channel.origin_domain,
    encryption_policy_generation: grant.encryption_policy_generation ?? null,
    encryption_epoch: grant.encryption_epoch ?? null,
    media_protocol: grant.media_protocol ?? null,
    media_suite: grant.media_suite ?? null,
    media_session_id: grant.media_session_id ?? null,
    media_epoch: grant.media_epoch ?? null,
    bitrate: grant.bitrate,
    user_limit: grant.user_limit,
    rtc_region: grant.rtc_region,
    video_quality_mode: grant.video_quality_mode
  };
}

export function voiceGrantMatchesExpectedPolicy(
  grant: VoiceToken,
  expected: ExpectedVoicePolicy
): boolean {
  return (
    isUsableVoiceToken(grant) &&
    grant.e2ee === expected.e2ee &&
    grant.room === expected.room &&
    grant.channel_id === expected.channel_id &&
    grant.channel_domain === expected.channel_domain &&
    (grant.encryption_policy_generation ?? null) === expected.encryption_policy_generation &&
    (grant.encryption_epoch ?? null) === expected.encryption_epoch &&
    (grant.media_protocol ?? null) === expected.media_protocol &&
    (grant.media_suite ?? null) === expected.media_suite &&
    (grant.media_session_id ?? null) === expected.media_session_id &&
    (grant.media_epoch ?? null) === expected.media_epoch &&
    grant.bitrate === expected.bitrate &&
    grant.user_limit === expected.user_limit &&
    grant.rtc_region === expected.rtc_region &&
    grant.video_quality_mode === expected.video_quality_mode
  );
}

export class VoiceSession extends EventTarget {
  room: Room;

  connected = false;
  connecting = false;
  encrypted: boolean | null = null;
  microphone = false;
  // Only an explicit browser mute survives room teardown. Permission and PTT
  // changes can also close the microphone without changing this choice.
  browserSelfMuted = false;
  deafened = false;
  camera = false;
  cameraAvailable = false;
  canFlipCamera = false;
  cameraFacing: 'user' | 'environment' = 'user';
  cameraSwitching = false;
  screen = false;
  screenPending: 'starting' | 'stopping' | null = null;
  canSpeak = false;
  canStream = false;
  pushToTalkRequired = false;
  moveSessionId: string | null = null;
  error = '';
  videoDegraded = false;
  #adaptiveVideo: AdaptiveVideoController | null = null;
  #cameraDeviceId: string | null = null;
  #nativePoll: ReturnType<typeof setInterval> | null = null;
  #nativeVideoGeneration = 0;
  #nativeVideo = new NativeVideoPresentation();
  #nativeMuted = false;
  #nativeDeafened = false;
  #nativeSpeakingUntil = 0;
  #nativeSpeechFrames = 0;
  #nativeRoomJoined = false;
  #watchdog?: ReturnType<typeof setTimeout>;
  #closingRoom?: Room;

  #watchTransport(reconnecting: boolean) {
    if (!reconnecting) {
      clearTimeout(this.#watchdog);
      this.#watchdog = undefined;
    } else if (this.#watchdog === undefined) {
      this.#watchdog = setTimeout(() => {
        this.dispatchEvent(new Event('transportlost'));
      }, 30_000);
    }
  }
  #nativeRemoteParticipants: VoiceParticipant[] = [];
  #nativePrioritySpeakers = new Set<string>();
  #activeSpeakers = new Set<string>();
  // Switching channels can create a new VoiceSession in the same client.
  static #nextFeedbackAt = 0;
  #feedbackVisible = false;
  static #nextSilentMicAt = 0;
  #micTimer?: ReturnType<typeof setInterval>;
  #micEnergy?: number;
  #micStart = 0;
  #micLast = 0;
  #micSilent = false;
  #overlapPeer?: string;
  #overlapStart = 0;
  #lastOverlap = 0;

  #remoteAudio = new Set<HTMLMediaElement>();
  #listeningVolumes = new Map<string, number>();
  #audioOwners = new Map<HTMLMediaElement, { identity: string; stream: boolean }>();
  #connectGeneration = 0;
  #microphoneGeneration = 0;
  #microphoneBusy = false;
  #pushToTalkDesired = false;
  #pushToTalkQueue: Promise<void> = Promise.resolve();
  #candidateRoom: Room | null = null;
  #candidateWorker: Worker | null = null;
  #e2eeWorker: Worker | null = null;
  readonly #roomFactory: VoiceRoomFactory;
  readonly #publishVoiceState: VoiceStatePublisher;
  #mediaQuality: MediaQualityPreferences;
  #voiceMediaPolicy: VoiceMediaPolicy = { ...DEFAULT_VOICE_MEDIA_POLICY };

  constructor(
    roomFactory: VoiceRoomFactory = (options) => new Room(options),
    publishVoiceState: VoiceStatePublisher = async () => undefined
  ) {
    super();
    this.#roomFactory = roomFactory;
    this.#publishVoiceState = publishVoiceState;
    this.#mediaQuality = loadMediaQuality();
    this.room = this.#createRoom();
  }

  get silentMicrophone(): boolean {
    return this.#micSilent;
  }

  dismissSilentMicrophone(): void {
    this.#resetMicSignal();
    this.#changed();
  }

  #resetMicSignal(): void {
    this.#micSilent = false;
    this.#micEnergy = undefined;
  }

  // WebRTC energy is cumulative. Only advancing samples with no added
  // energy count as silence. A stopped or missing counter is inconclusive.
  #observeMicSignal(energy: number, seconds: number): void {
    if (energy !== this.#micEnergy || seconds <= this.#micLast || seconds - this.#micLast > 8) {
      this.#micSilent = false;
      this.#micEnergy = energy;
      this.#micStart = seconds;
    }
    this.#micLast = seconds;
    if (!this.#micSilent && seconds - this.#micStart >= 20) {
      const now = performance.now();
      if (now >= VoiceSession.#nextSilentMicAt) {
        this.#micSilent = true;
        VoiceSession.#nextSilentMicAt = now + 10 * 60 * 1000;
      }
    }
  }

  #monitorBrowserMic(): void {
    if (this.#micTimer !== undefined) return;
    let pending = false;
    let source: string | undefined;
    const room = this.room;
    const microphone = () =>
      room.localParticipant.getTrackPublication(Track.Source.Microphone)?.track;
    const sample = async () => {
      if (pending) return;
      pending = true;
      const track = microphone();
      const visible = this.#micSilent;
      try {
        const stats = track && !track.isMuted ? await track.getRTCStatsReport() : undefined;
        if (timer !== this.#micTimer || track !== microphone()) return;
        const input =
          stats &&
          Array.from(stats.values()).find(
            (item) => item.type === 'media-source' && item.kind === 'audio'
          );
        if (
          !input ||
          !Number.isFinite(input.totalAudioEnergy) ||
          !Number.isFinite(input.totalSamplesDuration)
        ) {
          this.#resetMicSignal();
        } else {
          if (source !== input.id) this.#resetMicSignal();
          source = input.id;
          this.#observeMicSignal(input.totalAudioEnergy, input.totalSamplesDuration);
        }
      } catch {
        if (timer === this.#micTimer) this.#resetMicSignal();
      } finally {
        pending = false;
        if (timer === this.#micTimer && visible !== this.#micSilent) this.#changed();
      }
    };
    const timer = setInterval(() => void sample(), 5000);
    this.#micTimer = timer;
    void sample();
  }

  get possibleFeedback(): boolean {
    return this.#feedbackVisible;
  }

  dismissFeedback(): void {
    this.#observeOverlap();
    this.#changed();
  }

  // Require repeated, uninterrupted loud overlap with the same participant.
  // A gap in speaker updates must not count as evidence of feedback.
  #observeOverlap(peer?: string): void {
    if (!peer || !this.connected || !this.microphone || this.deafened) {
      this.#feedbackVisible = false;
      this.#overlapPeer = undefined;
      return;
    }
    const now = performance.now();
    if (peer !== this.#overlapPeer || now - this.#lastOverlap > 1000) {
      this.#feedbackVisible = false;
      this.#overlapPeer = peer;
      this.#overlapStart = now;
    }
    this.#lastOverlap = now;
    if (
      !this.#feedbackVisible &&
      now >= VoiceSession.#nextFeedbackAt &&
      now - this.#overlapStart >= 3000
    ) {
      this.#feedbackVisible = true;
      VoiceSession.#nextFeedbackAt = now + 10 * 60 * 1000;
    }
  }

  get voiceMediaPolicy(): VoiceMediaPolicy {
    return { ...this.#voiceMediaPolicy };
  }

  #createRoom(
    policy: VoiceMediaPolicy = DEFAULT_VOICE_MEDIA_POLICY,
    e2ee?: { keyProvider: ExternalE2EEKeyProvider; worker: Worker }
  ): Room {
    const camera = webCameraDefaults(policy.video_quality_mode);
    const room = this.#roomFactory({
      adaptiveStream: { pixelDensity: 'screen' },
      dynacast: true,
      disconnectOnPageLeave: true,
      stopLocalTrackOnUnpublish: true,
      videoCaptureDefaults: camera.capture,
      publishDefaults: {
        ...webAudioPublishOptions(this.#mediaQuality, policy.bitrate),
        ...camera.publish,
        ...webVideoCodecOptions(Boolean(e2ee))
      },
      ...(e2ee ? { e2ee } : {})
    });
    const changed = () => this.#changed();
    room.on(RoomEvent.TrackPublished, changed);
    room.on(RoomEvent.TrackUnpublished, changed);
    room.on(RoomEvent.TrackMuted, changed);
    room.on(RoomEvent.TrackUnmuted, changed);
    room.on(RoomEvent.TrackSubscribed, changed);
    room.on(RoomEvent.TrackUnsubscribed, changed);
    room.on(RoomEvent.LocalTrackPublished, changed);
    room.on(RoomEvent.LocalTrackUnpublished, changed);
    let encryptionAcknowledged = false;
    room.on(RoomEvent.ParticipantEncryptionStatusChanged, (enabled, participant) => {
      if (participant !== room.localParticipant) return;
      if (enabled) {
        encryptionAcknowledged = true;
        return;
      }
      if (
        encryptionAcknowledged &&
        ((this.room === room && this.encrypted) || this.#candidateRoom === room)
      ) {
        this.encrypted = false;
        this.error = 'Call encryption stopped. Rejoin to reconnect securely.';
        void this.disconnect();
      }
    });
    room.on(RoomEvent.ParticipantConnected, () => {
      if (this.room === room && this.connected && !this.deafened) playCallSound('join');
      changed();
    });
    room.on(RoomEvent.ParticipantDisconnected, () => {
      if (this.room === room && this.connected && !this.deafened) playCallSound('leave');
      changed();
    });
    room.on(RoomEvent.ActiveSpeakersChanged, (speakers) => {
      if (this.room !== room) return;
      this.#activeSpeakers = new Set(speakers.map((speaker) => speaker.identity));
      const local = room.localParticipant;
      this.#observeOverlap(
        local.audioLevel >= 0.45 && this.#activeSpeakers.has(local.identity)
          ? speakers.find((peer) => peer !== local && peer.audioLevel >= 0.45)?.identity
          : undefined
      );
      changed();
    });
    room.on(RoomEvent.Reconnecting, () => {
      if (this.room !== room) return;
      this.#observeOverlap();
      changed();
      this.#watchTransport(true);
      desktopDiagnostics.record('voice', 'state.reconnecting', {}, 'warn');
    });
    room.on(RoomEvent.Reconnected, () => {
      if (this.room !== room) return;
      this.#watchTransport(false);
      this.dispatchEvent(new Event('transportrestored'));
      desktopDiagnostics.record('voice', 'state.reconnected', {}, 'info');
    });
    room.on(RoomEvent.Disconnected, (reason) => {
      if (this.room !== room || this.#closingRoom === room || !this.connected) return;
      this.#watchTransport(false);
      const recoverable =
        reason === undefined ||
        [
          DisconnectReason.UNKNOWN_REASON,
          DisconnectReason.SERVER_SHUTDOWN,
          DisconnectReason.MIGRATION,
          DisconnectReason.SIGNAL_CLOSE,
          DisconnectReason.CONNECTION_TIMEOUT,
          DisconnectReason.MEDIA_FAILURE
        ].includes(reason);
      const audio = {
        microphone: this.microphone && !this.pushToTalkRequired,
        deafened: this.deafened
      };
      desktopDiagnostics.record(
        'voice',
        'disconnected',
        { reason: reason !== undefined ? String(reason) : 'unknown' },
        'info'
      );
      void this.#adaptiveVideo?.stop();
      this.#adaptiveVideo = null;
      this.videoDegraded = false;
      if (this.connected) playCallSound('leave');
      this.connected = false;
      this.encrypted = null;
      this.moveSessionId = null;
      this.#voiceMediaPolicy = { ...DEFAULT_VOICE_MEDIA_POLICY };
      this.microphone = false;
      this.pushToTalkRequired = false;
      this.#pushToTalkDesired = false;
      this.deafened = false;
      this.camera = false;
      this.screen = false;
      if (
        reason === DisconnectReason.DUPLICATE_IDENTITY ||
        reason === DisconnectReason.PARTICIPANT_REMOVED
      ) {
        this.error =
          'This voice connection was ended from another device or by a moderator. It will not reconnect automatically.';
      }
      this.#activeSpeakers.clear();
      this.#changed();
      this.dispatchEvent(
        new CustomEvent(recoverable ? 'transportlost' : 'transportended', { detail: audio })
      );
    });
    return room;
  }

  async connect(
    grant: VoiceToken,
    channel: VoiceChannelPolicy,
    encryptionKey?: ArrayBuffer,
    audio?: { microphone: boolean; deafened: boolean }
  ): Promise<void> {
    this.#watchTransport(false);
    ++this.#microphoneGeneration;
    this.#mediaQuality = loadMediaQuality();
    this.#pushToTalkDesired = false;
    await this.#pushToTalkQueue;
    const generation = ++this.#connectGeneration;
    this.screenPending = null;
    const expected = expectedVoicePolicy(grant, channel);
    if (grant.e2ee && encryptionKey?.byteLength !== 32) {
      throw new Error('This encrypted call has no device media key.');
    }
    if (!grant.e2ee && encryptionKey) {
      throw new Error('A plaintext voice grant cannot use an encrypted-room key.');
    }

    const previousAdaptiveVideo = this.#adaptiveVideo;
    this.#adaptiveVideo = null;
    this.videoDegraded = false;
    const stoppingPreviousVideo = previousAdaptiveVideo?.stop();
    const previousRoom = this.room;
    const previousCandidate = this.#candidateRoom;
    const previousWorker = this.#e2eeWorker;
    const previousCandidateWorker = this.#candidateWorker;
    this.#candidateRoom = null;
    this.#candidateWorker = null;
    this.#e2eeWorker = null;
    previousWorker?.terminate();
    if (previousCandidateWorker !== previousWorker) previousCandidateWorker?.terminate();

    this.connecting = true;
    if (this.connected) playCallSound('leave');
    this.connected = false;
    this.encrypted = null;
    this.moveSessionId = null;
    this.microphone = false;
    this.deafened = false;
    this.camera = false;
    this.cameraSwitching = false;
    this.cameraFacing = 'user';
    this.#cameraDeviceId = null;
    this.screen = false;
    this.error = '';
    this.canSpeak = grant.can_speak;
    this.canStream = grant.can_stream;
    this.pushToTalkRequired = grant.can_speak && !grant.can_use_vad;
    this.#pushToTalkDesired = false;
    this.#changed();

    let candidate: Room | null = null;
    let candidateWorker: Worker | null = null;
    let promoted = false;
    const connectStartedAt = performance.now();
    desktopDiagnostics.record('voice', 'connect.start', {
      e2ee: grant.e2ee,
      can_speak: grant.can_speak,
      can_stream: grant.can_stream,
      rtc_region: expected.rtc_region ?? null
    });
    try {
      const cleanupStartedAt = performance.now();
      await Promise.allSettled([
        stoppingPreviousVideo,
        ...[
          ...new Set(
            [previousRoom, previousCandidate].filter((room): room is Room => room !== null)
          )
        ].map((room) => room.disconnect(true))
      ]);
      const cleanupMs = Math.round(performance.now() - cleanupStartedAt);
      if (generation !== this.#connectGeneration) return;

      const e2eeStartedAt = performance.now();
      if (grant.e2ee) {
        if (!globalThis.RTCRtpSender || !('transform' in RTCRtpSender.prototype)) {
          throw new Error('This browser does not support encrypted voice and video.');
        }
        const keyProvider = new ExternalE2EEKeyProvider({
          ratchetSalt: 'kaede-livekit-v1',
          keySize: 256
        });
        await keyProvider.setKey(encryptionKey as ArrayBuffer);
        if (generation !== this.#connectGeneration) return;
        candidateWorker = new Worker(new URL('livekit-client/e2ee-worker', import.meta.url), {
          type: 'module'
        });
        candidate = this.#createRoom(expected, { keyProvider, worker: candidateWorker });
      } else {
        candidate = this.#createRoom(expected);
      }
      this.#candidateRoom = candidate;
      this.#candidateWorker = candidateWorker;

      if (grant.e2ee) {
        await enableBrowserMediaEncryption(candidate);
        if (generation !== this.#connectGeneration) return;
      }
      const e2eeSetupMs = Math.round(performance.now() - e2eeStartedAt);
      const roomConnectStartedAt = performance.now();
      await withVoiceConnectTimeout(
        candidate.connect(grant.url, grant.token, { autoSubscribe: false })
      );
      const roomConnectMs = Math.round(performance.now() - roomConnectStartedAt);
      if (generation !== this.#connectGeneration) return;
      if (grant.e2ee && (!candidate.isE2EEEnabled || !candidate.localParticipant.isE2EEEnabled)) {
        throw new Error('Call encryption stopped before the connection was ready.');
      }

      const micStartedAt = performance.now();
      const openMic =
        grant.can_speak &&
        grant.can_use_vad &&
        !this.browserSelfMuted &&
        !audio?.deafened &&
        (audio?.microphone ?? true);
      if (openMic) {
        if (generation !== this.#connectGeneration) return;
        await candidate.localParticipant.setMicrophoneEnabled(true);
        if (generation !== this.#connectGeneration) {
          await candidate.localParticipant.setMicrophoneEnabled(false);
          return;
        }
      }
      const micEnableMs = Math.round(performance.now() - micStartedAt);
      if (generation !== this.#connectGeneration) return;

      this.room = candidate;
      this.#candidateRoom = null;
      this.#candidateWorker = null;
      this.#e2eeWorker = candidateWorker;
      promoted = true;
      this.connected = true;
      desktopDiagnostics.record('voice', 'connect.connected', {
        duration_ms: Math.round(performance.now() - connectStartedAt),
        cleanup_ms: cleanupMs,
        e2ee_setup_ms: e2eeSetupMs,
        room_connect_ms: roomConnectMs,
        mic_enable_ms: micEnableMs,
        e2ee: candidate.isE2EEEnabled === true
      });
      playCallSound('join');
      this.encrypted = candidate.isE2EEEnabled === true;
      this.#adaptiveVideo = new AdaptiveVideoController(
        candidate,
        (degraded) => {
          if (this.room !== candidate) return;
          if (this.videoDegraded !== degraded) {
            desktopDiagnostics.record(
              'streaming',
              degraded ? 'video.degraded' : 'video.recovered',
              { degraded },
              degraded ? 'warn' : 'info'
            );
          }
          this.videoDegraded = degraded;
          this.#changed();
        },
        (source) => {
          if (this.room !== candidate) return;
          if (source === Track.Source.ScreenShare) this.screen = false;
          if (source === Track.Source.Camera) this.camera = false;
          this.#changed();
        },
        expected.e2ee
      );
      this.#adaptiveVideo.start();
      this.#voiceMediaPolicy = {
        bitrate: expected.bitrate,
        user_limit: expected.user_limit,
        rtc_region: expected.rtc_region,
        video_quality_mode: expected.video_quality_mode
      };
      this.moveSessionId = grant.move_session_id ?? null;
      this.microphone = openMic;
      this.deafened = audio?.deafened ?? false;
      if ((audio || this.browserSelfMuted) && !openMic) {
        this.#setBrowserDeafened(this.deafened);
        void this.#publishVoiceState({ self_mute: true, self_deaf: this.deafened }).catch(
          () => undefined
        );
      }
    } catch (caught) {
      if (generation !== this.#connectGeneration) return;
      desktopDiagnostics.record(
        'voice',
        'connect.failed',
        {
          duration_ms: Math.round(performance.now() - connectStartedAt),
          error: caught instanceof Error ? caught.message : String(caught)
        },
        'error'
      );
      this.error = userErrorMessage(
        caught,
        'Could not join voice. Check your network and microphone permission, then try again.'
      );
      throw caught;
    } finally {
      if (!promoted || generation !== this.#connectGeneration) {
        if (this.#candidateRoom === candidate) this.#candidateRoom = null;
        if (this.#candidateWorker === candidateWorker) this.#candidateWorker = null;
        if (this.#e2eeWorker === candidateWorker) this.#e2eeWorker = null;
        candidateWorker?.terminate();
        await candidate?.disconnect(true);
      }
      if (generation === this.#connectGeneration) {
        this.connecting = false;
        this.#changed();
      }
    }
  }

  async connectNative(
    reference: string,
    isCall: boolean,
    grant: VoiceToken,
    channel: VoiceChannelPolicy,
    encryptionKey?: ArrayBuffer,
    senderDeviceId?: string
  ): Promise<void> {
    if (!isNativeDesktop()) throw new Error('Native voice is unavailable.');
    if (this.connected || this.connecting) return;
    const generation = ++this.#connectGeneration;
    this.cameraSwitching = false;
    this.screenPending = null;
    this.connecting = true;
    this.pushToTalkRequired = false;
    this.error = '';
    this.#changed();
    try {
      const expectedPolicy = expectedVoicePolicy(grant, channel);
      await nativeInvoke('native_voice_join', {
        reference,
        isCall,
        expectedPolicy,
        e2eeKey: encryptionKey ? base64url(new Uint8Array(encryptionKey)) : null,
        senderDeviceId: senderDeviceId ?? null,
        connectionId: grant.connection_id,
        grantHandle: grant.token
      });
      if (generation !== this.#connectGeneration) return;
      this.encrypted = expectedPolicy.e2ee;
      this.#voiceMediaPolicy = {
        bitrate: expectedPolicy.bitrate,
        user_limit: expectedPolicy.user_limit,
        rtc_region: expectedPolicy.rtc_region,
        video_quality_mode: expectedPolicy.video_quality_mode
      };
      this.moveSessionId = grant.move_session_id ?? null;
      await this.#startNativePolling();
    } catch (caught) {
      if (generation !== this.#connectGeneration) return;
      this.error = userErrorMessage(
        caught,
        'Could not join voice. Check your microphone permission and try again.'
      );
      throw caught;
    } finally {
      if (generation === this.#connectGeneration) {
        if (!this.#nativePoll) this.connecting = false;
        this.#changed();
      }
    }
  }

  async #startNativePolling(): Promise<void> {
    if (this.#nativePoll) clearInterval(this.#nativePoll);
    this.#nativeSpeechFrames = 0;
    this.#nativeSpeakingUntil = 0;
    let pending = false;
    const poll = async () => {
      if (pending) return;
      pending = true;
      try {
        await this.#pollNativeStatus(timer);
      } finally {
        pending = false;
      }
    };
    const timer = setInterval(() => void poll(), 75);
    this.#nativePoll = timer;
    await poll();
  }

  async #pollNativeStatus(timer: ReturnType<typeof setInterval>): Promise<void> {
    try {
      const status = await nativeInvoke<NativeVoiceStatus>('native_voice_status');
      if (this.#nativePoll !== timer) return;
      const wasReconnecting = this.connecting;
      const wasWatching = this.#watchdog !== undefined;
      this.#watchTransport(status.state === 'reconnecting');
      if (wasWatching && (status.state === 'connected' || status.state === 'media_error'))
        this.dispatchEvent(new Event('transportrestored'));
      const wasConnected = this.connected;
      this.connected = status.state === 'connected' || status.state === 'media_error';
      this.connecting = status.state === 'connecting' || status.state === 'reconnecting';
      this.canSpeak = status.can_speak ?? false;
      this.canStream = status.can_stream ?? false;
      this.camera = status.camera ?? false;
      this.screen = status.screen ?? false;
      this.#nativeVideo.setStatus(status, this.screenPending === 'starting');
      if (this.connected && !wasConnected) this.#startNativeVideoPolling();
      if (!this.connected && wasConnected) ++this.#nativeVideoGeneration;
      this.videoDegraded = status.video_degraded ?? false;
      for (const [identity, volumes] of Object.entries(status.listening_volumes ?? {})) {
        this.#listeningVolumes.set(JSON.stringify([identity, false]), volumes[0]);
        this.#listeningVolumes.set(JSON.stringify([identity, true]), volumes[1]);
      }
      const peers = status.remote_participants ?? {};
      if (this.connected) {
        if (!this.#nativeRoomJoined) playCallSound('join');
        else if (!status.deafened && !wasReconnecting) {
          const previous = new Set(this.#nativeRemoteParticipants.map((peer) => peer.identity));
          if (Object.keys(peers).some((identity) => !previous.has(identity))) playCallSound('join');
          if ([...previous].some((identity) => !(identity in peers))) playCallSound('leave');
        }
        this.#nativeRoomJoined = true;
      }
      let loudPeer: string | undefined;
      this.#nativeRemoteParticipants = Object.entries(peers).map(([identity, peer]) => {
        if (peer.loud_overlap) loudPeer ??= identity;
        return {
          ...peer,
          key: identity,
          identity,
          name: peer.name || identity,
          local: false
        };
      });
      this.#nativeMuted = status.muted ?? this.#nativeMuted;
      this.#nativeDeafened = status.deafened ?? this.#nativeDeafened;
      if (status.move_session_id !== undefined) this.moveSessionId = status.move_session_id;
      this.#nativePrioritySpeakers = nativePrioritySpeakerIdentities(status.priority_speakers);
      this.deafened = this.#nativeDeafened;
      this.microphone = this.connected && this.canSpeak && !this.#nativeMuted;
      const spoke =
        status.speech_frames === undefined
          ? (status.input_level ?? 0) >= 0.015
          : status.speech_frames > 0 && status.speech_frames !== this.#nativeSpeechFrames;
      if (this.microphone && spoke) {
        this.#nativeSpeakingUntil = Date.now() + 350;
      } else if (!this.microphone) {
        this.#nativeSpeakingUntil = 0;
      }
      this.#nativeSpeechFrames = status.speech_frames ?? 0;
      this.#observeOverlap(this.#nativeSpeakingUntil > Date.now() ? loudPeer : undefined);
      if (this.microphone && !this.deafened && status.silent_microphone && !spoke) {
        this.#observeMicSignal(0, performance.now() / 1000);
      } else {
        this.#resetMicSignal();
      }
      const statusFallback =
        status.state === 'media_error'
          ? 'Voice connected, but a media device failed. Check your microphone and output device.'
          : status.state === 'failed'
            ? 'The voice connection failed. Check your network and try joining again.'
            : '';
      this.error = status.message
        ? userErrorMessage(
            { message: status.message },
            statusFallback || 'Voice encountered an error.'
          )
        : statusFallback;
      if (status.state === 'disconnected' || status.state === 'failed') {
        if (this.#nativeRoomJoined) {
          playCallSound('leave');
          this.dispatchEvent(new Event(status.recoverable ? 'transportlost' : 'transportended'));
        }
        this.#nativeRoomJoined = false;
        this.encrypted = null;
        this.moveSessionId = null;
        this.#voiceMediaPolicy = { ...DEFAULT_VOICE_MEDIA_POLICY };
        if (this.#nativePoll) clearInterval(this.#nativePoll);
        this.#nativePoll = null;
      }
      this.#changed();
    } catch {
      // A transient bridge failure must not tear down a still-live native room.
    }
  }

  #startNativeVideoPolling(): void {
    const generation = ++this.#nativeVideoGeneration;
    void (async () => {
      while (generation === this.#nativeVideoGeneration && this.connected) {
        try {
          const frame = await nextNativeVideoFrame();
          if (generation !== this.#nativeVideoGeneration) return;
          if (!frame) {
            await new Promise((resolve) => setTimeout(resolve, 50));
            continue;
          }
          if (
            frame.local &&
            frame.source === Track.Source.ScreenShare &&
            !this.screen &&
            this.screenPending !== 'starting' &&
            !frame.removed
          )
            continue;
          this.#nativeVideo.applyFrame(frame);
          this.#changed();
        } catch {
          if (generation === this.#nativeVideoGeneration) {
            await new Promise((resolve) => setTimeout(resolve, 250));
          }
        }
      }
    })();
  }

  async toggleMicrophone(): Promise<void> {
    if (this.#microphoneBusy || !this.connected || !this.canSpeak || this.pushToTalkRequired)
      return;
    this.#microphoneBusy = true;
    const generation = ++this.#microphoneGeneration;
    const room = this.room;
    const connection = this.#connectGeneration;
    const current = () =>
      generation === this.#microphoneGeneration &&
      this.connected &&
      this.canSpeak &&
      !this.pushToTalkRequired;
    const closeStaleCapture = async () => {
      if (isNativeDesktop() && connection !== this.#connectGeneration) return;
      if (isNativeDesktop()) await nativeInvoke('native_voice_control', { control: 'mute' });
      else await room.localParticipant.setMicrophoneEnabled(false);
      if (connection !== this.#connectGeneration) return;
      this.microphone = false;
      this.#changed();
      await this.#publishVoiceState({ self_mute: true, self_deaf: this.deafened });
    };
    try {
      const wasDeafened = this.deafened;
      const nextMuted = this.microphone;
      const nextDeafened = nextMuted ? wasDeafened : false;
      if (!nextMuted) {
        // Publish an unmute before opening capture. If realtime state is down,
        // the local microphone stays closed instead of surprising the user.
        await this.#publishVoiceState({ self_mute: false, self_deaf: false });
        if (!current()) return;
      }
      if (isNativeDesktop()) {
        try {
          if (!nextMuted && wasDeafened) {
            await nativeInvoke('native_voice_control', { control: 'undeafen' });
            if (!current()) return;
          }
          await nativeInvoke('native_voice_control', {
            control: nextMuted ? 'mute' : 'unmute'
          });
        } catch (caught) {
          if (!nextMuted) {
            if (wasDeafened) {
              await nativeInvoke('native_voice_control', { control: 'deafen' }).catch(
                () => undefined
              );
            }
            await this.#publishVoiceState({
              self_mute: true,
              self_deaf: wasDeafened
            }).catch(() => undefined);
          }
          throw caught;
        }
        if (!current()) {
          await closeStaleCapture();
          return;
        }
        this.#nativeMuted = nextMuted;
        this.#nativeDeafened = nextDeafened;
        this.microphone = !this.#nativeMuted;
        this.deafened = this.#nativeDeafened;
        this.#changed();
        if (nextMuted) {
          await this.#publishVoiceState({ self_mute: true, self_deaf: nextDeafened });
        }
        return;
      }
      // A disconnect can race the SDK call. Remember mute immediately, but
      // clear it only after a successful unmute on the current connection.
      if (nextMuted) this.browserSelfMuted = true;
      try {
        await room.localParticipant.setMicrophoneEnabled(!nextMuted);
      } catch (caught) {
        if (!nextMuted) {
          await this.#publishVoiceState({
            self_mute: true,
            self_deaf: this.deafened
          }).catch(() => undefined);
        }
        throw caught;
      }
      if (!current()) {
        await closeStaleCapture();
        return;
      }
      if (!nextMuted) this.browserSelfMuted = false;
      this.microphone = !nextMuted;
      if (!nextMuted && wasDeafened) this.#setBrowserDeafened(false);
      this.deafened = nextDeafened;
      this.#changed();
      if (nextMuted) {
        await this.#publishVoiceState({ self_mute: true, self_deaf: nextDeafened });
      }
    } finally {
      this.#microphoneBusy = false;
    }
  }

  async startPushToTalk(): Promise<void> {
    if (
      !this.connected ||
      !this.canSpeak ||
      !this.pushToTalkRequired ||
      this.deafened ||
      isNativeDesktop()
    )
      return;
    this.#pushToTalkDesired = true;
    return this.#queuePushToTalkTransition();
  }

  async stopPushToTalk(): Promise<void> {
    if (!this.pushToTalkRequired || isNativeDesktop()) return;
    this.#pushToTalkDesired = false;
    return this.#queuePushToTalkTransition();
  }

  #queuePushToTalkTransition(): Promise<void> {
    const operation = this.#pushToTalkQueue.then(() => this.#applyPushToTalkState());
    this.#pushToTalkQueue = operation.catch(() => undefined);
    return operation;
  }

  async #applyPushToTalkState(): Promise<void> {
    const shouldOpen =
      this.#pushToTalkDesired &&
      this.connected &&
      this.canSpeak &&
      this.pushToTalkRequired &&
      !this.deafened;
    if (!shouldOpen) {
      if (this.microphone) {
        await this.room.localParticipant.setMicrophoneEnabled(false);
        this.microphone = false;
        this.#changed();
      }
      return;
    }
    if (this.microphone) return;
    await this.room.localParticipant.setMicrophoneEnabled(true);
    this.microphone = true;
    this.#changed();
    if (
      !this.#pushToTalkDesired ||
      !this.connected ||
      !this.canSpeak ||
      !this.pushToTalkRequired ||
      this.deafened
    ) {
      await this.room.localParticipant.setMicrophoneEnabled(false);
      this.microphone = false;
      this.#changed();
      return;
    }
  }

  async toggleDeafen(): Promise<void> {
    if (!this.connected) return;
    ++this.#microphoneGeneration;
    const nextDeafened = !this.deafened;
    if (nextDeafened && this.pushToTalkRequired) await this.stopPushToTalk();
    if (!nextDeafened) {
      await this.#publishVoiceState({ self_mute: true, self_deaf: false });
    }
    if (isNativeDesktop()) {
      try {
        await nativeInvoke('native_voice_control', {
          control: nextDeafened ? 'deafen' : 'undeafen'
        });
      } catch (caught) {
        if (!nextDeafened) {
          await this.#publishVoiceState({ self_mute: true, self_deaf: true }).catch(
            () => undefined
          );
        }
        throw caught;
      }
      this.#nativeDeafened = nextDeafened;
      if (nextDeafened) this.#nativeMuted = true;
      this.microphone = !this.#nativeMuted;
    } else {
      try {
        if (nextDeafened && this.microphone) {
          await this.room.localParticipant.setMicrophoneEnabled(false);
          this.microphone = false;
        }
        this.#setBrowserDeafened(nextDeafened);
      } catch (caught) {
        if (!nextDeafened) {
          await this.#publishVoiceState({ self_mute: true, self_deaf: true }).catch(
            () => undefined
          );
        }
        throw caught;
      }
    }
    this.deafened = nextDeafened;
    this.#changed();
    if (nextDeafened) {
      await this.#publishVoiceState({ self_mute: true, self_deaf: true });
    }
  }

  watchCameras(): () => void {
    let stopped = false;
    let scanning = false;
    const refresh = async () => {
      if (scanning) return;
      scanning = true;
      try {
        const cameras = await this.#listCameras();
        if (!stopped) {
          this.cameraAvailable = cameras.length > 0;
          this.canFlipCamera = !isNativeDesktop() && cameras.length > 1;
          this.#changed();
        }
      } catch {
        // Keep the last known state if a device scan temporarily fails.
      } finally {
        scanning = false;
      }
    };
    void refresh();
    navigator.mediaDevices?.addEventListener('devicechange', refresh);
    // Native capture and some browsers do not emit devicechange events.
    const timer = setInterval(refresh, 2000);
    return () => {
      stopped = true;
      clearInterval(timer);
      navigator.mediaDevices?.removeEventListener('devicechange', refresh);
    };
  }

  async #listCameras(): Promise<{ id: string }[]> {
    if (isNativeDesktop()) return nativeInvoke('native_camera_devices');
    const devices = await navigator.mediaDevices?.enumerateDevices();
    return (devices ?? [])
      .filter((device) => device.kind === 'videoinput')
      .map((device) => ({ id: device.deviceId }));
  }

  async toggleCamera(): Promise<void> {
    if (!this.connected || !this.canStream || this.cameraSwitching) return;
    const enabled = !this.camera;
    if (isNativeDesktop()) {
      const generation = this.#connectGeneration;
      this.cameraSwitching = true;
      this.#changed();
      try {
        await nativeInvoke('native_voice_control', {
          control: enabled ? 'camera_on' : 'camera_off'
        });
        if (generation !== this.#connectGeneration || !this.connected) return;
        this.camera = enabled;
        this.#nativeVideo.setLocalCamera(enabled);
      } finally {
        if (generation === this.#connectGeneration) {
          this.cameraSwitching = false;
          this.#changed();
        }
      }
      return;
    }
    const cameras = enabled ? await this.#listCameras() : [];
    if (enabled) {
      this.cameraAvailable = cameras.length > 0;
      this.canFlipCamera = cameras.length > 1;
      this.#changed();
      if (!this.cameraAvailable || !this.connected || !this.canStream) return;
    }
    const camera = webCameraDefaults(this.#voiceMediaPolicy.video_quality_mode);
    if (!enabled) await this.#adaptiveVideo?.stopSource(Track.Source.Camera);
    const preferredDeviceId =
      enabled &&
      this.#cameraDeviceId &&
      cameras.some((device) => device.id === this.#cameraDeviceId)
        ? this.#cameraDeviceId
        : enabled
          ? cameras[0]?.id
          : undefined;
    const options = { ...camera.publish, name: managedTrackName(Track.Source.Camera) };
    const publish = (configured: TrackPublishOptions) =>
      this.room.localParticipant.setCameraEnabled(
        enabled,
        { ...camera.capture, ...(preferredDeviceId ? { deviceId: preferredDeviceId } : {}) },
        configured
      );
    const publication =
      enabled && this.#adaptiveVideo
        ? await this.#adaptiveVideo.publishInitial(Track.Source.Camera, options, publish)
        : await publish(options);
    if (enabled && !publication) return;
    if (enabled && publication) {
      await this.#adaptiveVideo?.managePublished(publication, camera.publish);
      const settings = publication.track?.mediaStreamTrack?.getSettings?.();
      this.#cameraDeviceId = settings?.deviceId || preferredDeviceId || this.#cameraDeviceId;
      if (settings?.facingMode === 'environment' || settings?.facingMode === 'user') {
        this.cameraFacing = settings.facingMode;
      }
      if (!this.canFlipCamera) {
        const refreshed = await this.#listCameras();
        this.canFlipCamera = refreshed.length > 1;
      }
    }
    this.camera = enabled;
    this.#changed();
  }

  async flipCamera(): Promise<void> {
    if (!this.connected || !this.camera || this.cameraSwitching || isNativeDesktop()) return;
    const publication = this.room.localParticipant.getTrackPublication(Track.Source.Camera);
    const track = publication?.track as
      | (LocalVideoTrack & { restartTrack?: (options: VideoCaptureOptions) => Promise<void> })
      | undefined;
    if (!track || typeof track.restartTrack !== 'function') return;
    this.cameraSwitching = true;
    this.#changed();
    try {
      const cameras = (await this.#listCameras()).filter((device) => Boolean(device.id));
      this.canFlipCamera = cameras.length > 1;
      const settings = track.mediaStreamTrack?.getSettings?.();
      const currentDeviceId = settings?.deviceId || this.#cameraDeviceId;
      const currentFacing =
        settings?.facingMode === 'environment' || settings?.facingMode === 'user'
          ? settings.facingMode
          : this.cameraFacing;
      const nextFacing: 'user' | 'environment' =
        currentFacing === 'environment' ? 'user' : 'environment';
      const currentIndex = currentDeviceId
        ? cameras.findIndex((device) => device.id === currentDeviceId)
        : -1;
      const nextDevice =
        cameras.length > 1 ? cameras[(currentIndex + 1 + cameras.length) % cameras.length] : null;
      if (!nextDevice && !settings?.facingMode) return;
      const camera = webCameraDefaults(this.#voiceMediaPolicy.video_quality_mode);
      const nextOptions: VideoCaptureOptions = nextDevice
        ? { ...camera.capture, deviceId: nextDevice.id }
        : { ...camera.capture, facingMode: nextFacing };
      await track.restartTrack(nextOptions);
      const updated = track.mediaStreamTrack?.getSettings?.();
      this.#cameraDeviceId = updated?.deviceId || nextDevice?.id || this.#cameraDeviceId;
      this.cameraFacing =
        updated?.facingMode === 'environment' || updated?.facingMode === 'user'
          ? updated.facingMode
          : nextFacing;
    } finally {
      this.cameraSwitching = false;
      this.#changed();
    }
  }

  async startScreenShare(
    preferences: MediaQualityPreferences,
    sourceId: string | null = null
  ): Promise<void> {
    if (!this.connected || !this.canStream || this.screen || this.screenPending) return;
    const generation = this.#connectGeneration;
    this.screenPending = 'starting';
    this.#changed();
    const previous = this.#mediaQuality;
    try {
      this.#mediaQuality = { ...preferences };
      saveMediaQuality(this.#mediaQuality);
      if (isNativeDesktop()) {
        await nativeInvoke('native_media_quality_set', {
          screenProfile: preferences.screenProfile,
          audioQuality: preferences.audioQuality,
          shareSystemAudio: preferences.shareAudio,
          sourceId
        });
        if (generation !== this.#connectGeneration || !this.connected || !this.canStream) return;
        await nativeInvoke('native_voice_control', {
          control: 'screen_on',
          audioProcess: preferences.shareAudio ? (preferences.audioProcess ?? null) : null
        });
      } else if (!(await this.#publishBrowserScreen(preferences, previous, sourceId))) return;
      if (generation === this.#connectGeneration && this.connected) {
        this.screen = true;
        if (isNativeDesktop()) this.#nativeVideo.setLocalScreen(true);
      }
    } catch (error) {
      if (generation === this.#connectGeneration) {
        if (isNativeDesktop() && !this.screen) this.#nativeVideo.setLocalScreen(false);
        throw new Error(userErrorMessage(error, 'Screen sharing could not start.'));
      }
    } finally {
      if (generation === this.#connectGeneration) {
        this.screenPending = null;
        this.#changed();
      }
    }
  }

  async #publishBrowserScreen(
    preferences: MediaQualityPreferences,
    previous: MediaQualityPreferences,
    sourceId: string | null
  ): Promise<boolean> {
    const room = this.room;
    const adaptive = this.#adaptiveVideo;
    if (previous.audioQuality !== preferences.audioQuality || previous.dtx !== preferences.dtx) {
      try {
        await this.#republishMicrophoneWithQuality();
      } catch (caught) {
        this.#mediaQuality = previous;
        saveMediaQuality(previous);
        throw caught;
      }
    }
    if (this.room !== room || !this.connected || !this.canStream) return false;
    const preferredSurface =
      sourceId === 'browser:window'
        ? 'window'
        : sourceId === 'browser:browser'
          ? 'browser'
          : sourceId === 'browser:monitor'
            ? 'monitor'
            : undefined;
    const { capture, publish } = webScreenShareOptions(preferences, preferredSurface);
    const options = {
      ...publish,
      ...webAudioPublishOptions(preferences),
      // The SDK applies this name to share audio too; receivers match managed
      // names against the video source, so the audio track stays unmanaged.
      name: managedTrackName(Track.Source.ScreenShare)
    };
    const publishInitial = (configured: TrackPublishOptions) =>
      room.localParticipant.setScreenShareEnabled(true, capture, configured);
    const publication = adaptive
      ? await adaptive.publishInitial(Track.Source.ScreenShare, options, publishInitial)
      : await publishInitial(options);
    if (!publication) return false;
    if (room !== this.room || !this.connected || !this.canStream) {
      await room.localParticipant.setScreenShareEnabled(false);
      return false;
    }
    await adaptive?.managePublished(publication, publish);
    return this.canStream && room.localParticipant.isScreenShareEnabled;
  }

  async stopScreenShare(): Promise<void> {
    if (!this.connected || !this.screen || this.screenPending) return;
    const generation = this.#connectGeneration;
    this.screenPending = 'stopping';
    this.#changed();
    try {
      if (isNativeDesktop()) {
        await nativeInvoke('native_voice_control', { control: 'screen_off' });
      } else {
        const room = this.room;
        await this.#adaptiveVideo?.stopSource(Track.Source.ScreenShare);
        await room.localParticipant.setScreenShareEnabled(false);
      }
      if (generation === this.#connectGeneration) {
        this.screen = false;
        if (isNativeDesktop()) this.#nativeVideo.setLocalScreen(false);
      }
    } finally {
      if (generation === this.#connectGeneration) {
        this.screenPending = null;
        this.#changed();
      }
    }
  }

  /**
   * Immediately applies capability losses from the latest channel projection.
   * Capability gains require a fresh token and are handled by the caller by
   * leaving the room; this method never promotes an older media grant.
   */
  async reconcileBrowserPermissions(permissions: BrowserVoicePermissions): Promise<void> {
    if (isNativeDesktop() || !this.connected) return;
    if (!permissions.canConnect) {
      await this.disconnect();
      return;
    }

    const revokeSpeak = this.canSpeak && !permissions.canSpeak;
    const requirePushToTalk =
      this.canSpeak && permissions.canSpeak && !permissions.canUseVad && !this.pushToTalkRequired;
    const revokeStream = this.canStream && !permissions.canStream;
    if (!revokeSpeak && !requirePushToTalk && !revokeStream) return;

    if (revokeSpeak || requirePushToTalk) ++this.#microphoneGeneration;
    if (revokeSpeak) {
      this.canSpeak = false;
      this.pushToTalkRequired = false;
      this.#pushToTalkDesired = false;
    } else if (requirePushToTalk) {
      this.pushToTalkRequired = true;
      this.#pushToTalkDesired = false;
    }
    if (revokeStream) this.canStream = false;
    this.#changed();

    try {
      if (revokeSpeak || requirePushToTalk) await this.#queuePushToTalkTransition();
      if (revokeStream && (this.screen || this.screenPending === 'starting')) {
        await this.#adaptiveVideo?.stopSource(Track.Source.ScreenShare);
        await this.room.localParticipant.setScreenShareEnabled(false);
        this.screen = false;
      }
      if (revokeStream && this.camera) {
        await this.#adaptiveVideo?.stopSource(Track.Source.Camera);
        await this.room.localParticipant.setCameraEnabled(false);
        this.camera = false;
      }
      this.#changed();
    } catch (caught) {
      // A failed track shutdown must not leave revoked media live.
      await this.disconnect().catch(() => undefined);
      throw caught;
    }
  }

  /** Apply authoritative, in-room Stage promotion and demotion updates. */
  async reconcileParticipantPermissions(
    permissions: Omit<BrowserVoicePermissions, 'canConnect'>
  ): Promise<void> {
    if (isNativeDesktop() || !this.connected) return;
    const gainedSpeak = !this.canSpeak && permissions.canSpeak;
    const gainedStream = !this.canStream && permissions.canStream;

    await this.reconcileBrowserPermissions({ canConnect: true, ...permissions });
    if (!this.connected || (!gainedSpeak && !gainedStream)) return;

    if (gainedSpeak) {
      this.canSpeak = true;
      this.pushToTalkRequired = !permissions.canUseVad;
      this.#pushToTalkDesired = false;
    }
    if (gainedStream) this.canStream = true;
    this.#changed();
  }

  async toggleScreen(): Promise<void> {
    if (this.screen) return this.stopScreenShare();
    return this.startScreenShare(this.#mediaQuality);
  }

  async #republishMicrophoneWithQuality(): Promise<void> {
    const publication = this.room.localParticipant.getTrackPublication(Track.Source.Microphone);
    const track = publication?.track;
    if (!track) return;
    const wasMuted = track.isMuted;
    const previousOptions = publication.options;
    await this.room.localParticipant.unpublishTrack(track, false);
    try {
      await this.room.localParticipant.publishTrack(
        track,
        webAudioPublishOptions(this.#mediaQuality, this.#voiceMediaPolicy.bitrate)
      );
      if (wasMuted) await track.mute();
    } catch (caught) {
      // Do not leave a connected user without a microphone if applying a
      // preference fails on an older browser/encoder.
      await this.room.localParticipant.publishTrack(track, previousOptions);
      if (wasMuted) await track.mute();
      throw caught;
    }
  }

  async disconnect(): Promise<void> {
    this.#watchTransport(false);
    ++this.#microphoneGeneration;
    const generation = ++this.#connectGeneration;
    this.cameraSwitching = false;
    this.screenPending = null;
    const adaptiveVideo = this.#adaptiveVideo;
    this.#adaptiveVideo = null;
    this.videoDegraded = false;
    const stoppingVideo = adaptiveVideo?.stop();
    if (this.pushToTalkRequired) await this.stopPushToTalk().catch(() => undefined);
    this.#pushToTalkDesired = false;
    if (isNativeDesktop()) {
      if (this.#nativePoll) clearInterval(this.#nativePoll);
      this.#nativePoll = null;
      this.#nativeVideoGeneration += 1;
      this.#nativeVideo = new NativeVideoPresentation();
      this.#nativeSpeakingUntil = 0;
      this.#nativeRemoteParticipants = [];
      this.#nativePrioritySpeakers.clear();
      await nativeInvoke('native_voice_leave');
      if (this.#nativeRoomJoined) playCallSound('leave');
      this.#nativeRoomJoined = false;
      this.connected = false;
      this.encrypted = null;
      this.moveSessionId = null;
      this.#voiceMediaPolicy = { ...DEFAULT_VOICE_MEDIA_POLICY };
      this.connecting = false;
      this.microphone = false;
      this.pushToTalkRequired = false;
      this.deafened = false;
      this.camera = false;
      this.screen = false;
      this.#nativeMuted = false;
      this.#nativeDeafened = false;
      this.#changed();
      return;
    }
    const activeRoom = this.room;
    this.#closingRoom = activeRoom;
    const candidateRoom = this.#candidateRoom;
    const activeWorker = this.#e2eeWorker;
    const candidateWorker = this.#candidateWorker;
    this.#candidateRoom = null;
    this.#candidateWorker = null;
    this.#e2eeWorker = null;
    activeWorker?.terminate();
    if (candidateWorker !== activeWorker) candidateWorker?.terminate();
    // Disconnect audio immediately; an in-flight video capability probe may
    // still be unwinding its bounded local loopback.
    await Promise.allSettled([
      stoppingVideo,
      ...[
        ...new Set([activeRoom, candidateRoom].filter((room): room is Room => room !== null))
      ].map((room) => room.disconnect(true))
    ]);
    if (generation !== this.#connectGeneration) return;
    if (this.connected) playCallSound('leave');
    this.connected = false;
    this.encrypted = null;
    this.moveSessionId = null;
    this.#voiceMediaPolicy = { ...DEFAULT_VOICE_MEDIA_POLICY };
    this.connecting = false;
    this.microphone = false;
    this.pushToTalkRequired = false;
    this.deafened = false;
    this.camera = false;
    this.cameraSwitching = false;
    this.cameraFacing = 'user';
    this.#cameraDeviceId = null;
    this.screen = false;
    this.#activeSpeakers.clear();
    this.#changed();
  }

  clearNativeVideoView(): void {
    this.#nativeVideo.clearFrames();
    if (this.connected) this.#startNativeVideoPolling();
    this.#changed();
  }

  tiles(): VoiceTile[] {
    if (isNativeDesktop()) {
      return this.connected ? this.#nativeVideo.tiles() : [];
    }
    const tiles = new Map<string, VoiceTile>();
    const addParticipant = (participant: Participant, local: boolean) => {
      for (const publication of participant.trackPublications.values()) {
        if (publication.kind !== Track.Kind.Video || publication.isMuted) continue;
        const source = publication.source;
        const track =
          this.#adaptiveVideo && !this.#adaptiveVideo.isVisible(publication, local)
            ? undefined
            : publication.track;
        const key = `${participant.identity}:${source === Track.Source.Unknown ? publication.trackSid : source}`;
        if ((!track && source !== Track.Source.ScreenShare) || tiles.get(key)?.track) continue;
        tiles.set(key, {
          key,
          identity: participant.identity,
          name: participant.name || participant.identity,
          source,
          track,
          local
        });
      }
    };
    addParticipant(this.room.localParticipant, true);
    for (const participant of this.room.remoteParticipants.values()) {
      addParticipant(participant, false);
    }
    return [...tiles.values()].sort(videoTileOrder);
  }

  participants(): VoiceParticipant[] {
    if (isNativeDesktop()) {
      return this.connected
        ? [
            {
              key: 'native-local',
              identity: 'native-local',
              name: 'You',
              local: true,
              speaking: this.microphone && Date.now() < this.#nativeSpeakingUntil,
              microphone: this.microphone,
              camera: this.camera,
              screen: this.screen
            },
            ...this.#nativeRemoteParticipants
          ]
        : [];
    }
    const participants: VoiceParticipant[] = [];
    const addParticipant = (participant: Participant, local: boolean) => {
      const publications = [...participant.trackPublications.values()];
      const liveSource = (source: Track.Source) =>
        publications.some((publication) => publication.source === source && !publication.isMuted);
      participants.push({
        key: participant.identity,
        identity: participant.identity,
        name: participant.name || participant.identity,
        local,
        speaking:
          participant.isSpeaking ||
          this.#activeSpeakers.has(participant.identity) ||
          (local && participant.audioLevel >= 0.015),
        microphone: liveSource(Track.Source.Microphone),
        camera: liveSource(Track.Source.Camera),
        screen: liveSource(Track.Source.ScreenShare)
      });
    };
    addParticipant(this.room.localParticipant, true);
    for (const participant of this.room.remoteParticipants.values()) {
      addParticipant(participant, false);
    }
    return participants.sort(
      (left, right) =>
        Number(right.local) - Number(left.local) || left.name.localeCompare(right.name)
    );
  }

  prioritySpeakers(): ReadonlySet<string> {
    return this.#nativePrioritySpeakers;
  }

  listeningVolume(identity: string, stream = false): number {
    return this.#listeningVolumes.get(JSON.stringify([identity, stream])) ?? 1;
  }

  async setListeningVolume(identity: string, stream: boolean, value: number): Promise<void> {
    if (!Number.isFinite(value)) return;
    const volume = Math.min(1, Math.max(0, value));
    if (isNativeDesktop()) {
      await nativeInvoke('native_voice_volume', { identity, stream, volume });
    }
    this.#listeningVolumes.set(JSON.stringify([identity, stream]), volume);
    for (const [media, owner] of this.#audioOwners) {
      if (owner.identity === identity && owner.stream === stream) media.volume = volume;
    }
    this.#changed();
  }

  attachAudio(element: HTMLElement): () => void {
    if (isNativeDesktop()) return () => undefined;
    const attached: HTMLMediaElement[] = [];
    const attachPublication = (
      publication: RemoteTrackPublication | LocalTrackPublication,
      identity: string
    ): void => {
      if (!publication.track || publication.track.kind !== Track.Kind.Audio) return;
      if (this.encrypted && !publication.isEncrypted) return;
      const media = publication.track.attach();
      media.autoplay = true;
      const stream = publication.source === Track.Source.ScreenShareAudio;
      media.volume = this.listeningVolume(identity, stream);
      this.#audioOwners.set(media, { identity, stream });
      media.muted = this.deafened;
      element.append(media);
      attached.push(media);
      this.#remoteAudio.add(media);
    };
    for (const participant of this.room.remoteParticipants.values()) {
      for (const publication of participant.audioTrackPublications.values()) {
        attachPublication(publication, participant.identity);
      }
    }
    const onSubscribed = (
      _track: RemoteTrack,
      publication: RemoteTrackPublication,
      participant: Participant
    ) => {
      attachPublication(publication, participant.identity);
    };
    this.room.on(RoomEvent.TrackSubscribed, onSubscribed);
    return () => {
      this.room.off(RoomEvent.TrackSubscribed, onSubscribed);
      for (const media of attached) {
        this.#remoteAudio.delete(media);
        this.#audioOwners.delete(media);
        media.remove();
      }
    };
  }

  #setBrowserDeafened(deafened: boolean): void {
    for (const media of this.#remoteAudio) media.muted = deafened;
  }

  #changed(): void {
    const active = this.connected && this.microphone && !this.deafened;
    if (!active) this.#observeOverlap();
    if (!active || this.pushToTalkRequired) {
      if (this.#micTimer !== undefined) clearInterval(this.#micTimer);
      this.#micTimer = undefined;
      this.#resetMicSignal();
    } else if (!isNativeDesktop()) {
      this.#monitorBrowserMic();
    }
    this.dispatchEvent(new Event('change'));
  }
}

export function attachVideo(
  node: HTMLElement,
  tile: VoiceTile
): { update: (next: VoiceTile) => void; destroy: () => void } {
  let canvas: HTMLCanvasElement | undefined;
  let drawn: NativeVideoFrame | undefined;
  let cameraState: 'rendered' | 'failed' | undefined;
  let track: Track | undefined;
  let media: HTMLMediaElement | undefined;
  const update = (next: VoiceTile) => {
    if (track !== next.track) {
      if (media) {
        track?.detach(media);
        media.remove();
        media = undefined;
      }
      track = next.track;
      if (track) {
        media = track.attach();
        media.autoplay = true;
        if (media instanceof HTMLVideoElement) media.playsInline = true;
        media.muted = next.local;
        node.append(media);
      }
    }
    const frame = next.nativeFrame;
    if (drawn === frame) return;
    drawn = frame;
    if (!frame) {
      cameraState = undefined;
      canvas?.remove();
      canvas = undefined;
      return;
    }
    if (!canvas) {
      canvas = document.createElement('canvas');
      node.append(canvas);
    }
    if (canvas.width !== frame.width) canvas.width = frame.width;
    if (canvas.height !== frame.height) canvas.height = frame.height;
    const remoteCamera = !next.local && next.source === Track.Source.Camera;
    let rendered = false;
    try {
      const context = canvas.getContext('2d');
      if (context) {
        context.putImageData(new ImageData(frame.rgba, frame.width, frame.height), 0, 0);
        rendered = true;
      }
    } catch (error) {
      if (!remoteCamera) throw error;
    }
    if (!remoteCamera) return;
    const state = rendered ? 'rendered' : 'failed';
    if (cameraState === state) return;
    cameraState = state;
    desktopDiagnostics.record(
      'streaming',
      rendered ? 'camera.remote_rendered' : 'camera.error',
      { stage: 'remote_canvas', width: frame.width, height: frame.height },
      rendered ? 'info' : 'warn'
    );
  };
  update(tile);
  return {
    update,
    destroy: () => {
      if (media) {
        track?.detach(media);
        media.remove();
      }
      canvas?.remove();
    }
  };
}

let videoReadError: 'bridge' | 'invalid_packet' | undefined;

export async function nextNativeVideoFrame(): Promise<DecodedNativeVideo | null> {
  const scale = window.devicePixelRatio || 1;
  const view = [Math.ceil(window.innerWidth * scale), Math.ceil(window.innerHeight * scale)];
  let bytes: Uint8Array;
  try {
    const response = await nativeInvoke<ArrayBuffer | Uint8Array>('native_voice_next_video', {
      view: view.every((size) => Number.isFinite(size) && size > 0) ? view : undefined
    });
    bytes = response instanceof Uint8Array ? response : new Uint8Array(response);
  } catch (error) {
    if (videoReadError !== 'bridge')
      desktopDiagnostics.record('streaming', 'video.bridge_error', {}, 'warn');
    videoReadError = 'bridge';
    throw error;
  }
  if (!bytes.length) return null;
  const frame = decodeNativeVideoFrame(bytes);
  if (!frame && videoReadError !== 'invalid_packet')
    desktopDiagnostics.record('streaming', 'video.invalid_packet', {}, 'warn');
  videoReadError = frame ? undefined : 'invalid_packet';
  return frame;
}

export function decodeNativeVideoFrame(bytes: Uint8Array): DecodedNativeVideo | null {
  if (bytes.byteLength < 15) return null;
  const format = new TextDecoder().decode(bytes.subarray(0, 4));
  if (format !== 'KVD1' && format !== 'KVD2') return null;
  const headerSize = format === 'KVD2' ? 16 : 15;
  if (bytes.byteLength < headerSize) return null;
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const width = view.getUint32(4, true);
  const height = view.getUint32(8, true);
  const identityLength = view.getUint16(12, true);
  const removed = view.getUint8(14) === 1;
  const sourceByte = format === 'KVD2' ? view.getUint8(15) : 0;
  if (sourceByte > 3) return null;
  const source =
    sourceByte === 0 || sourceByte === 3 ? Track.Source.Camera : Track.Source.ScreenShare;
  const imageOffset = headerSize + identityLength;
  if (imageOffset > bytes.byteLength) return null;
  const participant = new TextDecoder().decode(bytes.subarray(headerSize, imageOffset));
  const expected = width * height * 4;
  if (!removed && (expected === 0 || bytes.byteLength - imageOffset !== expected)) return null;
  return {
    participant,
    source,
    local: sourceByte === 2 || sourceByte === 3,
    removed,
    image: {
      width,
      height,
      // ImageData accepts ArrayBuffer-backed views. The desktop IPC packet
      // already owns its buffer, so all canvases can draw the same pixels.
      rgba:
        bytes.buffer instanceof ArrayBuffer
          ? new Uint8ClampedArray(
              bytes.buffer,
              bytes.byteOffset + imageOffset,
              bytes.byteLength - imageOffset
            )
          : new Uint8ClampedArray(bytes.subarray(imageOffset))
    }
  };
}
