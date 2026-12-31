<script lang="ts">
  import { beforeNavigate, goto } from '$app/navigation';
  import { inCallSettingsPath } from '$lib/navigation/routes';
  import { recentRegionalLatency, type RegionalProbe } from './rtc-probes';
  import { VoiceRecovery, VoiceResume } from './recovery';
  import { activeVoice } from './active.svelte';
  import ListeningVolume from './ListeningVolume.svelte';
  import ListeningVolumeMenu from './ListeningVolumeMenu.svelte';
  import { t } from '$lib/ui/locale';

  import { api, ApiError, userErrorMessage } from '$lib/api/client';
  import Icon from '$lib/components/Icon.svelte';
  import { Permission } from '$lib/generated/permissions';
  import { onDestroy, onMount, type Snippet } from 'svelte';
  import { nativeInvoke, isNativeDesktop } from '$lib/platform/native';
  import { initializeE2EE } from '$lib/e2ee/client';
  import { base64url, randomBytes } from '$lib/e2ee/encoding';
  import { entityKey, entityRef } from '$lib/chat/refs';
  import { confirmDialog, promptDialog, promptWithOptionDialog } from '$lib/ui/dialogs';
  import { guildMemberOutranks } from '$lib/chat/moderation';
  import { userDisplayName } from '$lib/chat/users';
  import type { Channel, UserSummary } from '$lib/chat/types';
  import { assetUrl } from '$lib/media/assets';
  import { chatEntities as entities } from '$lib/stores/entities.svelte';
  import { authenticatedGateway } from '$lib/gateway/runtime.svelte';
  import ScreenShareDialog from './ScreenShareDialog.svelte';
  import SharedScreens from './SharedScreens.svelte';
  import type { MediaQualityPreferences } from './quality';
  import {
    playSoundboardMedia,
    soundboardChannelSupported,
    soundboardPlaybackUnavailableReason,
    soundboardSourceAllowed
  } from './soundboard';
  import { formatVoiceElapsed } from './elapsed';
  import type { VoiceOccupant } from './occupancy';
  import { canManageStageChannel } from './stage-permissions';

  import {
    attachVideo,
    VoiceConnectionFence,
    VoiceSession,
    expectedVoicePolicy,
    type VoiceTile,
    type VoiceToken
  } from './session';

  let {
    channelRef,
    callRef,
    permissions = null,
    occupants = [],
    startedAt = null,
    onKeepCallElsewhere,
    onLeaveCall,
    onCallEnded,
    headerActions
  }: {
    channelRef?: string;
    callRef?: string;
    permissions?: string | null;
    occupants?: VoiceOccupant[];
    startedAt?: number | null;
    onKeepCallElsewhere?: (reference: string) => void;
    onLeaveCall?: (reference: string) => void | Promise<void>;
    onCallEnded?: (reference: string) => void;
    headerActions?: Snippet;
  } = $props();
  interface RTCRouting {
    provider: 'builtin' | 'cinnamon';
    default_region: string | null;
    allow_region_selection: boolean;
    regions: { id: string; name: string }[];
    probes: RegionalProbe[];
    probe_ticket: string | null;
  }
  let rtcRouting = $state<RTCRouting | null>(null);
  let selectedRegion = $state('');
  let preparingRTC = $state(false);
  const rtcPath = $derived(
    '/voice/rtc?' +
      new URLSearchParams(
        callRef ? { call_ref: callRef } : channelRef ? { channel_ref: channelRef } : {}
      )
  );
  onMount(() => {
    void api<RTCRouting>(rtcPath)
      .then((value) => {
        rtcRouting = value;
        selectedRegion = callRef ? 'automatic' : (value.default_region ?? 'automatic');
        if (value.provider === 'cinnamon' && (callRef || !value.default_region)) {
          void recentRegionalLatency({ regions: value.probes, max_age_seconds: 60 });
        }
      })
      .catch(() => {});
  });
  const voice = new VoiceSession(undefined, (state) =>
    authenticatedGateway.client.setSelfVoiceState(state.self_mute, state.self_deaf)
  );
  onMount(() => {
    activeVoice.session = voice;
    const stopWatchingCameras = voice.watchCameras();
    const changed = () => {
      activeVoice.revision += 1;
    };
    voice.addEventListener('change', changed);
    return () => {
      stopWatchingCameras();
      voice.removeEventListener('change', changed);
      if (activeVoice.session === voice) activeVoice.session = null;
    };
  });
  let revision = $state(0);
  let mutingFeedback = $state(false);

  async function muteFeedback() {
    if (!voice.possibleFeedback || !voice.microphone || mutingFeedback) return;
    mutingFeedback = true;
    try {
      await safely(() =>
        voice.pushToTalkRequired ? voice.stopPushToTalk() : voice.toggleMicrophone()
      );
    } finally {
      mutingFeedback = false;
    }
  }
  let elapsedClock = $state(Date.now());
  let error = $state('');
  let videoDegraded = $state(false);
  let videoDetached = $state(false);
  async function openVideoWindow(mode: 'pip' | 'popout' | 'close') {
    try {
      await nativeInvoke('native_voice_video_window', { mode });
      if (mode !== 'close') voice.clearNativeVideoView();
      videoDetached = mode !== 'close';
    } catch (cause) {
      error = userErrorMessage(cause, 'Could not open the video window.');
    }
  }
  onMount(() => {
    if (!isNativeDesktop()) return;
    const timer = setInterval(() => {
      void nativeInvoke<boolean>('native_voice_video_detached')
        .then((value) => {
          if (!videoDetached && value) voice.clearNativeVideoView();
          videoDetached = value;
        })
        .catch(() => {});
    }, 500);
    return () => clearInterval(timer);
  });
  let takeoverPrompt = $state<string | null>(null);
  let screenShareOpen = $state(false);
  let soundboardOpen = $state(false);
  let soundboardLoading = $state(false);
  let soundboardBusy = $state('');
  interface SoundboardSound {
    id: string;
    origin_domain: string;
    guild_id: string | null;
    guild_domain: string | null;
    name: string;
    version: string;
    emoji_name?: string | null;
  }
  interface SoundboardGroup {
    key: string;
    label: string;
    sounds: SoundboardSound[];
  }
  interface StageInstance {
    id: string;
    origin_domain: string;
    guild_id: string;
    guild_domain: string;
    channel_id: string;
    channel_domain: string;
    topic: string;
    privacy_level: 2;
    discoverable_disabled: boolean;
    guild_scheduled_event_id: string | null;
    guild_scheduled_event_domain: string | null;
  }
  let soundboardGroups = $state<SoundboardGroup[]>([]);
  let stageInstance = $state<StageInstance | null>(null);
  let stageLoading = $state(false);
  let stageLoaded = $state(false);
  let stageVoiceBusy = $state('');
  // PATCH returns 204. Wait for the gateway to replace this roster entry.
  let pendingStageUpdate = $state.raw<VoiceOccupant | null>(null);
  let audioHost = $state<HTMLElement | null>(null);
  let detachAudio: (() => void) | null = null;
  let mounted = false;
  let lastBrowserPermissionProjection: {
    reference: string;
    canConnect: boolean;
    canSpeak: boolean;
    canStream: boolean;
    canUseVad: boolean;
  } | null = null;
  const connectionFence = new VoiceConnectionFence();
  const resume = new VoiceResume();
  const recovery = new VoiceRecovery();
  let grantGeneration: number | undefined;
  let pendingRecoveryId: string | undefined;
  let recovering = $state(false);
  type AudioState = { microphone: boolean; deafened: boolean };
  const scope = (reference = channelRef) =>
    entities.currentUser
      ? JSON.stringify([entityKey(entities.currentUser), reference, callRef, isNativeDesktop()])
      : undefined;

  function cancelRecovery() {
    pendingRecoveryId = undefined;
    recovery.reset();
    recovering = false;
  }

  function restored() {
    recovery.cancel();
    recovering = false;
  }

  function ended() {
    cancelRecovery();
    grantGeneration = undefined;
    resume.clear();
  }

  function currentAudio(): AudioState {
    return { microphone: voice.microphone && !voice.pushToTalkRequired, deafened: voice.deafened };
  }

  function scheduleRecovery(audio: AudioState, retryAfter = 0) {
    const target = scope();
    if (!mounted || !target || !canJoinVoice || takeoverPrompt) {
      cancelRecovery();
      return;
    }
    recovering = recovery.schedule(() => {
      if (!mounted || scope() !== target || !canJoinVoice || takeoverPrompt) {
        cancelRecovery();
        return;
      }
      void join(false, audio, true);
    }, retryAfter);
    if (!recovering) error = 'Voice could not reconnect. Join again to retry.';
  }

  function transportLost(event: Event) {
    if (!preparingRTC && joinedPolicy) {
      scheduleRecovery(event instanceof CustomEvent ? event.detail : currentAudio());
    }
  }
  let joinController: AbortController | null = null;
  let joinedPolicy = $state.raw<{ reference: string; encryption: string } | null>(null);
  const permissionBits = $derived.by(() => {
    if (callRef || permissions === null) return null;
    try {
      return BigInt(permissions);
    } catch {
      return 0n;
    }
  });
  const canConnect = $derived(
    permissionBits === null ||
      Boolean(permissionBits & (Permission.ADMINISTRATOR | Permission.CONNECT))
  );
  const isStageChannel = $derived(selectedChannel()?.type === 13);
  const canManageStage = $derived(
    isStageChannel && permissions !== null && canManageStageChannel({ type: 13, permissions })
  );
  const canNotifyStage = $derived(
    isStageChannel &&
      permissionBits !== null &&
      Boolean(permissionBits & (Permission.ADMINISTRATOR | Permission.MENTION_EVERYONE))
  );
  // Discord exposes the participant moderation controls to Stage moderators,
  // which are defined by the same complete three-permission set as lifecycle
  // controls. The lower-level API still honors MUTE_MEMBERS for bot parity.
  const canModerateStage = $derived(canManageStage);
  const canRequestToSpeak = $derived(
    isStageChannel &&
      permissionBits !== null &&
      Boolean(permissionBits & (Permission.ADMINISTRATOR | Permission.REQUEST_TO_SPEAK))
  );
  const canJoinVoice = $derived(
    canConnect && (!isStageChannel || (stageLoaded && stageInstance !== null))
  );
  const permittedToSpeak = $derived(
    permissionBits === null ||
      isStageChannel ||
      Boolean(permissionBits & (Permission.ADMINISTRATOR | Permission.SPEAK))
  );
  const permittedToStream = $derived(
    permissionBits === null ||
      Boolean(permissionBits & (Permission.ADMINISTRATOR | Permission.STREAM))
  );
  const permittedToUseVad = $derived(
    permissionBits === null ||
      Boolean(permissionBits & (Permission.ADMINISTRATOR | Permission.USE_VAD))
  );
  const permittedToUseSoundboard = $derived(
    soundboardChannelSupported(selectedChannel()?.type, Boolean(callRef)) &&
      permissionBits !== null &&
      (Boolean(permissionBits & Permission.ADMINISTRATOR) ||
        (permissionBits &
          (Permission.VIEW_CHANNEL |
            Permission.CONNECT |
            Permission.SPEAK |
            Permission.USE_SOUNDBOARD)) ===
          (Permission.VIEW_CHANNEL |
            Permission.CONNECT |
            Permission.SPEAK |
            Permission.USE_SOUNDBOARD))
  );
  const canUseExternalSounds = $derived(
    !callRef &&
      permissionBits !== null &&
      Boolean(permissionBits & (Permission.ADMINISTRATOR | Permission.USE_EXTERNAL_SOUNDS))
  );
  const voiceCapabilitySummary = $derived(
    !canConnect
      ? 'You do not have permission to connect'
      : !permittedToSpeak && !permittedToStream
        ? 'You may listen, but cannot speak, use video, or share your screen'
        : !permittedToSpeak
          ? 'You may listen and share video, but cannot speak'
          : !permittedToStream
            ? 'You may speak, but cannot use video or share your screen'
            : 'Join to talk, share video, or present your screen'
  );
  const view = $derived.by(() => {
    // VoiceSession deliberately owns the LiveKit lifecycle outside Svelte's
    // proxy system. Reading the revision here makes its event-driven state
    // changes visible to the template.
    void revision;
    return {
      listeningVolume: (identity: string, stream = false) =>
        voice.listeningVolume(identity, stream),
      connected: voice.connected,
      connecting: voice.connecting,
      encrypted: voice.encrypted,
      microphone: voice.microphone,
      possibleFeedback: voice.possibleFeedback,
      silentMicrophone: voice.silentMicrophone,
      deafened: voice.deafened,
      camera: voice.camera,
      cameraAvailable: voice.cameraAvailable,
      canFlipCamera: voice.canFlipCamera,
      cameraFacing: voice.cameraFacing,
      cameraSwitching: voice.cameraSwitching,
      screen: voice.screen,
      screenPending: voice.screenPending,
      canSpeak: voice.canSpeak,
      canStream: voice.canStream,
      pushToTalkRequired: voice.pushToTalkRequired,
      participants: voice.participants(),
      prioritySpeakers: voice.prioritySpeakers(),
      tiles: voice.tiles()
    };
  });
  const shareStatus = $derived(
    !view.connected
      ? ''
      : view.screenPending === 'starting'
        ? $t('voice_screen_share_starting')
        : view.screenPending === 'stopping'
          ? $t('voice_screen_share_stopping')
          : view.screen
            ? $t('voice_screen_share_active')
            : ''
  );
  let panel = $state<HTMLElement>();
  const screens = $derived(view.tiles.filter((tile) => tile.source === 'screen_share'));
  const cameras = $derived(view.tiles.filter((tile) => tile.source !== 'screen_share'));
  const presenting = $derived(
    view.connected && !isStageChannel && !videoDetached && !takeoverPrompt && screens.length > 0
  );
  let controlsVisible = $state(false);
  let controlsTimer: ReturnType<typeof setTimeout> | undefined;

  function hideControls() {
    clearTimeout(controlsTimer);
    controlsVisible = false;
  }
  function revealControls() {
    if (!presenting) return;
    clearTimeout(controlsTimer);
    controlsVisible = true;
    controlsTimer = setTimeout(hideControls, 5000);
  }
  $effect(() => {
    if (presenting && panel?.matches(':hover')) revealControls();
    return hideControls;
  });
  $effect(() => {
    const connected = view.connected;
    const bits = permissionBits;
    if (isNativeDesktop() || !connected || bits === null) {
      lastBrowserPermissionProjection = null;
      return;
    }
    // Stage occupant state is the authoritative live media grant. Ordinary
    // SPEAK/STREAM/USE_VAD bits must not revoke a moderator's promotion; this
    // projection only retains the channel-level CONNECT revocation for Stage.
    if (isStageChannel) {
      lastBrowserPermissionProjection = null;
      if (!canConnect) {
        void voice.reconcileBrowserPermissions({
          canConnect: false,
          canSpeak: view.canSpeak,
          canStream: view.canStream,
          canUseVad: !view.pushToTalkRequired
        });
      }
      return;
    }
    const next = {
      reference: channelRef ?? '',
      canConnect,
      canSpeak: permittedToSpeak,
      canStream: permittedToStream,
      canUseVad: permittedToUseVad
    };
    const previous = lastBrowserPermissionProjection;
    lastBrowserPermissionProjection = next;
    const capabilityGained =
      previous?.reference === next.reference &&
      ((!previous.canSpeak && next.canSpeak) ||
        (!previous.canStream && next.canStream) ||
        (!previous.canUseVad && next.canUseVad));
    if (capabilityGained) {
      void requireFreshBrowserVoiceGrant();
      return;
    }
    void voice.reconcileBrowserPermissions(next).then(
      () => {
        if (mounted && !next.canConnect) {
          error = $t('ui_your_permission_to_connect_to_this_voice_chan_0d7f59e4');
        }
      },
      (caught) => {
        if (mounted) {
          error = userErrorMessage(
            caught,
            $t('ui_a_voice_permission_changed_and_the_media_conn_3ded6eec')
          );
        }
      }
    );
  });
  const elapsedVoiceTime = $derived(formatVoiceElapsed(startedAt, elapsedClock));
  $effect(() => {
    if (startedAt === null || !Number.isSafeInteger(startedAt) || startedAt <= 0) return;
    elapsedClock = Date.now();
    const timer = window.setInterval(() => (elapsedClock = Date.now()), 1_000);
    return () => window.clearInterval(timer);
  });
  // Native capture can be muted without muting the LiveKit publication.
  function remoteMicrophone(occupant?: VoiceOccupant, published?: boolean) {
    return (
      published !== false &&
      occupant?.can_speak !== false &&
      !occupant?.self_mute &&
      !occupant?.self_deaf &&
      !occupant?.server_mute &&
      !occupant?.server_deaf
    );
  }

  const participantCards = $derived.by(() => {
    if (!isNativeDesktop() || !view.connected || occupants.length === 0) {
      const roster = new Map(occupants.map((occupant) => [occupant.identity, occupant]));
      return view.participants.map((participant) => {
        const occupant = roster.get(participant.identity);
        return {
          ...participant,
          microphone: remoteMicrophone(occupant, participant.microphone),
          user: participant.local
            ? entities.currentUser
            : entities.users.get(occupant ? occupantKey(occupant) : participant.identity),
          priority: view.prioritySpeakers.has(participant.identity)
        };
      });
    }
    const localParticipant = view.participants.find((participant) => participant.local);
    const liveParticipants = new Map(
      view.participants
        .filter((participant) => !participant.local)
        .map((participant) => [participant.identity, participant])
    );
    return occupants.map((occupant) => {
      const local = isCurrentStageOccupant(occupant);
      const user = entities.users.get(occupantKey(occupant));
      const liveParticipant = local ? localParticipant : liveParticipants.get(occupant.identity);
      const priority = view.prioritySpeakers.has(occupant.identity);
      return {
        key: occupant.identity,
        identity: occupant.identity,
        user,
        name: userDisplayName(user),
        local,
        speaking: priority || (liveParticipant?.speaking ?? false),
        microphone: remoteMicrophone(occupant, liveParticipant?.microphone),
        camera: liveParticipant?.camera ?? false,
        screen: liveParticipant?.screen ?? false,
        priority
      };
    });
  });
  const activePriorityCards = $derived(
    participantCards.filter((participant) => participant.priority)
  );
  const currentStageVoiceState = $derived(
    occupants.find(
      (occupant) =>
        entities.currentUser?.id === occupant.user_id &&
        entities.currentUser?.origin_domain === occupant.user_domain
    ) ?? null
  );
  $effect(() => {
    const state = currentStageVoiceState;
    if (isNativeDesktop() || !view.connected || !isStageChannel || !state) return;
    const canSpeak = state.can_speak === true && state.suppressed !== true;
    void voice
      .reconcileParticipantPermissions({
        canSpeak,
        canStream: state.can_stream === true && state.suppressed !== true,
        canUseVad: canSpeak
      })
      .catch((caught) => {
        if (mounted) {
          error = userErrorMessage(
            caught,
            $t('ui_a_stage_permission_changed_and_the_media_conn_db82fee3')
          );
        }
      });
  });
  const targetSoundboardGuildRef = $derived.by(() => {
    const channel = selectedChannel();
    return channel?.guild_id && channel.guild_domain
      ? `${channel.guild_id}@${channel.guild_domain}`
      : null;
  });
  const soundboardUnavailableReason = $derived(
    soundboardPlaybackUnavailableReason({
      connected: view.connected,
      canSpeak: view.canSpeak && currentStageVoiceState?.can_speak !== false,
      selfMuted: !view.microphone || currentStageVoiceState?.self_mute === true,
      selfDeafened: view.deafened,
      serverMuted: currentStageVoiceState?.server_mute,
      serverDeafened: currentStageVoiceState?.server_deaf,
      suppressed: currentStageVoiceState?.suppressed
    })
  );
  const canPlaySoundboard = $derived(
    permittedToUseSoundboard && soundboardUnavailableReason === null
  );
  const visibleSoundboardGroups = $derived(
    soundboardGroups.filter((group) =>
      soundboardSourceAllowed(
        targetSoundboardGuildRef,
        group.key === 'default' ? null : group.key,
        canUseExternalSounds
      )
    )
  );
  const stageSpeakers = $derived(occupants.filter((occupant) => occupant.suppressed === false));
  const stageRequesting = $derived(
    occupants.filter(
      (occupant) => occupant.suppressed && Boolean(occupant.request_to_speak_timestamp)
    )
  );
  const stageAudience = $derived(
    occupants.filter((occupant) => occupant.suppressed && !occupant.request_to_speak_timestamp)
  );

  const changed = () => {
    revision += 1;
    error = voice.error;
    videoDegraded = voice.videoDegraded;
  };

  function selectedChannel(reference = channelRef) {
    if (!reference) return null;
    return entities.channels.values.find((item) => entityKey(item) === reference) ?? null;
  }

  function monitorChannelPolicy(channel: Channel) {
    joinedPolicy = { reference: entityRef(channel), encryption: encryptionPolicy(channel) };
  }

  function encryptionPolicy(channel: Channel): string {
    return JSON.stringify([
      channel.encryption_mode,
      channel.encryption_state,
      channel.encryption_group_id,
      channel.encryption_epoch,
      channel.encryption_policy_generation
    ]);
  }

  $effect(() => {
    if (!joinedPolicy) return;
    const channel = selectedChannel(joinedPolicy.reference);
    if (!channel || joinedPolicy.encryption !== encryptionPolicy(channel)) {
      void leave().then(() => {
        if (mounted) error = $t('voice_encryption_changed');
      });
    }
  });

  function occupantKey(occupant: VoiceOccupant) {
    return `${occupant.user_id}@${occupant.user_domain}`;
  }

  function isCurrentStageOccupant(occupant: VoiceOccupant): boolean {
    return (
      entities.currentUser?.id === occupant.user_id &&
      entities.currentUser?.origin_domain === occupant.user_domain
    );
  }

  function canModerateStageOccupant(occupant: VoiceOccupant): boolean {
    if (!canModerateStage) return false;
    const channel = selectedChannel();
    if (!channel?.guild_id || !channel.guild_domain) return false;
    const guild = entities.guilds.get(`${channel.guild_id}@${channel.guild_domain}`);
    const currentUser = entities.currentUser;
    const target = entities.users.get(occupantKey(occupant));
    if (!guild || !currentUser || !target) return false;
    const guildMembers = entities.members.values.filter(
      (member) =>
        member.guild_id === channel.guild_id && member.guild_domain === channel.guild_domain
    );
    return guildMemberOutranks(guild, currentUser, target, guildMembers);
  }

  async function updateStageVoiceState(
    occupant: VoiceOccupant | null,
    patch: {
      suppress?: boolean;
      stage_invitation_id?: string;
      invitation_response?: 'accept' | 'decline';
      request_to_speak_timestamp?: string | null;
    }
  ) {
    const channel = selectedChannel();
    if (!channel?.guild_id || !channel.guild_domain || stageVoiceBusy) return;
    const self = occupant === null;
    if (!self && !canModerateStageOccupant(occupant)) return;
    const userRef = self
      ? entities.currentUser
        ? entityRef(entities.currentUser)
        : ''
      : `${occupant.user_id}@${occupant.user_domain}`;
    const source = occupants.find((item) => occupantKey(item) === userRef);
    if (!userRef || !source || pendingStageUpdate === source) return;
    stageVoiceBusy = userRef;
    error = '';
    try {
      await api<void>(
        `/guilds/${encodeURIComponent(`${channel.guild_id}@${channel.guild_domain}`)}/voice-states/${self ? '@me' : encodeURIComponent(userRef)}`,
        { method: 'PATCH', body: JSON.stringify({ ...patch, channel_id: entityRef(channel) }) }
      );
      pendingStageUpdate = source;
    } catch (caught) {
      error = userErrorMessage(caught, $t('ui_could_not_update_this_stage_participant_935208d2'));
    } finally {
      stageVoiceBusy = '';
    }
  }

  function toggleRequestToSpeak() {
    if (
      !currentStageVoiceState?.suppressed ||
      (!currentStageVoiceState.request_to_speak_timestamp && !canRequestToSpeak)
    )
      return;
    void updateStageVoiceState(null, {
      request_to_speak_timestamp: currentStageVoiceState.request_to_speak_timestamp
        ? null
        : new Date().toISOString()
    });
  }

  async function senderDeviceId(channel: Channel): Promise<string | null> {
    if (channel?.encryption_mode !== 'e2ee') return null;
    const user = entities.currentUser;
    if (!user) throw new Error($t('ui_sign_in_again_before_joining_encrypted_voice_2ec63236'));
    return (await initializeE2EE(user)).deviceId;
  }

  const moved = (event: Event) => {
    const { grant, channelRef: targetRef } = (
      event as CustomEvent<{ grant: VoiceToken; channelRef: string }>
    ).detail;
    if (!voice.connected || !grant.move_session_id || grant.move_session_id !== voice.moveSessionId)
      return;
    cancelRecovery();
    const generation = connectionFence.begin();
    joinController?.abort();
    joinController = null;
    void (async () => {
      try {
        const channel = selectedChannel(targetRef);
        if (!channel)
          throw new Error($t('ui_the_destination_voice_channel_is_unavailable_1b495919'));
        const targetEncrypted = channel.encryption_mode === 'e2ee';
        if (voice.encrypted !== targetEncrypted) {
          await voice.disconnect();
          throw new Error($t('ui_the_destination_uses_a_different_voice_encryp_33e3a699'));
        }
        monitorChannelPolicy(channel);
        const key = await mediaKey(grant, channel);

        const deviceId = await senderDeviceId(channel);
        if (!mounted || !connectionFence.isCurrent(generation)) return;
        await voice.disconnect();
        if (!mounted || !connectionFence.isCurrent(generation)) return;
        const destination = scope(targetRef);
        grantGeneration = grant.generation;
        if (destination) resume.remember(destination, grant.connection_id);
        if (isNativeDesktop()) {
          await voice.connectNative(targetRef, false, grant, channel, key, deviceId ?? undefined);
          return;
        }
        await voice.connect(grant, channel, key);
        if (!mounted || !connectionFence.isCurrent(generation)) await voice.disconnect();
        else if (audioHost) {
          detachAudio?.();
          detachAudio = voice.attachAudio(audioHost);
        }
      } catch (caught) {
        if (mounted && connectionFence.isCurrent(generation)) {
          error = userErrorMessage(
            caught,
            $t('ui_could_not_move_voice_rooms_try_joining_again_a250680a')
          );
        }
      }
    })();
  };

  const receivingSoundboardChannel = $derived(
    view.connected && !view.deafened && !currentStageVoiceState?.server_deaf ? channelRef : null
  );
  $effect(() => {
    const channel = receivingSoundboardChannel;
    if (!channel) return;
    const controller = new AbortController();
    const soundboardPlayed = (event: Event) => {
      const detail = (
        event as CustomEvent<{
          channel_id?: string;
          channel_domain?: string;
          user_id?: string;
          user_domain?: string;
          download_url?: string;
          media_authority?: string;
          media_origin?: string;
          effective_volume?: number;
          sound?: { name?: string; media_hash?: string; content_type?: string };
        }>
      ).detail;
      if (`${detail.channel_id}@${detail.channel_domain}` !== channel) return;
      void playSoundboardMedia(
        {
          downloadUrl: detail.download_url ?? '',
          authorityDomain: detail.media_authority ?? '',
          mediaOrigin: detail.media_origin ?? '',
          expectedSha256: detail.sound?.media_hash ?? '',
          contentType: detail.sound?.content_type ?? ''
        },
        voice,
        `${detail.user_id}@${detail.user_domain}`,
        detail.effective_volume ?? 1,
        controller.signal
      ).catch((caught) => {
        if (!controller.signal.aborted) {
          error = userErrorMessage(
            caught,
            `Could not play ${detail.sound?.name ? `“${detail.sound.name}”` : $t('ui_the_guild_sound_aa76f54b')}. Check this app's audio permissions.`
          );
        }
      });
    };
    window.addEventListener('kaede:voice-soundboard', soundboardPlayed, {
      signal: controller.signal
    });
    return () => controller.abort();
  });

  const stageChanged = (event: Event) => {
    const detail = (
      event as CustomEvent<{
        eventType: 'STAGE_INSTANCE_CREATE' | 'STAGE_INSTANCE_UPDATE' | 'STAGE_INSTANCE_DELETE';
        stage: StageInstance;
      }>
    ).detail;
    if (!channelRef || `${detail.stage.channel_id}@${detail.stage.channel_domain}` !== channelRef)
      return;
    stageInstance = detail.eventType === 'STAGE_INSTANCE_DELETE' ? null : detail.stage;
    stageLoaded = true;
  };

  const releasePushToTalk = () => {
    if (voice.pushToTalkRequired) void voice.stopPushToTalk().catch(() => undefined);
  };

  beforeNavigate((navigation) => {
    const { from, to } = navigation;
    if (!from || !to || (!preparingRTC && !voice.connecting && !voice.connected)) return;
    const guildSettings =
      channelRef &&
      from.route.id === '/(app)/g/[guildId]/[channelId]' &&
      to.route.id === '/(app)/g/[guildId]/settings' &&
      from.params?.guildId &&
      to.params?.guildId === from.params.guildId;
    if (!guildSettings && to.route.id !== '/(app)/settings') return;

    // Keep the call's audio, permission checks and gateway handlers on the same route.
    navigation.cancel();
    releasePushToTalk();
    void goto(inCallSettingsPath(from.url, to.url.hash, guildSettings ? 'guild' : 'user'));
  });

  const releasePushToTalkWhenHidden = () => {
    if (document.visibilityState !== 'visible') releasePushToTalk();
  };

  onMount(() => {
    mounted = true;
    voice.addEventListener('change', changed);
    voice.addEventListener('transportlost', transportLost);
    voice.addEventListener('transportrestored', restored);
    voice.addEventListener('transportended', ended);
    window.addEventListener('kaede:voice-token', moved);
    window.addEventListener('kaede:stage-instance', stageChanged);
    window.addEventListener('blur', releasePushToTalk);
    document.addEventListener('visibilitychange', releasePushToTalkWhenHidden);
    if (audioHost) detachAudio = voice.attachAudio(audioHost);
    if (selectedChannel()?.type === 13) void loadStageInstance();
    if (callRef) void join();
  });

  async function mediaKey(grant: VoiceToken, channel: Channel): Promise<ArrayBuffer | undefined> {
    expectedVoicePolicy(grant, channel);
    if (!grant.e2ee) return undefined;
    const user = entities.currentUser;
    if (!user) throw new Error($t('ui_encrypted_room_state_is_unavailable_on_this_d_3c6e6cd7'));
    const client = await initializeE2EE(user);
    await client.syncRoomState(channel);
    return client.exportMediaKey(
      channel,
      [
        'kaede-livekit-key-v1',
        grant.media_protocol,
        grant.media_suite,
        grant.media_session_id,
        grant.media_epoch,
        grant.room
      ].join('\0')
    );
  }

  onDestroy(() => {
    mounted = false;
    ended();
    connectionFence.invalidate();
    joinController?.abort();
    joinController = null;
    voice.removeEventListener('change', changed);
    voice.removeEventListener('transportlost', transportLost);
    voice.removeEventListener('transportrestored', restored);
    voice.removeEventListener('transportended', ended);
    window.removeEventListener('kaede:voice-token', moved);
    window.removeEventListener('kaede:stage-instance', stageChanged);
    window.removeEventListener('blur', releasePushToTalk);
    document.removeEventListener('visibilitychange', releasePushToTalkWhenHidden);
    detachAudio?.();
    void voice.disconnect();
  });

  async function leave() {
    joinedPolicy = null;
    ended();
    connectionFence.invalidate();
    joinController?.abort();
    joinController = null;
    await voice.disconnect();
    if (callRef) await onLeaveCall?.(callRef);
  }

  async function requireFreshBrowserVoiceGrant() {
    joinedPolicy = null;
    ended();
    connectionFence.invalidate();
    joinController?.abort();
    joinController = null;
    await voice.disconnect();
    if (mounted) error = $t('ui_voice_permissions_changed_rejoin_to_refresh_y_7cb6973c');
  }

  function keepVoiceElsewhere() {
    takeoverPrompt = null;
    if (callRef) onKeepCallElsewhere?.(callRef);
  }

  async function join(takeover = false, audio?: AudioState, automatic = false) {
    if (!mounted || preparingRTC || (voice.connecting && !audio)) return;
    if (!automatic) cancelRecovery();
    if (!canJoinVoice) {
      error = isStageChannel
        ? 'This Stage has not started yet.'
        : 'You do not have permission to join this voice channel.';
      return;
    }
    const generation = connectionFence.begin();
    joinController?.abort();
    const controller = new AbortController();
    joinController = controller;
    error = '';
    takeoverPrompt = null;
    preparingRTC = true;
    const target = scope();
    let requestingGrant = false;
    try {
      if (audio) {
        await voice.disconnect();
        if (!mounted || !connectionFence.isCurrent(generation) || target !== scope()) return;
      }
      const channel = selectedChannel();
      if (!channel)
        throw new Error($t('ui_voice_channel_policy_is_unavailable_refresh_a_412347ce'));
      monitorChannelPolicy(channel);
      const deviceId = await senderDeviceId(channel);
      const path = callRef
        ? `/calls/${encodeURIComponent(callRef)}/voice/token`
        : `/channels/${encodeURIComponent(channelRef ?? '')}/voice/token`;
      let routing;
      try {
        const current = await api<RTCRouting>(rtcPath, { signal: controller.signal });
        if (!selectedRegion) selectedRegion = current.default_region ?? 'automatic';
        rtcRouting = current;
        if (current.provider === 'cinnamon') {
          const region = current.allow_region_selection
            ? callRef
              ? 'automatic'
              : selectedRegion || null
            : null;
          const automatic = region === 'automatic' || (!region && !current.default_region);
          const latency = automatic
            ? await recentRegionalLatency({ regions: current.probes, max_age_seconds: 60 })
            : {};
          routing = { region, latency, probe_ticket: current.probe_ticket };
        }
      } catch {
        /* Older instances and failed discovery retain default routing. */
      }
      if (controller.signal.aborted || !connectionFence.isCurrent(generation)) return;
      const previous = !takeover && target ? await resume.previous(target) : undefined;
      if (controller.signal.aborted || !connectionFence.isCurrent(generation) || target !== scope())
        return;
      if (automatic && (!previous || grantGeneration === undefined)) {
        error = 'Voice could not reconnect. Join again to retry.';
        return;
      }
      const id = pendingRecoveryId ?? base64url(randomBytes(32));
      if (automatic) pendingRecoveryId = id;
      requestingGrant = true;
      const grant = await api<VoiceToken>(path, {
        method: 'POST',
        headers: isNativeDesktop() ? undefined : { 'X-Kaede-Media-Key-Bits': '256' },
        body: JSON.stringify({
          sender_device_id: deviceId,
          connection_id: id,
          recovery_generation: automatic ? grantGeneration : undefined,
          previous_connection_id: previous,
          takeover,
          client_kind: isNativeDesktop() ? 'desktop' : 'web',
          ...(routing ? { routing } : {})
        }),
        signal: controller.signal
      });
      if (!mounted || !connectionFence.isCurrent(generation) || controller.signal.aborted) return;
      requestingGrant = false;
      if (target !== scope()) return;
      grantGeneration = grant.generation;
      pendingRecoveryId = undefined;
      if (target) resume.remember(target, grant.connection_id);
      const key = await mediaKey(grant, channel);
      if (!mounted || !connectionFence.isCurrent(generation) || controller.signal.aborted) return;
      if (isNativeDesktop()) {
        const reference = callRef ?? channelRef;
        if (!reference) throw new Error($t('ui_voice_channel_is_unavailable_7a98368b'));
        await voice.connectNative(
          reference,
          Boolean(callRef),
          grant,
          channel,
          key,
          deviceId ?? undefined
        );
      } else {
        await voice.connect(grant, channel, key, audio);
      }
      if (!mounted || !connectionFence.isCurrent(generation) || controller.signal.aborted) {
        // Native joins have their own generation fence in Rust. A stale
        // invocation may finish after a newer native join has started, so an
        // unconditional leave here could tear down that newer call.
        if (!isNativeDesktop()) await voice.disconnect();
        return;
      }
      if (audioHost) {
        detachAudio?.();
        detachAudio = voice.attachAudio(audioHost);
      }
    } catch (caught) {
      if (mounted && connectionFence.isCurrent(generation) && !controller.signal.aborted) {
        if (
          automatic &&
          audio &&
          requestingGrant &&
          (caught instanceof TypeError ||
            (caught instanceof DOMException && caught.name === 'TimeoutError') ||
            (caught instanceof ApiError && (caught.status === 0 || caught.status >= 500)))
        ) {
          scheduleRecovery(audio, caught instanceof ApiError ? (caught.retryAfterMs ?? 0) : 0);
          return;
        }
        joinedPolicy = null;
        if (callRef && caught instanceof ApiError && caught.code === 'CALL_NOT_FOUND') {
          error = '';
          onCallEnded?.(callRef);
        } else if (caught instanceof ApiError && caught.code === 'VOICE_SESSION_ENDED') {
          ended();
          error = 'This voice session ended. Join again to start a new connection.';
        } else if (caught instanceof ApiError && caught.code === 'VOICE_ACTIVE_ELSEWHERE') {
          const activeClient =
            typeof caught.detail.active_client === 'string' ? caught.detail.active_client : '';
          takeoverPrompt =
            activeClient === 'mobile'
              ? 'your phone or tablet'
              : activeClient === 'desktop'
                ? 'the desktop app'
                : activeClient === 'web'
                  ? 'another browser'
                  : 'another device';
          error = '';
        } else {
          error =
            caught instanceof ApiError
              ? caught.code === 'MISSING_PERMISSIONS'
                ? 'You do not have permission to join this voice channel.'
                : caught.message
              : voice.error ||
                userErrorMessage(
                  caught,
                  $t('ui_could_not_join_voice_check_your_network_and_m_e636db48')
                );
        }
      }
    } finally {
      if (!requestingGrant || !joinedPolicy) recovering = false;
      preparingRTC = false;
      if (joinController === controller) joinController = null;
    }
  }

  async function safely(action: () => Promise<void>) {
    error = '';
    try {
      await action();
    } catch (caught) {
      if (mounted)
        error = userErrorMessage(caught, $t('ui_voice_control_failed_try_again_b01a1b36'));
    }
  }

  function pushToTalkPointerDown(event: PointerEvent) {
    event.preventDefault();
    (event.currentTarget as HTMLButtonElement).setPointerCapture(event.pointerId);
    void safely(() => voice.startPushToTalk());
  }

  function pushToTalkPointerUp(event: PointerEvent) {
    event.preventDefault();
    void safely(() => voice.stopPushToTalk());
  }

  function pushToTalkKeyDown(event: KeyboardEvent) {
    if ((event.key !== ' ' && event.key !== 'Enter') || event.repeat) return;
    event.preventDefault();
    void safely(() => voice.startPushToTalk());
  }

  function pushToTalkKeyUp(event: KeyboardEvent) {
    if (event.key !== ' ' && event.key !== 'Enter') return;
    event.preventDefault();
    void safely(() => voice.stopPushToTalk());
  }

  async function toggleSoundboard() {
    if (!canPlaySoundboard) {
      soundboardOpen = false;
      return;
    }
    soundboardOpen = !soundboardOpen;
    if (!soundboardOpen || soundboardGroups.length || soundboardLoading) return;
    const channel = selectedChannel();
    if (!channel?.guild_id || !channel.guild_domain) return;
    soundboardLoading = true;
    try {
      const guilds = [...entities.guilds.values]
        .filter((guild) =>
          soundboardSourceAllowed(
            `${channel.guild_id}@${channel.guild_domain}`,
            entityRef(guild),
            canUseExternalSounds
          )
        )
        .sort((left, right) => {
          const leftCurrent =
            left.id === channel.guild_id && left.origin_domain === channel.guild_domain;
          const rightCurrent =
            right.id === channel.guild_id && right.origin_domain === channel.guild_domain;
          if (leftCurrent !== rightCurrent) return leftCurrent ? -1 : 1;
          return left.name.localeCompare(right.name);
        });
      const [defaultResult, ...guildResults] = await Promise.allSettled([
        api<SoundboardSound[]>('/soundboard-default-sounds'),
        ...guilds.map((guild) =>
          api<{ items: SoundboardSound[] }>(
            `/guilds/${encodeURIComponent(entityRef(guild))}/soundboard-sounds`
          )
        )
      ]);
      if (
        defaultResult.status === 'rejected' &&
        guildResults.every((result) => result.status === 'rejected')
      ) {
        throw defaultResult.reason;
      }
      const groups: SoundboardGroup[] = [];
      if (defaultResult.status === 'fulfilled' && defaultResult.value.length) {
        groups.push({
          key: 'default',
          label: $t('ui_discord_sounds_4704277b'),
          sounds: defaultResult.value
        });
      }
      guildResults.forEach((result, index) => {
        if (result.status !== 'fulfilled' || !result.value.items.length) return;
        const source = guilds[index];
        groups.push({
          key: entityRef(source),
          label:
            source.id === channel.guild_id && source.origin_domain === channel.guild_domain
              ? `${source.name} · Current server`
              : source.name,
          sounds: result.value.items
        });
      });
      soundboardGroups = groups;
    } catch (caught) {
      error = userErrorMessage(
        caught,
        $t('ui_could_not_load_available_soundboard_sounds_6b120ce7')
      );
      soundboardOpen = false;
    } finally {
      soundboardLoading = false;
    }
  }

  async function sendSoundboardSound(sound: SoundboardSound) {
    const sourceGuildRef =
      sound.guild_id && sound.guild_domain ? `${sound.guild_id}@${sound.guild_domain}` : null;
    if (
      !channelRef ||
      soundboardBusy ||
      !canPlaySoundboard ||
      !soundboardSourceAllowed(targetSoundboardGuildRef, sourceGuildRef, canUseExternalSounds)
    )
      return;
    soundboardBusy = entityRef(sound);
    try {
      await api(`/channels/${encodeURIComponent(channelRef)}/send-soundboard-sound`, {
        method: 'POST',
        body: JSON.stringify({
          sound_id: entityRef(sound),
          sound_version: sound.version,
          ...(sound.guild_id && sound.guild_domain
            ? { source_guild_id: `${sound.guild_id}@${sound.guild_domain}` }
            : {})
        })
      });
      soundboardOpen = false;
    } catch (caught) {
      error = userErrorMessage(caught, `Could not play “${sound.name}” in voice.`);
    } finally {
      soundboardBusy = '';
    }
  }

  async function loadStageInstance() {
    if (!channelRef || stageLoading) return;
    stageLoading = true;
    try {
      stageInstance = await api<StageInstance>(
        `/stage-instances/${encodeURIComponent(channelRef)}`
      );
    } catch (caught) {
      if (caught instanceof ApiError && caught.status === 404) {
        stageInstance = null;
      } else {
        error = userErrorMessage(caught, $t('ui_could_not_load_this_stage_a500ec6a'));
      }
    } finally {
      stageLoading = false;
      stageLoaded = true;
    }
  }

  async function startStage() {
    if (!channelRef || !canManageStage || stageLoading) return;
    const targetRef = channelRef;
    const result = await promptWithOptionDialog({
      title: 'Start Stage',
      inputLabel: 'What is this Stage about?',
      inputPlaceholder: 'Enter a Stage topic',
      inputDefault: stageInstance?.topic ?? '',
      inputMaxLength: 120,
      inputRequired: true,
      validate: (value) =>
        value.length > 120 ? $t('ui_stage_topics_can_be_at_most_120_characters_dae43069') : null,
      checkboxLabel: canNotifyStage
        ? $t('ui_notify_everyone_in_this_server_that_the_stage_619e8203')
        : undefined,
      checkboxDefault: false,
      confirmLabel: 'Start Stage'
    });
    if (!result || channelRef !== targetRef || !canManageStage || stageLoading) return;
    const topic = result.value.trim();
    if (!topic) return;
    if (topic.length > 120) {
      error = $t('ui_stage_topics_can_be_at_most_120_characters_dae43069');
      return;
    }
    stageLoading = true;
    error = '';
    try {
      const sendStartNotification = canNotifyStage && result.checked;
      stageInstance = await api<StageInstance>('/stage-instances', {
        method: 'POST',
        body: JSON.stringify({
          channel_id: channelRef,
          topic,
          privacy_level: 2,
          send_start_notification: sendStartNotification
        })
      });
      stageLoaded = true;
    } catch (caught) {
      error = userErrorMessage(caught, $t('ui_could_not_start_this_stage_774bd91c'));
    } finally {
      stageLoading = false;
    }
  }

  async function editStageTopic() {
    if (!channelRef || !stageInstance || !canManageStage || stageLoading) return;
    const targetRef = channelRef;
    const originalTopic = stageInstance.topic;
    const topic = (
      await promptDialog({
        title: 'Edit Stage topic',
        inputLabel: 'Stage topic',
        inputDefault: originalTopic,
        inputMaxLength: 120,
        inputRequired: true,
        disableIfUnchanged: true,
        validate: (value) =>
          value.length > 120 ? $t('ui_stage_topics_can_be_at_most_120_characters_dae43069') : null,
        confirmLabel: 'Save topic'
      })
    )?.trim();
    if (
      !topic ||
      topic === originalTopic ||
      channelRef !== targetRef ||
      !stageInstance ||
      !canManageStage ||
      stageLoading
    )
      return;
    if (topic.length > 120) {
      error = $t('ui_stage_topics_can_be_at_most_120_characters_dae43069');
      return;
    }
    stageLoading = true;
    error = '';
    try {
      stageInstance = await api<StageInstance>(
        `/stage-instances/${encodeURIComponent(channelRef)}`,
        { method: 'PATCH', body: JSON.stringify({ topic }) }
      );
    } catch (caught) {
      error = userErrorMessage(caught, $t('ui_could_not_update_the_stage_topic_3c463968'));
    } finally {
      stageLoading = false;
    }
  }

  async function endStage() {
    if (!channelRef || !stageInstance || !canManageStage || stageLoading) return;
    const targetRef = channelRef;
    const confirmed = await confirmDialog({
      title: 'End Stage',
      message: $t('ui_end_this_stage_for_everyone_5569b25d'),
      confirmLabel: 'End Stage',
      danger: true
    });
    if (!confirmed || channelRef !== targetRef || !stageInstance || !canManageStage || stageLoading)
      return;
    stageLoading = true;
    error = '';
    try {
      await api(`/stage-instances/${encodeURIComponent(channelRef)}`, { method: 'DELETE' });
      stageInstance = null;
      stageLoaded = true;
    } catch (caught) {
      error = userErrorMessage(caught, $t('ui_could_not_end_this_stage_67e01a3b'));
    } finally {
      stageLoading = false;
    }
  }

  async function startScreenShare(preferences: MediaQualityPreferences, sourceId: string | null) {
    await voice.startScreenShare(preferences, sourceId);
  }
