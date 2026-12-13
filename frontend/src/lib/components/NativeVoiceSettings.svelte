<script lang="ts">
  import Toast from '$lib/components/Toast.svelte';
  import ShortcutRecorder from './ShortcutRecorder.svelte';
  import { t } from '$lib/ui/locale';

  import { userErrorMessage } from '$lib/api/client';
  import { loadMediaQuality, saveMediaQuality } from '$lib/voice/quality';
  import Icon from '$lib/components/Icon.svelte';
  import NativeDevicePicker from '$lib/components/NativeDevicePicker.svelte';
  import {
    isNativeDesktop,
    nativeInvoke,
    type NativeDevices,
    type NativePreferences,
    type NativeVoiceStatus
  } from '$lib/platform/native';
  import { onMount } from 'svelte';

  let { disabled = false }: { disabled?: boolean } = $props();
  let devices = $state<NativeDevices>({ inputs: [], outputs: [], cameras: [], screens: [] });
  let preferences = $state<NativePreferences | null>(null);
  let loading = $state(true);
  let saving = $state(false);
  let savedPreferences = $state('');
  const dirty = $derived(preferences !== null && JSON.stringify(preferences) !== savedPreferences);
  let notice = $state('');
  let error = $state('');
  let hotkeyStatus = $state('');
  let inputLevel = $state(0);
  let testingInput = $state(false);
  let changingInputTest = $state(false);
  let disposed = false;
  let testingOutput = $state(false);
  let devicesUpdatedAt = $state<Date | null>(null);
  let deviceSignature = '';

  function signature(available: NativeDevices): string {
    return JSON.stringify({
      inputs: available.inputs.map(({ id, label, is_default }) => [id, label, is_default]),
      outputs: available.outputs.map(({ id, label, is_default }) => [id, label, is_default]),
      cameras: available.cameras.map(({ id, label, aliases }) => [id, label, aliases]),
      screens: available.screens.map(({ id, label }) => [id, label])
    });
  }

  async function loadDevices(silent = false) {
    if (!silent) error = '';
    try {
      const available = await nativeInvoke<NativeDevices>('native_audio_devices');
      const nextSignature = signature(available);
      if (nextSignature !== deviceSignature) {
        devices = available;
        deviceSignature = nextSignature;
      }
      devicesUpdatedAt = new Date();
      if (error === 'Could not enumerate this computer’s media devices.') error = '';
    } catch (caught) {
      if (!silent) {
        error = userErrorMessage(
          caught,
          $t('ui_could_not_list_this_computer_s_media_devices__6f982224')
        );
      }
    }
  }

  async function testInput() {
    if (changingInputTest) return;
    changingInputTest = true;
    error = '';
    notice = '';
    try {
      if (testingInput) {
        await nativeInvoke('native_stop_input_test');
        testingInput = false;
        inputLevel = 0;
      } else {
        await nativeInvoke('native_test_input', {
          deviceId: preferences?.input_device?.id ?? null
        });
        if (disposed) {
          await nativeInvoke('native_stop_input_test');
        } else {
          testingInput = true;
        }
      }
    } catch (caught) {
      error = userErrorMessage(
        caught,
        $t('ui_could_not_open_the_selected_microphone_it_may_f44c7506')
      );
    } finally {
      changingInputTest = false;
    }
  }

  async function testOutput() {
    if (testingOutput) return;
    testingOutput = true;
    error = '';
    notice = '';
    try {
      await nativeInvoke('native_test_output', {
        deviceId: preferences?.output_device?.id ?? null
      });
      notice = $t('ui_played_a_test_tone_through_the_selected_outpu_385288ad');
    } catch (caught) {
      error = userErrorMessage(
        caught,
        $t('ui_could_not_open_the_selected_output_device_che_e50f00fb')
      );
    } finally {
      testingOutput = false;
    }
  }

  onMount(() => {
    if (!isNativeDesktop()) return;
    void Promise.all([
      nativeInvoke<NativeDevices>('native_audio_devices'),
      nativeInvoke<NativePreferences>('native_preferences_get'),
      nativeInvoke<string>('native_hotkey_status')
    ])
      .then(([available, loaded, shortcutStatus]) => {
        devices = available;
        deviceSignature = signature(available);
        devicesUpdatedAt = new Date();
        preferences = loaded;
        savedPreferences = JSON.stringify(loaded);
        hotkeyStatus = shortcutStatus;
      })
      .catch(
        (caught) =>
          (error = userErrorMessage(
            caught,
            $t('ui_could_not_list_this_computer_s_media_devices__6f982224')
          ))
      )
      .finally(() => (loading = false));
    const meter = setInterval(() => {
      void nativeInvoke<NativeVoiceStatus>('native_voice_status')
        .then((status) => (inputLevel = status.input_level ?? 0))
        .catch(() => undefined);
    }, 120);
    const deviceWatcher = setInterval(() => void loadDevices(true), 4000);
    const rescanOnFocus = () => void loadDevices(true);
    const rescanWhenVisible = () => {
      if (document.visibilityState === 'visible') void loadDevices(true);
    };
    window.addEventListener('focus', rescanOnFocus);
    document.addEventListener('visibilitychange', rescanWhenVisible);
    return () => {
      disposed = true;
      void nativeInvoke('native_stop_input_test').catch(() => undefined);
      clearInterval(meter);
      clearInterval(deviceWatcher);
      window.removeEventListener('focus', rescanOnFocus);
      document.removeEventListener('visibilitychange', rescanWhenVisible);
    };
  });

  function devicePreference(id: string, list: { id: string; label: string }[]) {
    if (!id) return null;
    const device = list.find((candidate) => candidate.id === id);
    return device ? { id: device.id, label: device.label } : null;
  }

  export function hasChanges() {
    return dirty;
  }

  export function discard() {
    if (saving || !dirty) return;
    preferences = JSON.parse(savedPreferences);
    error = '';
  }

  export async function save() {
    if (!preferences || saving || !dirty) return '';
    saving = true;
    notice = '';
    error = '';
    try {
      const submitted = $state.snapshot(preferences);
      await nativeInvoke('native_preferences_set', { preferences: submitted });
      savedPreferences = JSON.stringify(submitted);
      // The share picker must not send an old audio quality and restart the room.
      saveMediaQuality({
        ...loadMediaQuality(),
        audioQuality: submitted.audio_quality,
        screenProfile: submitted.screen_share_profile
      });
      hotkeyStatus = await nativeInvoke<string>('native_hotkey_status').catch(() => hotkeyStatus);
      return '';
    } catch (caught) {
      return userErrorMessage(
        caught,
        $t('ui_could_not_save_native_voice_settings_try_agai_4aa37dbb')
      );
    } finally {
      saving = false;
    }
  }