</script>

{#snippet participantAvatar(user: UserSummary | null | undefined, name: string)}
  {@const src = user?.avatar_hash ? assetUrl(user.avatar_hash, 'thumbnail_128', user) : ''}
  {#if src}
    {#key src}
      <img
        class="voice-avatar"
        {src}
        alt=""
        onerror={(event) => event.currentTarget.setAttribute('hidden', '')}
      />
    {/key}
  {/if}
  <span>{name.slice(0, 1).toUpperCase()}</span>
{/snippet}

{#snippet stageGroup(title: string, people: VoiceOccupant[])}
  {#if people.length}
    <section class="stage-participant-group" aria-label={title}>
      <h3>{title} — {people.length}</h3>
      <div class="stage-participant-list">
        {#each people as occupant (`${occupant.user_id}@${occupant.user_domain}`)}
          {@const self = isCurrentStageOccupant(occupant)}
          {@const user = entities.users.get(occupantKey(occupant))}
          {@const name = userDisplayName(user)}
          <article class="stage-participant">
            <span class="stage-participant-avatar" aria-hidden="true">
              {@render participantAvatar(user, name)}
            </span>
            <div>
              <strong>{name}</strong>
              {#if self}<small>{$t('ui_you_08b04193')}</small>{/if}
            </div>
            {#if !self && view.connected}<ListeningVolume
                label="Voice volume"
                value={view.listeningVolume(`${occupant.user_id}@${occupant.user_domain}`)}
                onChange={(value) =>
                  voice.setListeningVolume(
                    `${occupant.user_id}@${occupant.user_domain}`,
                    false,
                    value
                  )}
              />{/if}
            {#if !self && canModerateStageOccupant(occupant)}
              <button
                class="secondary"
                disabled={Boolean(
                  stageVoiceBusy || pendingStageUpdate === occupant || occupant.stage_invitation_id
                )}
                onclick={() =>
                  void updateStageVoiceState(occupant, { suppress: !occupant.suppressed })}
              >
                {#if !occupant.suppressed}
                  {$t('ui_move_to_audience_05b73155')}
                {:else if occupant.stage_invitation_id}
                  {$t('stage_invited')}
                {:else if occupant.request_to_speak_timestamp}
                  {$t('stage_approve_request')}
                {:else}
                  {$t('ui_invite_to_speak_b8bcd639')}
                {/if}
              </button>
            {/if}
          </article>
        {/each}
      </div>
    </section>
  {/if}
{/snippet}

{#snippet prioritySpeakers()}
  {#if activePriorityCards.length}
    <div class="priority-speaker-roster" role="status">
      <Icon name="megaphone" size={17} />
      <span>
        {$t('ui_value0_value1_speaking_with_priority_bc61d2c3', {
          value0: String(activePriorityCards.map((participant) => participant.name).join(', ')),
          value1: String(activePriorityCards.length === 1 ? ' is' : ' are')
        })}
      </span>
    </div>
  {/if}
{/snippet}

{#snippet cameraTile(tile: VoiceTile)}
  <article class:priority-speaker={view.prioritySpeakers.has(tile.identity)} class="video-tile">
    {#if view.prioritySpeakers.has(tile.identity)}
      <span
        class="priority-speaker-cue"
        title={$t('ui_priority_speaker_415c3cdd')}
        aria-label={$t('ui_priority_speaker_415c3cdd')}
      >
        <Icon name="megaphone" size={17} />
      </span>
    {/if}
    <div class="video-host" use:attachVideo={tile}></div>
    {#if !tile.local}
      <ListeningVolumeMenu
        name={tile.name}
        voice={view.listeningVolume(tile.identity)}
        stream={view.listeningVolume(tile.identity, true)}
        onChange={(stream, value) => voice.setListeningVolume(tile.identity, stream, value)}
      />
    {:else if view.camera && view.canFlipCamera}
      <button
        type="button"
        class="camera-flip-button"
        disabled={view.cameraSwitching}
        aria-busy={view.cameraSwitching}
        aria-label={view.cameraFacing === 'environment'
          ? 'Switch to front camera'
          : 'Switch to back camera'}
        title={view.cameraFacing === 'environment'
          ? 'Switch to front camera'
          : 'Switch to back camera'}
        onclick={() => safely(() => voice.flipCamera())}
      >
        <Icon name="camera-flip" size={18} />
      </button>
    {/if}
    <span class="video-tile-name"
      >{tile.local && tile.nativeFrame
        ? $t('ui_you_08b04193')
        : tile.name + (tile.local ? $t('ui_you_9d84cd48') : '')}</span
    >
  </article>
{/snippet}

<section
  class="voice-panel"
  bind:this={panel}
  class:presenting
  class:multiple-screens={screens.length > 1}
  class:idle={presenting && !controlsVisible && !soundboardOpen}
  onpointerenter={revealControls}
  onpointermove={revealControls}
  onpointerdown={revealControls}
  onpointerleave={(event) => {
    if (event.pointerType !== 'touch') hideControls();
  }}
  class:dm-takeover={Boolean(callRef && takeoverPrompt)}
  aria-label={$t('ui_voice_channel_52909660')}
>
  <header class="voice-heading" class:sharing={Boolean(shareStatus)}>
    <div class="voice-status">
      {#if shareStatus}
        <span class="share-icon" aria-hidden="true"><Icon name="screen" size={23} /></span>
      {:else}
        <span class:connected={view.connected} class="status-dot" aria-hidden="true"></span>
      {/if}
      <div>
        <strong aria-live="polite">
          {shareStatus ||
            (isStageChannel
              ? (stageInstance?.topic ?? $t('ui_stage_channel_7dda295e'))
              : view.connected
                ? $t('ui_voice_connected_a81da256')
                : $t('ui_voice_channel_52909660'))}
        </strong>
        <span>
          {#if shareStatus && stageInstance?.topic}{stageInstance.topic} ·
          {/if}
          {isStageChannel && !stageLoaded
            ? $t('ui_loading_stage_c5500254')
            : isStageChannel && !stageInstance
              ? $t('ui_the_stage_has_not_started_dce9b212')
              : view.connected
                ? `${participantCards.length} ${participantCards.length === 1 ? 'participant' : 'participants'} · ${view.encrypted ? $t('ui_end_to_end_encrypted_f01afb7a') : $t('ui_not_end_to_end_encrypted_fbac7965')}${elapsedVoiceTime ? ` · ${elapsedVoiceTime}` : ''}`
                : elapsedVoiceTime
                  ? `Active for ${elapsedVoiceTime} · ${voiceCapabilitySummary}`
                  : voiceCapabilitySummary}
        </span>
      </div>
    </div>
    <div class="voice-heading-actions">
      {#if recovering}
        <span role="status">Reconnecting…</span>
        <button class="secondary" onclick={() => safely(leave)}
          >{callRef ? $t('call_leave') : 'Leave voice'}</button
        >
      {:else if view.connected && !presenting}
        <button
          class="secondary"
          disabled={preparingRTC || !canJoinVoice}
          onclick={() => join(false, currentAudio())}>Reconnect voice</button
        >
      {/if}
      {#if view.connected && view.screen}
        <button
          class="stop-sharing"
          disabled={Boolean(view.screenPending)}
          onclick={() => safely(() => voice.stopScreenShare())}
          >{$t('ui_stop_sharing_b2c78147')}</button
        >
      {/if}
      {#if isNativeDesktop() && view.connected && (videoDetached || view.tiles.some((tile) => !tile.local && tile.source === 'screen_share'))}
        <button
          class="secondary window-action"
          title={$t('voice_screen_pip')}
          aria-label={$t('voice_screen_pip')}
          onclick={() => openVideoWindow('pip')}
        >
          {#if presenting}<Icon name="pip" size={19} />{:else}{$t('voice_screen_pip')}{/if}
        </button>
        <button
          class="secondary window-action"
          title={$t('voice_screen_popout')}
          aria-label={$t('voice_screen_popout')}
          onclick={() => openVideoWindow('popout')}
        >
          {#if presenting}<Icon name="popout" size={18} />{:else}{$t('voice_screen_popout')}{/if}
        </button>
        {#if videoDetached}
          <button class="secondary" onclick={() => openVideoWindow('close')}
            >Return video to channel</button
          >
        {/if}
      {/if}
      {#if canManageStage && stageLoaded}
        {#if stageInstance}
          <button class="secondary" disabled={stageLoading} onclick={editStageTopic}
            >{$t('ui_edit_topic_d0b599b6')}</button
          >
          <button class="danger" disabled={stageLoading} onclick={endStage}
            >{$t('ui_end_stage_5e3d874c')}</button
          >
        {:else}
          <button class="primary" disabled={stageLoading} onclick={startStage}
            >{$t('ui_start_stage_dbd54230')}</button
          >
        {/if}
      {/if}
      {#if !view.connected && !recovering && !takeoverPrompt && (!isStageChannel || stageInstance)}
        {#if !callRef && rtcRouting?.provider === 'cinnamon' && rtcRouting.allow_region_selection}
          <label class="rtc-region-choice"
            >Call region
            <select bind:value={selectedRegion} disabled={preparingRTC || view.connecting}>
              <option value="automatic">Automatic</option>
              {#each rtcRouting.regions as region (region.id)}<option value={region.id}
                  >{region.name}</option
                >{/each}
            </select>
            <small>Active calls keep their existing region.</small>
          </label>
        {/if}
        <button
          class="primary"
          disabled={preparingRTC || view.connecting || !canJoinVoice}
          title={!canConnect
            ? $t('ui_you_do_not_have_permission_to_join_this_voice_4875c87d')
            : undefined}
          onclick={() => join()}
        >
          {preparingRTC || view.connecting
            ? $t('ui_connecting_72021eb7')
            : callRef
              ? $t('call_join')
              : isStageChannel
                ? $t('ui_join_audience_deb0900c')
                : $t('ui_join_voice_201f8c4e')}
        </button>
        {#if callRef}
          <button
            class="end-call"
            aria-label={$t('call_leave')}
            title={$t('call_leave')}
            onclick={() => safely(leave)}
          >
            <Icon name="phone-off" size={19} />
            <span>{$t('call_leave')}</span>
          </button>
        {/if}
      {/if}
      {@render headerActions?.()}
    </div>
  </header>

  <div class="audio-host" bind:this={audioHost}></div>

  <main class="voice-stage" class:dm-stage={Boolean(callRef)}>
    {#if error}<p class="voice-error" role="alert">{error}</p>{/if}
    {#if videoDegraded}<p class="voice-permission-notice" role="status">
        Video quality reduced to keep this call usable.
      </p>{/if}
    {#if takeoverPrompt}
      <div class="takeover-prompt" role="alertdialog" aria-labelledby="voice-takeover-title">
        <span><Icon name="screen" size={28} /></span>
        <strong id="voice-takeover-title"
          >{$t('ui_voice_is_active_on_value0_9d7639ad', { value0: String(takeoverPrompt) })}</strong
        >
        <p>{$t('ui_moving_voice_here_will_disconnect_that_device_ff972cf1')}</p>
        <div class="takeover-actions">
          <button class="primary" disabled={view.connecting} onclick={() => join(true)}>
            {view.connecting ? $t('ui_moving_voice_05114666') : $t('ui_move_voice_here_a24a87c4')}
          </button>
          <button class="secondary" onclick={keepVoiceElsewhere}
            >{$t('ui_keep_it_there_2d0d45fb')}</button
          >
        </div>
      </div>
    {:else if recovering && !view.connected}
      <p role="status">Trying to restore your voice connection…</p>
    {:else if view.connected}
      {#if isStageChannel}
        <div class="stage-roster">
          {@render stageGroup('Speakers', stageSpeakers)}
          {@render stageGroup('Requested to speak', stageRequesting)}
          {@render stageGroup('Audience', stageAudience)}
          {#if !occupants.length}
            <div class="join-prompt">
              <strong>{$t('ui_no_one_else_is_here_yet_60949b4f')}</strong>
              <p>{$t('ui_stage_participants_will_appear_here_as_they_j_794f4437')}</p>
            </div>
          {/if}
        </div>
      {:else if videoDetached}
        <p>Video is open in its own window.</p>
      {:else if presenting && panel}
        {@render prioritySpeakers()}
        <SharedScreens
          {panel}
          {screens}
          {cameras}
          {cameraTile}
          listeningVolume={view.listeningVolume}
          setVolume={(identity, stream, value) => voice.setListeningVolume(identity, stream, value)}
          onError={(message) => (error = message)}
        />
      {:else if cameras.length > 0}
        <div class="video-grid">
          {@render prioritySpeakers()}
          {#each cameras as tile (tile.key)}
            {@render cameraTile(tile)}
          {/each}
        </div>
      {:else}
        <div class="participant-grid">
          {#each participantCards as participant (participant.key)}
            {@const microphone = participant.local ? view.microphone : participant.microphone}
            <article
              class:speaking={participant.speaking}
              class:priority-speaker={participant.priority}
              class:local={participant.local}
              class="participant-card"
            >
              {#if participant.priority}
                <span
                  class="priority-speaker-cue"
                  title={$t('ui_priority_speaker_415c3cdd')}
                  aria-label={$t('ui_priority_speaker_415c3cdd')}
                >
                  <Icon name="megaphone" size={17} />
                </span>
              {/if}
              <div class="participant-avatar" aria-hidden="true">
                {@render participantAvatar(participant.user, participant.name)}
              </div>
              <div class="participant-name">
                <strong>{participant.name}</strong>
                {#if participant.local}<span>{$t('ui_you_08b04193')}</span>{/if}
              </div>
              {#if !participant.local}
                <ListeningVolume
                  label="Voice volume"
                  value={view.listeningVolume(participant.identity)}
                  onChange={(value) => voice.setListeningVolume(participant.identity, false, value)}
                />
              {/if}
              <span
                class:muted={!microphone}
                class="participant-mic"
                title={microphone ? $t('ui_microphone_on_891fd461') : $t('ui_muted_2346f214')}
              >
                <Icon name={microphone ? 'microphone' : 'microphone-off'} size={17} />
              </span>
            </article>
          {/each}
        </div>
      {/if}
    {:else if isStageChannel && stageLoaded && !stageInstance}
      <div class="join-prompt">
        <span><Icon name="microphone" size={28} /></span>
        <strong>{$t('ui_this_stage_hasn_t_started_yet_dbe8f54e')}</strong>
        <p>
          {canManageStage
            ? $t('ui_start_the_stage_when_you_are_ready_to_bring_t_cf2db575')
            : $t('ui_check_back_when_a_moderator_starts_the_stage_2b2b7462')}
        </p>
        {#if canManageStage}
          <button class="primary" disabled={stageLoading} onclick={startStage}
            >{$t('ui_start_stage_dbd54230')}</button
          >
        {/if}
      </div>
    {:else if !canConnect}
      <div class="join-prompt permission-prompt">
        <span><Icon name="lock" size={26} /></span>
        <strong>{$t('ui_you_cannot_join_this_voice_channel_31a69281')}</strong>
        <p>{$t('ui_your_roles_do_not_include_the_connect_permiss_a9784a5e')}</p>
      </div>
    {:else}
      <div class="join-prompt">
        <span><Icon name="volume" size={28} /></span>
        <strong>{$t('ui_ready_when_you_are_34ef5704')}</strong>
        <p>{$t('ui_join_the_room_to_talk_with_everyone_already_h_921e49c0')}</p>
      </div>
    {/if}
  </main>

  {#if view.connected}
    {#if view.silentMicrophone}
      <div class="voice-permission-notice feedback-warning" role="status">
        <span>{$t('voice_silent_microphone')}</span>
        <button class="secondary" onclick={() => voice.dismissSilentMicrophone()}>
          {$t('ui_dismiss_48845bff')}
        </button>
      </div>
    {:else if view.possibleFeedback}
      <div class="voice-permission-notice feedback-warning" role="status">
        <span>{$t('voice_possible_feedback')}</span>
        <button class="secondary" disabled={mutingFeedback} onclick={muteFeedback}>
          {$t('ui_mute_microphone_2d1be690')}
        </button>
        <button class="secondary" onclick={() => voice.dismissFeedback()}>
          {$t('ui_dismiss_48845bff')}
        </button>
      </div>
    {/if}
    {#if isStageChannel && currentStageVoiceState}
      <div class="stage-self-actions" role="status">
        {#if currentStageVoiceState.suppressed && currentStageVoiceState.stage_invitation_id}
          {@const invitation = currentStageVoiceState.stage_invitation_id}
          <strong>{$t('stage_speaker_invitation')}</strong>
          <button
            class="primary"
            disabled={Boolean(stageVoiceBusy || pendingStageUpdate === currentStageVoiceState)}
            onclick={() =>
              void updateStageVoiceState(null, {
                stage_invitation_id: invitation,
                invitation_response: 'accept'
              })}>{$t('ui_accept_89713b9c')}</button
          >
          <button
            class="secondary"
            disabled={Boolean(stageVoiceBusy || pendingStageUpdate === currentStageVoiceState)}
            onclick={() =>
              void updateStageVoiceState(null, {
                stage_invitation_id: invitation,
                invitation_response: 'decline'
              })}>{$t('ui_decline_a2d285b3')}</button
          >
        {:else if currentStageVoiceState.suppressed}
          <button
            class="secondary"
            disabled={(!currentStageVoiceState.request_to_speak_timestamp && !canRequestToSpeak) ||
              Boolean(stageVoiceBusy || pendingStageUpdate === currentStageVoiceState)}
            title={!currentStageVoiceState.request_to_speak_timestamp && !canRequestToSpeak
              ? $t('ui_you_do_not_have_permission_to_request_to_spea_d4b85f0e')
              : undefined}
            onclick={toggleRequestToSpeak}
          >
            {currentStageVoiceState.request_to_speak_timestamp
              ? $t('ui_cancel_request_56196683')
              : $t('ui_request_to_speak_41418813')}
          </button>
        {:else}
          <button
            class="secondary"
            disabled={Boolean(stageVoiceBusy || pendingStageUpdate === currentStageVoiceState)}
            onclick={() => void updateStageVoiceState(null, { suppress: true })}
            >{$t('ui_move_to_audience_05b73155')}</button
          >
        {/if}
      </div>
    {/if}
    {#if !view.canSpeak || !view.canStream}
      <div class="voice-permission-notice" role="status">
        {#if isStageChannel && currentStageVoiceState?.suppressed}{$t(
            'ui_you_are_listening_from_the_audience_a_stage_m_90f9e777'
          )}{:else if !view.canSpeak && !view.canStream}{$t(
            'ui_you_can_listen_but_your_roles_do_not_allow_sp_91ed173b'
          )}{:else if !view.canSpeak}{$t(
            'ui_you_can_listen_and_share_video_but_your_roles_06e6350e'
          )}{:else}{$t('ui_you_can_speak_but_your_roles_do_not_allow_cam_92ace2ec')}{/if}
      </div>
    {/if}
    <footer class="voice-dock" aria-label={$t('ui_voice_controls_1ce5a1da')}>
      <button
        class:active={view.camera}
        class="control-button"
        disabled={view.cameraSwitching ||
          !view.canStream ||
          (!view.camera && !view.cameraAvailable)}
        aria-busy={view.cameraSwitching}
        aria-pressed={view.camera}
        aria-label={view.camera
          ? $t('ui_turn_camera_off_2050f56d')
          : $t('ui_turn_camera_on_95e9fb56')}
        title={view.cameraSwitching
          ? $t('ui_loading_ba3bbbe1')
          : !view.canStream
            ? $t('ui_you_do_not_have_permission_to_use_video_in_th_b3e90649')
            : !view.camera && !view.cameraAvailable
              ? 'No cameras available'
              : view.camera
                ? $t('ui_camera_off_ce3ef745')
                : $t('ui_camera_on_071a189a')}
        onclick={() => safely(() => voice.toggleCamera())}
      >
        <Icon
          name={view.cameraSwitching ? 'clock' : view.camera ? 'video' : 'video-off'}
          size={21}
        />
      </button>
      <button
        class:active={view.screen}
        class="control-button share-control"
        disabled={Boolean(view.screenPending) || (!view.screen && !view.canStream)}
        aria-pressed={view.screen}
        aria-label={view.screenPending
          ? shareStatus
          : view.screen
            ? $t('ui_stop_sharing_screen_f350f649')
            : $t('ui_share_screen_5a271ba7')}
        title={view.screenPending
          ? shareStatus
          : !view.canStream && !view.screen
            ? $t('ui_you_do_not_have_permission_to_share_your_scre_d1e5b2c9')
            : view.screen
              ? $t('ui_stop_sharing_b2c78147')
              : $t('ui_share_screen_5a271ba7')}
        onclick={() => {
          if (view.screen) void safely(() => voice.stopScreenShare());
          else screenShareOpen = true;
        }}
      >
        <Icon name="screen" size={21} />
      </button>
      {#if view.pushToTalkRequired}
        <button
          class:active={view.microphone}
          class:off={!view.microphone}
          class="control-button push-to-talk-button"
          disabled={!view.canSpeak || view.deafened}
          aria-pressed={view.microphone}
          aria-label={$t('ui_hold_to_talk_988091e6')}
          title={view.deafened
            ? $t('ui_undeafen_before_talking_50b7e9dc')
            : $t('ui_hold_to_talk_988091e6')}
          onpointerdown={pushToTalkPointerDown}
          onpointerup={pushToTalkPointerUp}
          onpointercancel={pushToTalkPointerUp}
          onkeydown={pushToTalkKeyDown}
          onkeyup={pushToTalkKeyUp}
        >
          <Icon name={view.microphone ? 'microphone' : 'microphone-off'} size={20} />
          <span>{$t('ui_hold_8e685d54')}</span>
        </button>
      {:else}
        <button
          class:off={!view.microphone}
          class="control-button"
          disabled={!view.canSpeak}
          aria-pressed={view.microphone}
          aria-label={view.microphone
            ? $t('ui_mute_microphone_2d1be690')
            : $t('ui_unmute_microphone_a22cb32b')}
          title={!view.canSpeak
            ? $t('ui_you_do_not_have_permission_to_speak_in_this_c_2feb0c86')
            : view.microphone
              ? $t('ui_mute_8dd6857b')
              : $t('ui_unmute_ce4ee4ef')}
          onclick={() => safely(() => voice.toggleMicrophone())}
        >
          <Icon name={view.microphone ? 'microphone' : 'microphone-off'} size={20} />
        </button>
      {/if}
      <button
        class:off={view.deafened}
        class="control-button"
        aria-pressed={view.deafened}
        aria-label={view.deafened ? $t('ui_undeafen_1e4529c6') : $t('ui_deafen_97081eb7')}
        title={view.deafened ? $t('ui_undeafen_1e4529c6') : $t('ui_deafen_97081eb7')}
        onclick={() => safely(() => voice.toggleDeafen())}
      >
        <Icon name={view.deafened ? 'headphones-off' : 'headphones'} size={20} />
      </button>
      {#if permittedToUseSoundboard}
        <div class="soundboard-control">
          <button
            class:active={soundboardOpen}
            class="control-button"
            disabled={!canPlaySoundboard}
            aria-expanded={soundboardOpen && canPlaySoundboard}
            aria-label={$t('ui_open_soundboard_bb20902b')}
            title={soundboardUnavailableReason ?? $t('ui_soundboard_07ff885c')}
            onclick={() => void toggleSoundboard()}
          >
            <Icon name="music" size={20} />
          </button>
          {#if soundboardOpen && canPlaySoundboard}
            <div class="soundboard-popover" aria-label={$t('ui_soundboard_sounds_ed5874c6')}>
              <strong>{$t('ui_soundboard_07ff885c')}</strong>
              {#if soundboardLoading}
                <span>{$t('ui_loading_sounds_034bcbe7')}</span>
              {:else if visibleSoundboardGroups.length}
                {#each visibleSoundboardGroups as group (group.key)}
                  <h4>{group.label}</h4>
                  {#each group.sounds as sound (entityRef(sound))}
                    <button
                      type="button"
                      disabled={Boolean(soundboardBusy)}
                      onclick={() => void sendSoundboardSound(sound)}
                    >
                      <span aria-hidden="true">{sound.emoji_name || '♫'}</span>
                      {sound.name}
                    </button>
                  {/each}
                {/each}
              {:else}
                <span>{$t('ui_no_soundboard_sounds_are_available_d1ffe02a')}</span>
              {/if}
            </div>
          {/if}
        </div>
      {/if}
      <span class="control-divider" aria-hidden="true"></span>
      <button
        class="control-button danger"
        aria-label={callRef
          ? $t('call_leave')
          : isStageChannel
            ? $t('ui_exit_quietly_407e6c8b')
            : $t('ui_leave_voice_ecb0fa25')}
        title={callRef
          ? $t('call_leave')
          : isStageChannel
            ? $t('ui_exit_quietly_407e6c8b')
            : $t('ui_leave_voice_ecb0fa25')}
        onclick={() => safely(leave)}
      >
        <Icon name="phone-off" size={21} />
      </button>
    </footer>
  {/if}
  <ScreenShareDialog bind:open={screenShareOpen} onShare={startScreenShare} />
</section>

<style>
  .rtc-region-choice {
    display: grid;
    gap: 0.3rem;
    font-size: 0.85rem;
  }
  .rtc-region-choice select {
    min-height: 2.5rem;
    max-width: 100%;
    padding: 0.5rem;
    border-radius: 0.4rem;
  }
  .voice-panel {
    display: grid;
    width: 100%;
    height: 100%;
    min-height: 0;
    grid-template-rows: auto minmax(0, 1fr) auto;
    gap: 0;
    overflow: hidden;
    background: var(--paper);
  }

  .soundboard-control {
    position: relative;
  }

  .soundboard-popover {
    position: absolute;
    right: 0;
    bottom: calc(100% + 0.65rem);
    z-index: 4;
    display: grid;
    width: min(19rem, calc(100vw - 2rem));
    max-height: 18rem;
    gap: 0.35rem;
    overflow-y: auto;
    border: 1px solid var(--line);
    border-radius: 11px;
    padding: 0.65rem;
    background: var(--paper-raised);
    box-shadow: var(--shadow-lg);
  }

  .soundboard-popover > strong,
  .soundboard-popover > span {
    padding: 0.3rem 0.4rem;
    font-size: 0.76rem;
  }

  .soundboard-popover > span {
    color: var(--text-muted);
  }

  .soundboard-popover > h4 {
    margin: 0.35rem 0.4rem 0.1rem;
    color: var(--text-muted);
    font-size: 0.68rem;
    letter-spacing: 0.04em;
    text-transform: uppercase;
  }

  .soundboard-popover > button {
    display: flex;
    align-items: center;
    gap: 0.55rem;
    border: 0;
    border-radius: 8px;
    padding: 0.5rem 0.6rem;
    color: var(--ink);
    background: transparent;
    text-align: left;
    cursor: pointer;
  }

  .soundboard-popover > button:hover:not(:disabled) {
    background: var(--surface-subtle);
  }

  .voice-permission-notice {
    border-top: 1px solid var(--line-soft);
    padding: 0.65rem 1rem;
    color: var(--text-muted);
    background: color-mix(in srgb, var(--surface-subtle) 82%, transparent);
    font-size: 0.78rem;
    text-align: center;
  }

  .feedback-warning {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: center;
    gap: 0.5rem;
    color: var(--text);
  }
  .feedback-warning button {
    min-height: 2.5rem;
  }

  .permission-prompt span {
    color: var(--text-muted);
  }

  .voice-heading {
    display: flex;
    flex-wrap: wrap;
    min-width: 0;
    align-items: center;
    justify-content: space-between;
    gap: 1rem;
    border-bottom: 1px solid var(--line);
    padding: 0.85rem clamp(1rem, 2.5vw, 1.6rem);
    background: color-mix(in srgb, var(--paper-raised) 42%, var(--paper));
  }

  .voice-status {
    display: flex;
    min-width: 0;
    align-items: center;
    gap: 0.7rem;
  }

  .voice-heading.sharing {
    border-bottom-color: var(--pine);
    background: var(--pine-soft);
    row-gap: 0.5rem;
  }

  .sharing .share-icon {
    display: grid;
    width: 2.4rem;
    height: 2.4rem;
    flex: 0 0 auto;
    place-items: center;
    border-radius: 9px;
    color: var(--on-pine);
    background: var(--pine);
  }

  .sharing .voice-status strong {
    color: var(--ink);
    font-size: 1rem;
    white-space: normal;
  }

  .stop-sharing {
    min-height: 2.5rem;
    border: 1px solid var(--pine);
    border-radius: 9px;
    padding: 0.45rem 0.8rem;
    color: var(--on-pine);
    background: var(--pine);
    font: inherit;
    font-size: 0.82rem;
    font-weight: 700;
    cursor: pointer;
  }

  .stop-sharing:hover:not(:disabled) {
    filter: brightness(1.08);
  }

  .voice-heading-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.45rem;
  }

  .voice-heading-actions .secondary:hover {
    background: var(--paper-raised);
  }

  .voice-heading-actions button:focus-visible {
    outline: 2px solid var(--maple);
    outline-offset: 2px;
  }

  .voice-heading-actions .danger {
    border: 1px solid color-mix(in srgb, var(--danger) 45%, var(--line));
    border-radius: 9px;
    padding: 0.52rem 0.78rem;
    color: var(--danger);
    background: transparent;
    font: inherit;
    font-size: 0.74rem;
    font-weight: var(--weight-bold);
    cursor: pointer;
  }

  .voice-heading-actions button:disabled {
    opacity: 0.55;
    cursor: not-allowed;
  }

  .voice-status > div {
    display: grid;
    min-width: 0;
    gap: 0.12rem;
  }

  .voice-status strong,
  .voice-status span {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .voice-status strong {
    font-size: 0.88rem;
  }

  .voice-status span {
    color: var(--ink-soft);
    font-size: 0.72rem;
  }

  .status-dot {
    width: 0.62rem;
    height: 0.62rem;
    flex: 0 0 auto;
    border-radius: 999px;
    background: var(--text-muted);
    box-shadow: 0 0 0 4px color-mix(in srgb, var(--text-muted) 12%, transparent);
  }

  .status-dot.connected {
    background: var(--pine);
    box-shadow: 0 0 0 4px color-mix(in srgb, var(--pine) 14%, transparent);
  }

  .primary {
    border: 1px solid var(--line);
    border-radius: 9px;
    padding: 0.52rem 0.78rem;
    background: var(--maple);
    color: var(--on-accent);
    border-color: var(--maple);
    font-size: 0.74rem;
    font-weight: var(--weight-bold);
    cursor: pointer;
    transition: filter 140ms ease;
  }

  .primary:hover:not(:disabled) {
    filter: brightness(1.08);
  }

  button:disabled {
    cursor: not-allowed;
    opacity: 0.45;
  }

  .voice-error {
    position: absolute;
    top: 1rem;
    left: 50%;
    z-index: 2;
    width: min(32rem, calc(100% - 2rem));
    transform: translateX(-50%);
    margin: 0;
    border: 1px solid color-mix(in srgb, var(--danger) 40%, var(--line));
    border-radius: 11px;
    padding: 0.65rem 0.8rem;
    color: var(--danger);
    background: color-mix(in srgb, var(--danger) 12%, var(--paper));
    font-size: 0.8rem;
  }

  .audio-host {
    display: none;
  }

  .voice-stage {
    position: relative;
    display: grid;
    min-height: 0;
    place-items: center;
    overflow: auto;
    padding: clamp(1rem, 3vw, 2.5rem);
    background:
      radial-gradient(
        circle at 50% 42%,
        color-mix(in srgb, var(--maple) 5%, transparent),
        transparent 32rem
      ),
      var(--paper);
  }

  .voice-stage:has(.video-grid) {
    container-type: size;
  }

  .video-grid .video-tile {
    min-height: min(210px, 100cqh);
    max-height: 100cqh;
  }

  .video-grid {
    display: grid;
    width: min(100%, 76rem);
    min-height: 0;
    grid-template-columns: repeat(auto-fit, minmax(min(280px, 100%), 1fr));
    gap: 0.8rem;
  }

  .priority-speaker-roster {
    display: flex;
    grid-column: 1 / -1;
    align-items: center;
    gap: 0.5rem;
    border: 1px solid color-mix(in srgb, var(--maple) 50%, var(--line));
    border-radius: 10px;
    padding: 0.55rem 0.75rem;
    color: var(--ink);
    background: color-mix(in srgb, var(--maple) 12%, var(--paper-raised));
    font-size: 0.76rem;
    font-weight: 700;
  }

  .video-tile {
    position: relative;
    min-height: 210px;
    overflow: hidden;
    border: 1px solid var(--line);
    border-radius: 14px;
    background: #121211;
    box-shadow: 0 12px 30px rgb(0 0 0 / 14%);
  }

  .video-tile.priority-speaker {
    border-color: var(--maple);
    box-shadow: 0 0 0 2px color-mix(in srgb, var(--maple) 55%, transparent);
  }

  .video-host {
    width: 100%;
    height: 100%;
  }

  .video-host :global(video) {
    display: block;
    width: 100%;
    height: 100%;
    object-fit: cover;
  }

  .video-host :global(canvas) {
    display: block;
    width: 100%;
    height: 100%;
    object-fit: cover;
  }

  .video-tile-name {
    position: absolute;
    left: 0.7rem;
    bottom: 0.7rem;
    padding: 0.25rem 0.5rem;
    border-radius: 999px;
    background: rgb(0 0 0 / 72%);
    color: white;
    font-size: 0.72rem;
    font-weight: var(--weight-semibold);
    backdrop-filter: blur(8px);
  }

  .camera-flip-button {
    position: absolute;
    top: 0.55rem;
    right: 0.55rem;
    z-index: 2;
    display: grid;
    place-items: center;
    width: 2.25rem;
    height: 2.25rem;
    min-width: 0;
    border: 0;
    border-radius: 999px;
    padding: 0;
    background: rgb(0 0 0 / 72%);
    color: white;
    cursor: pointer;
    backdrop-filter: blur(8px);
    transition:
      background 120ms ease,
      opacity 120ms ease;
  }

  .camera-flip-button:hover:not(:disabled) {
    background: rgb(24 25 29 / 90%);
  }

  .camera-flip-button:focus-visible {
    outline: 2px solid white;
    outline-offset: 2px;
  }

  .camera-flip-button:disabled {
    opacity: 0.55;
    cursor: wait;
  }

  .participant-grid {
    display: grid;
    width: min(100%, 64rem);
    grid-template-columns: repeat(auto-fit, minmax(min(230px, 100%), 280px));
    justify-content: center;
    gap: 0.8rem;
  }

  .stage-roster {
    display: grid;
    width: min(100%, 58rem);
    gap: 1.25rem;
    align-self: start;
  }

  .stage-participant-group {
    display: grid;
    gap: 0.55rem;
  }

  .stage-participant-group h3 {
    margin: 0;
    color: var(--ink-soft);
    font-size: 0.72rem;
    letter-spacing: 0.04em;
    text-transform: uppercase;
  }

  .stage-participant-list {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(240px, 100%), 1fr));
    gap: 0.55rem;
  }

  .stage-participant {
    display: grid;
    grid-template-columns: auto minmax(0, 1fr) auto;
    align-items: center;
    gap: 0.65rem;
    border: 1px solid var(--line);
    border-radius: 12px;
    padding: 0.65rem;
    background: color-mix(in srgb, var(--paper-raised) 72%, var(--paper));
  }

  .voice-avatar {
    width: 100%;
    height: 100%;
    border-radius: 50%;
    object-fit: cover;
  }

  .voice-avatar:not([hidden]) + span {
    display: none;
  }

  .stage-participant-avatar {
    display: grid;
    width: 2.25rem;
    height: 2.25rem;
    place-items: center;
    border-radius: 50%;
    color: var(--on-accent);
    background: var(--maple);
    font-weight: 800;
  }

  .stage-participant > div {
    display: grid;
    min-width: 0;
    gap: 0.1rem;
  }

  .stage-participant strong {
    overflow: hidden;
    font-size: 0.78rem;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .stage-participant small {
    color: var(--ink-soft);
    font-size: 0.65rem;
  }

  .stage-self-actions strong {
    flex-basis: 100%;
    text-align: center;
  }

  .stage-self-actions button {
    min-height: 44px;
  }

  .stage-self-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.6rem;
    justify-content: center;
    border-top: 1px solid var(--line-soft);
    padding: 0.6rem 1rem;
    background: color-mix(in srgb, var(--surface-subtle) 82%, transparent);
  }

  .participant-card {
    position: relative;
    display: grid;
    min-height: 210px;
    grid-template-columns: minmax(0, 1fr);
    place-items: center;
    align-content: center;
    gap: 0.85rem;
    overflow: hidden;
    border: 1px solid var(--line);
    border-radius: 14px;
    padding: 1.25rem;
    background: color-mix(in srgb, var(--paper-raised) 72%, var(--paper));
    box-shadow: 0 8px 22px rgb(0 0 0 / 10%);
    transition:
      border-color 120ms ease,
      box-shadow 120ms ease;
  }

  .voice-stage.dm-stage {
    container-type: size;
    padding-block: 0.5rem;
  }

  .dm-stage .participant-card {
    min-height: min(210px, 100cqh);
  }

  .participant-card:not(.local),
  .dm-stage .participant-card {
    gap: 0.4rem;
    padding: 0.4rem 0.65rem;
  }

  .dm-stage .participant-avatar {
    width: clamp(2.5rem, 38cqh, 5.25rem);
    height: auto;
    aspect-ratio: 1;
  }

  @container (max-height: 6rem) {
    .dm-stage .participant-card.local {
      grid-template-columns: auto minmax(0, auto);
      justify-content: center;
      padding-inline: 2.75rem;
    }
  }

  .participant-card.speaking {
    border-color: var(--pine);
    box-shadow: 0 0 0 2px color-mix(in srgb, var(--pine) 50%, transparent);
  }

  .participant-card.priority-speaker {
    border-color: var(--maple);
    box-shadow: 0 0 0 2px color-mix(in srgb, var(--maple) 55%, transparent);
  }

  .priority-speaker-cue {
    position: absolute;
    top: 0.8rem;
    right: 0.8rem;
    display: grid;
    width: 2rem;
    height: 2rem;
    place-items: center;
    border-radius: 999px;
    color: var(--on-accent);
    background: var(--maple);
    box-shadow: 0 4px 12px rgb(0 0 0 / 18%);
  }

  .participant-avatar {
    display: grid;
    width: clamp(4rem, 7vw, 5.25rem);
    height: clamp(4rem, 7vw, 5.25rem);
    place-items: center;
    border-radius: 50%;
    color: var(--on-accent);
    background: linear-gradient(
      145deg,
      var(--maple),
      color-mix(in srgb, var(--maple) 62%, #5f426f)
    );
    font-size: 1.65rem;
    font-weight: 800;
    box-shadow: inset 0 0 0 1px rgb(255 255 255 / 13%);
  }

  .participant-name {
    display: flex;
    max-width: 100%;
    align-items: center;
    gap: 0.4rem;
  }

  .participant-name strong {
    overflow: hidden;
    font-size: 0.86rem;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .participant-name span {
    border-radius: 999px;
    padding: 0.15rem 0.38rem;
    color: var(--ink-soft);
    background: var(--paper);
    font-size: 0.6rem;
    font-weight: 700;
  }

  .participant-mic {
    position: absolute;
    inset: 0.5rem auto auto 0.5rem;
    display: grid;
    width: 1.85rem;
    height: 1.85rem;
    place-items: center;
    border: 1px solid var(--line);
    border-radius: 50%;
    color: var(--pine);
    background: var(--paper);
  }

  .participant-mic.muted {
    color: var(--danger);
  }

  .join-prompt {
    display: grid;
    max-width: 26rem;
    place-items: center;
    gap: 0.55rem;
    text-align: center;
  }

  .takeover-prompt {
    display: grid;
    width: min(100%, 30rem);
    place-items: center;
    gap: 0.7rem;
    border: 1px solid color-mix(in srgb, var(--maple) 45%, var(--line));
    border-radius: 14px;
    padding: 1.4rem;
    background: var(--paper-raised);
    text-align: center;
    box-shadow: 0 14px 34px rgb(0 0 0 / 16%);
  }

  .takeover-prompt > span {
    color: var(--maple);
  }

  .takeover-prompt p {
    margin: 0;
    color: var(--ink-soft);
    font-size: 0.8rem;
  }

  .takeover-actions {
    display: flex;
    flex-wrap: wrap;
    justify-content: center;
    gap: 0.6rem;
    margin-top: 0.35rem;
  }

  .secondary {
    border: 1px solid var(--line);
    border-radius: 9px;
    padding: 0.52rem 0.78rem;
    color: var(--ink);
    background: var(--paper);
    font-size: 0.74rem;
    font-weight: 700;
    cursor: pointer;
  }

  .voice-panel.dm-takeover {
    container: dm-handoff / size;
  }

  @container dm-handoff (max-height: 17rem) {
    .voice-heading {
      display: none;
    }

    .voice-stage.dm-stage {
      grid-row: 1 / -1;
      padding: 0.5rem;
    }

    .takeover-prompt {
      gap: 0.375rem;
      padding: 0.625rem;
    }

    .takeover-prompt > span {
      display: none;
    }

    .takeover-actions {
      flex-wrap: wrap;
      justify-content: center;
      margin: 0;
    }

    .takeover-actions button {
      min-height: 2.5rem;
    }
  }

  .join-prompt > span {
    display: grid;
    width: 4rem;
    height: 4rem;
    place-items: center;
    margin-bottom: 0.25rem;
    border-radius: 50%;
    color: var(--maple);
    background: color-mix(in srgb, var(--maple) 12%, var(--paper-raised));
  }

  .join-prompt strong {
    font-size: 1rem;
  }

  .join-prompt p {
    margin: 0;
    color: var(--ink-soft);
    font-size: 0.78rem;
  }

  .voice-dock {
    display: flex;
    align-items: center;
    justify-self: center;
    gap: 0.4rem;
    width: fit-content;
    max-width: 100%;
    margin: 0 auto 1.15rem;
    border: 1px solid var(--line);
    border-radius: 999px;
    padding: 0.4rem;
    background: color-mix(in srgb, var(--paper-raised) 94%, transparent);
    box-shadow: 0 10px 26px rgb(0 0 0 / 16%);
    backdrop-filter: blur(14px);
  }

  .control-button {
    display: grid;
    width: 2.85rem;
    height: 2.85rem;
    flex: 0 0 auto;
    place-items: center;
    border: 0;
    border-radius: 50%;
    padding: 0;
    color: var(--ink);
    background: color-mix(in srgb, var(--ink) 8%, transparent);
    cursor: pointer;
    transition:
      background-color 120ms ease,
      color 120ms ease,
      transform 120ms ease;
  }

  .control-button:not(.active):hover:not(:disabled) {
    background: color-mix(in srgb, var(--ink) 14%, transparent);
    transform: translateY(-1px);
  }

  .control-button.active {
    color: var(--on-accent);
    background: var(--maple);
  }

  .push-to-talk-button {
    width: auto;
    gap: 0.35rem;
    padding-inline: 0.7rem;
    touch-action: none;
    user-select: none;
  }

  .push-to-talk-button span {
    font-size: 0.72rem;
    font-weight: var(--weight-bold);
  }

  .control-button.off,
  .control-button.danger {
    color: white;
    background: var(--danger);
  }

  .control-button.danger:hover:not(:disabled),
  .control-button.off:hover:not(:disabled) {
    background: color-mix(in srgb, var(--danger) 82%, black);
  }

  .control-divider {
    width: 1px;
    height: 1.7rem;
    margin-inline: 0.12rem;
    background: var(--line);
  }

  @media (max-width: 720px) {
    .voice-heading {
      padding-inline: 0.85rem;
    }

    .voice-panel:not(.presenting) .voice-status > div > span {
      white-space: normal;
      overflow-wrap: anywhere;
    }

    .voice-panel:not(.presenting) .voice-heading-actions button {
      min-height: 44px;
    }

    .sharing .voice-status > div > span {
      max-width: none;
    }

    .voice-stage {
      padding: 0.85rem;
    }

    .participant-grid {
      grid-template-columns: repeat(auto-fit, minmax(min(150px, 100%), 1fr));
    }

    .participant-card {
      min-height: 12rem;
    }

    .voice-dock {
      margin-bottom: 0.75rem;
    }
  }

  .voice-panel.presenting {
    position: relative;
    isolation: isolate;
    container-type: inline-size;
    grid-template-rows: minmax(0, 1fr) auto;
    background: #08090b;
  }
  .voice-panel.presenting:global([data-window-fullscreen]),
  .voice-panel.presenting:fullscreen {
    position: fixed;
    inset: 0;
    z-index: 999;
    width: 100%;
    height: 100%;
    max-width: none;
    max-height: none;
    border: 0;
    padding: 0;
    margin: 0;
  }
  .presenting .voice-stage {
    display: block;
    padding: 0;
    overflow: hidden;
    background: #08090b;
  }
  .presenting .voice-stage > .voice-error,
  .presenting .voice-stage > .voice-permission-notice {
    position: absolute;
    z-index: 4;
    top: 50%;
    left: 50%;
    transform: translate(-50%, -50%);
  }
  .presenting .voice-heading {
    position: absolute;
    z-index: 2;
    inset: 0 0 auto;
    gap: 0.5rem;
    border: 0;
    padding: 0.6rem 0.85rem 1.2rem;
    color: white;
    background: linear-gradient(to bottom, rgb(0 0 0 / 85%), transparent);
    pointer-events: none;
  }
  .presenting .priority-speaker-roster {
    position: absolute;
    z-index: 1;
    top: 3.75rem;
    left: 0.7rem;
    max-width: calc(100% - 1.4rem);
  }
  .presenting .window-action,
  .presenting .voice-dock,
  .presenting .voice-heading-actions :global(.end-call) {
    border-color: rgb(255 255 255 / 16%);
    background: rgb(24 25 29 / 94%);
    color: #fff;
  }
  .voice-heading-actions :global(.end-call > svg) {
    display: none;
  }
  .presenting .voice-heading-actions :global(.end-call) {
    color: #ffb1ae;
  }
  .presenting .window-action:hover,
  .presenting .voice-heading-actions :global(.end-call:hover) {
    background: #35373c;
  }
  .presenting .voice-dock .control-button:not(.active, .off, .danger) {
    color: white;
    background: #35373c;
  }
  .presenting .voice-dock .control-button:not(.active, .off, .danger):hover:not(:disabled) {
    background: #45484f;
  }
  .presenting .share-control.active {
    color: white;
    background: var(--pine);
  }
  .presenting .voice-status strong {
    color: white;
  }
  .presenting .voice-status > div > span {
    color: #dedee2;
  }
  .presenting .voice-heading-actions {
    pointer-events: auto;
  }
  .presenting .window-action {
    display: grid;
    place-items: center;
    width: 2.5rem;
    min-height: 2.5rem;
    padding: 0;
  }
  .presenting .voice-dock {
    position: absolute;
    z-index: 2;
    bottom: 0;
    margin: 0 0 0.55rem;
  }
  .presenting.idle:not(:has(:focus-visible, :global(.audio-menu > button[aria-expanded='true'])))
    :is(
      .voice-heading,
      .voice-dock,
      :global(.share-overlay),
      :global(.camera-strip .video-tile-name),
      :global(.camera-strip .audio-menu)
    ) {
    opacity: 0;
    pointer-events: none;
  }
  .presenting.idle:not(:has(:focus-visible, :global(.audio-menu > button[aria-expanded='true'])))
    :is(.voice-heading-actions, :global(.screen-tools)) {
    pointer-events: none;
  }
  @container (max-width: 42rem) {
    .presenting .voice-heading {
      padding: 0.4rem 0.5rem 0.7rem;
    }
    .presenting .voice-status {
      gap: 0.4rem;
    }
    .presenting .voice-status > div > span {
      display: none;
    }
    .presenting .voice-heading-actions {
      gap: 0.25rem;
    }
    .presenting .sharing .share-icon {
      width: 1.85rem;
      height: 1.85rem;
    }
    .presenting .voice-heading .stop-sharing {
      display: none;
    }
  }

  @container (max-width: 38rem) {
    .presenting.multiple-screens:not(:fullscreen, :global([data-window-fullscreen])) .voice-stage {
      margin-bottom: 3.9rem;
    }
    .presenting.multiple-screens .voice-heading {
      flex-wrap: nowrap;
    }
    .presenting.multiple-screens .voice-status {
      flex: 1;
    }
    .presenting .voice-heading-actions :global(.end-call) {
      display: grid;
      place-items: center;
      width: 2.5rem;
      min-height: 2.5rem;
      padding: 0;
      border-radius: 9px;
      color: white;
      background: var(--danger);
    }
    .presenting .voice-heading-actions :global(.end-call > svg) {
      display: block;
    }
    .presenting .voice-heading-actions :global(.end-call > span) {
      display: none;
    }
    .presenting.multiple-screens .voice-heading-actions {
      flex-wrap: nowrap;
    }
  }
  @media (prefers-reduced-motion: reduce) {
    .primary,
    .participant-card,
    .control-button {
      transition: none;
    }
  }
</style>