</script>

<Toast message={notice} onDismiss={() => (notice = '')} />

{#if isNativeDesktop()}
  <section id="voice-devices" class="settings-section">
    <div class="settings-section-heading">
      <span class="section-icon"><Icon name="volume" /></span>
      <div>
        <h2>{$t('ui_voice_devices_48691508')}</h2>
        <p>{$t('voice_settings_apply')}</p>
      </div>
    </div>
    {#if loading}
      <div class="settings-card"><p>{$t('ui_looking_for_media_devices_f466425d')}</p></div>
    {:else if preferences}
      <fieldset class="settings-card settings-form" disabled={saving || disabled}>
        <div class="native-device-toolbar">
          <div>
            <strong
              ><span class="native-live-dot"></span>{$t(
                'ui_devices_update_automatically_12cc3ba8'
              )}</strong
            >
            <p>{$t('ui_kaede_watches_for_devices_being_connected_or__8cf01103')}</p>
          </div>
          {#if devicesUpdatedAt}<small
              >{$t('ui_last_checked_value0_331f2cb8', {
                value0: String(
                  devicesUpdatedAt.toLocaleTimeString([], {
                    hour: '2-digit',
                    minute: '2-digit'
                  })
                )
              })}</small
            >{/if}
        </div>
        <div class="native-device-grid">
          <NativeDevicePicker
            label={$t('ui_input_device_42b6a9e8')}
            description={$t('ui_microphone_used_for_voice_and_calls_8bd190b9')}
            icon="microphone"
            selectedId={preferences.input_device?.id ?? ''}
            options={devices.inputs}
            onSelect={(id) => (preferences!.input_device = devicePreference(id, devices.inputs))}
          />
          <NativeDevicePicker
            label={$t('ui_output_device_b2fad20f')}
            description={$t('ui_speakers_or_headphones_used_for_call_audio_b54bd7d3')}
            icon="volume"
            selectedId={preferences.output_device?.id ?? ''}
            options={devices.outputs}
            onSelect={(id) => (preferences!.output_device = devicePreference(id, devices.outputs))}
          />
          <NativeDevicePicker
            label={$t('ui_camera_03494b0d')}
            description={$t('ui_video_source_used_when_your_camera_is_enabled_90462417')}
            icon="video"
            selectedId={preferences.camera_device?.id ?? ''}
            options={devices.cameras}
            emptyMessage="No cameras found. Connect a camera or check that your virtual camera is installed."
            onSelect={(id) => (preferences!.camera_device = devicePreference(id, devices.cameras))}
          />
          <NativeDevicePicker
            label={$t('ui_screen_or_window_34a4df8a')}
            description={$t('ui_preferred_source_for_screen_sharing_31e49e29')}
            icon="screen"
            selectedId={preferences.screen_source?.id ?? ''}
            defaultLabel="Ask when sharing"
            options={devices.screens}
            onSelect={(id) => (preferences!.screen_source = devicePreference(id, devices.screens))}
          />
        </div>
        <div class="native-device-grid native-quality-grid">
          <label class="form-field">
            <span>{$t('ui_outgoing_audio_quality_c8cb11c2')}</span>
            <small>{$t('ui_sets_the_maximum_opus_bitrate_network_conditi_8557a159')}</small>
            <select bind:value={preferences.audio_quality}>
              <option value="data_saver">{$t('ui_data_saver_24_kbps_5d1d7d97')}</option>
              <option value="standard">{$t('ui_standard_48_kbps_0d132cbe')}</option>
              <option value="high">{$t('ui_high_96_kbps_757036d5')}</option>
              <option value="studio">{$t('ui_studio_128_kbps_11fb3fa3')}</option>
            </select>
          </label>
          <label class="form-field">
            <span>{$t('ui_default_screen_share_quality_ab2b758d')}</span>
            <small>{$t('ui_you_can_change_this_again_before_each_share_07cf89c9')}</small>
            <select bind:value={preferences.screen_share_profile}>
              <option value="data_saver">{$t('ui_720p_15_fps_cc7985b4')}</option>
              <option value="smooth">{$t('ui_720p_30_fps_b1baa0ae')}</option>
              <option value="sharp">{$t('ui_1080p_30_fps_e352ff7c')}</option>
              <option value="source">{$t('ui_source_30_fps_36ae2494')}</option>
            </select>
          </label>
        </div>
        <div class="native-input-test">
          <label class="form-field native-input-meter">
            <span>{$t('ui_input_level_17b694d7')}</span>
            <small>Shown while testing your microphone or connected to voice.</small>
            <meter min="0" max="1" value={inputLevel}></meter>
          </label>
          <div class="native-device-actions">
            <button
              class="secondary-button"
              type="button"
              disabled={changingInputTest}
              aria-pressed={testingInput}
              onclick={() => void testInput()}
            >
              {changingInputTest
                ? 'Please wait…'
                : testingInput
                  ? 'Stop testing'
                  : $t('ui_test_microphone_4875bbe1')}
            </button>
            <button
              class="secondary-button"
              type="button"
              disabled={testingOutput}
              onclick={() => void testOutput()}
            >
              {testingOutput ? $t('ui_playing_a9fcbd2b') : $t('ui_test_output_e6e383e6')}
            </button>
          </div>
        </div>
        <fieldset class="native-input-mode">
          <legend>{$t('ui_input_mode_3fa818f2')}</legend>
          <label
            ><input type="radio" bind:group={preferences.input_mode} value="voice_activity" />
            {$t('ui_voice_activity_5a16bda1')}</label
          >
          <label
            ><input type="radio" bind:group={preferences.input_mode} value="push_to_talk" />
            {$t('ui_push_to_talk_03fc694c')}</label
          >
        </fieldset>
        {#if preferences.input_mode === 'voice_activity'}
          <label class="form-field">
            <span>{$t('ui_voice_activity_sensitivity_053e149f')}</span>
            <small>{$t('ui_higher_values_ignore_more_background_noise_40a2b263')}</small>
            <input
              type="range"
              min="0.003"
              max="0.15"
              step="0.001"
              bind:value={preferences.vad_threshold}
            />
          </label>
        {:else}
          <div class="form-field">
            <ShortcutRecorder
              label={$t('ui_push_to_talk_shortcut_ea17fe61')}
              bind:value={preferences.push_to_talk_hotkey}
              disabled={saving}
            />
            <small>{$t('ui_global_shortcuts_use_x11_so_push_to_talk_may__da251afa')}</small>
          </div>
          <div class="form-field">
            <ShortcutRecorder
              label={$t('ui_priority_push_to_talk_shortcut_25230d9b')}
              bind:value={preferences.priority_push_to_talk_hotkey}
              disabled={saving}
            />
            <small>{$t('ui_available_while_using_push_to_talk_when_your__5cbdb3ca')}</small>
            <small>{hotkeyStatus}</small>
          </div>
        {/if}
        <fieldset class="native-device-grid">
          <legend>Global shortcuts</legend>
          <ShortcutRecorder
            label="Toggle mute"
            bind:value={preferences.toggle_mute_hotkey}
            disabled={saving}
          />
          <ShortcutRecorder
            label="Toggle deafen"
            bind:value={preferences.toggle_deafen_hotkey}
            disabled={saving}
          />
          <small
            >Works while another app is focused. Clear a shortcut to disable it. Some Wayland
            desktops restrict global shortcuts.</small
          >
        </fieldset>
        <div class="native-device-grid native-processing">
          <label class="form-field">
            <span>{$t('ui_noise_suppression_a5c124c1')}</span>
            <select bind:value={preferences.noise_suppression}>
              <option value="off">{$t('ui_off_ca7981b4')}</option>
              <option value="standard">{$t('ui_standard_ef669154')}</option>
              <option value="voice_isolation">{$t('ui_voice_isolation_bbd8f7c2')}</option>
            </select>
          </label>

          <label class="toggle-row"
            ><span
              ><strong>{$t('ui_opus_discontinuous_transmission_d7a0e7e0')}</strong><small
                >{$t('ui_reduces_outgoing_bandwidth_while_you_are_not__7eec99b3')}</small
              ></span
            ><input type="checkbox" bind:checked={preferences.opus_dtx} /></label
          >
          <label class="toggle-row"
            ><span
              ><strong>{$t('ui_echo_cancellation_311baa5f')}</strong><small
                >{$t('ui_uses_speaker_audio_as_the_far_end_reference_33a60461')}</small
              ></span
            ><input type="checkbox" bind:checked={preferences.echo_cancellation} /></label
          >
          <label class="toggle-row"
            ><span
              ><strong>{$t('ui_automatic_gain_e076a1de')}</strong><small
                >{$t('ui_keeps_speech_at_a_consistent_level_bbf4e81d')}</small
              ></span
            ><input type="checkbox" bind:checked={preferences.automatic_gain_control} /></label
          >
        </div>
        {#if error}<p class="form-error" role="alert">{error}</p>{/if}
        {#if notice}<p class="settings-helper" role="status">{notice}</p>{/if}
      </fieldset>
    {:else if error}
      <p class="form-error" role="alert">{error}</p>
    {/if}
  </section>
{/if}
