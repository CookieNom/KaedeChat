<script lang="ts">
  import Toast from '$lib/components/Toast.svelte';
  import { t } from '$lib/ui/locale';
  import { confirmDialog } from '$lib/ui/dialogs';

  import { onDestroy } from 'svelte';
  import ImageUploadField from './ImageUploadField.svelte';
  import UploadProgress from './UploadProgress.svelte';
  import Icon from './Icon.svelte';

  import { api, userErrorMessage } from '$lib/api/client';
  import type {
    ApplicationAsset,
    ApplicationAssetKind
  } from '$lib/chat/application-directory-editor';
  import { assetUrl } from '$lib/media/assets';
  import {
    DEFAULT_EMOJI_MAX_BYTES,
    formatByteLimit,
    prepareImageForUpload
  } from '$lib/media/image-prepare';
  import { completeScannedMediaResource } from '$lib/media/scanned';
  import { uploadObject, type UploadTicket } from '$lib/media/uploads';
  import { applicationAssetKey, mediaUploads } from '$lib/stores/media-uploads.svelte';

  interface ApplicationEmoji {
    id: string;
    application_ref: string;
    name: string;
    media_hash: string;
    animated: boolean;
    available: boolean;
    version: number;
  }

  interface AttachmentStatus {
    id: string;
    scan_status: string;
  }

  let {
    applicationRef,
    iconHash = $bindable(null),
    bannerHash = $bindable(null),
    onAssetsChange = () => undefined
  }: {
    applicationRef: string;
    iconHash?: string | null;
    bannerHash?: string | null;
    onAssetsChange?: (assets: ApplicationAsset[]) => void;
  } = $props();

  const acceptedTypes = new Set(['image/png', 'image/jpeg', 'image/gif', 'image/webp']);
  const assetKinds: ApplicationAssetKind[] = [
    'icon',
    'cover',
    'store',
    'achievement',
    'activity',
    'other'
  ];

  let assets = $state<ApplicationAsset[]>([]);
  let savedAssets = $state<Record<string, string>>({});
  let savedEmojis = $state<Record<string, string>>({});
  const assetDraft = (asset: ApplicationAsset) => JSON.stringify([asset.name.trim(), asset.kind]);
  const emojiDraft = (emoji: ApplicationEmoji) => emoji.name.trim();
  let savedKinds = new Map<string, ApplicationAssetKind>();
  let emojis = $state<ApplicationEmoji[]>([]);
  let loading = $state(true);
  let busy = $state('');
  let error = $state('');
  let notice = $state('');
  let profileNotice = $state('');
  let uploadProgress = $state(0);
  let assetName = $state('');
  let assetKind = $state<ApplicationAssetKind>('other');
  let assetFile = $state<File | null>(null);
  let emojiName = $state('');
  let emojiFile = $state<File | null>(null);
  let assetInput = $state<HTMLInputElement>();
  let emojiInput = $state<HTMLInputElement>();
  let loadedRef = $state('');
  let controller = new AbortController();
  let requestGeneration = 0;

  const mediaDomain = $derived(loadedRef.slice(loadedRef.lastIndexOf('@') + 1));
  const iconUploadKey = $derived(loadedRef ? applicationAssetKey(loadedRef, 'icon') : '');
  const coverUploadKey = $derived(loadedRef ? applicationAssetKey(loadedRef, 'cover') : '');
  const iconUploadTask = $derived(iconUploadKey ? mediaUploads.get(iconUploadKey) : undefined);
  const coverUploadTask = $derived(coverUploadKey ? mediaUploads.get(coverUploadKey) : undefined);
  const activeProfileUploads = $derived(
    [iconUploadTask, coverUploadTask].filter((task): task is NonNullable<typeof task> =>
      Boolean(task)
    )
  );

  function requestIsCurrent(
    targetApplicationRef: string,
    signal: AbortSignal,
    generation: number
  ): boolean {
    return (
      !signal.aborted &&
      loadedRef === targetApplicationRef &&
      applicationRef === targetApplicationRef &&
      requestGeneration === generation
    );
  }

  function replaceAssets(nextAssets: ApplicationAsset[]): void {
    assets = nextAssets;
    savedKinds = new Map(nextAssets.map((asset) => [asset.id, asset.kind]));
    onAssetsChange(nextAssets.map((asset) => ({ ...asset })));
  }

  async function load(
    applicationRef: string,
    signal: AbortSignal,
    generation: number
  ): Promise<void> {
    loading = true;
    error = '';
    const targetRef = encodeURIComponent(applicationRef);
    try {
      const [loadedAssets, loadedEmojis] = await Promise.all([
        api<ApplicationAsset[]>(`/applications/${targetRef}/assets`, { signal }),
        api<ApplicationEmoji[]>(`/applications/${targetRef}/emojis`, { signal })
      ]);
      if (!requestIsCurrent(applicationRef, signal, generation)) return;
      savedAssets = Object.fromEntries(loadedAssets.map((asset) => [asset.id, assetDraft(asset)]));
      savedEmojis = Object.fromEntries(loadedEmojis.map((emoji) => [emoji.id, emojiDraft(emoji)]));
      replaceAssets(loadedAssets);
      emojis = loadedEmojis;
    } catch (caught) {
      if (requestIsCurrent(applicationRef, signal, generation)) {
        error = userErrorMessage(
          caught,
          $t('ui_could_not_load_application_assets_and_emoji_3a322467')
        );
      }
    } finally {
      if (requestIsCurrent(applicationRef, signal, generation)) loading = false;
    }
  }

  function reload(applicationRef = loadedRef): Promise<void> {
    controller.abort();
    controller = new AbortController();
    const generation = ++requestGeneration;
    return load(applicationRef, controller.signal, generation);
  }

  function operationIsCurrent(targetApplicationRef: string, signal: AbortSignal): boolean {
    return (
      !signal.aborted &&
      loadedRef === targetApplicationRef &&
      applicationRef === targetApplicationRef
    );
  }

  function selectedFile(event: Event, kind: 'asset' | 'emoji'): void {
    const file = (event.currentTarget as HTMLInputElement).files?.[0] ?? null;
    if (kind === 'asset') assetFile = file;
    else emojiFile = file;
  }

  function validateImage(file: File): void {
    if (!acceptedTypes.has(file.type)) {
      throw new Error($t('ui_choose_a_png_jpeg_gif_or_webp_image_4cef2205'));
    }
    if (!file.size) throw new Error($t('ui_the_selected_image_is_empty_9b8e6cb1'));
  }

  function updateProfile(asset: ApplicationAsset, removed = false): void {
    const previousKind = savedKinds.get(asset.id) ?? asset.kind;
    if (
      previousKind === 'icon' &&
      iconHash === asset.media_hash &&
      (removed || asset.kind !== 'icon')
    )
      iconHash = null;
    if (
      previousKind === 'cover' &&
      bannerHash === asset.media_hash &&
      (removed || asset.kind !== 'cover')
    )
      bannerHash = null;
    if (!removed && asset.kind === 'icon') iconHash = asset.media_hash;
    if (!removed && asset.kind === 'cover') bannerHash = asset.media_hash;
  }

  async function uploadProfile(kind: 'icon' | 'cover', file: File | null, input: HTMLInputElement) {
    if (!file || busy) return;
    const key = applicationAssetKey(loadedRef, kind);
    if (mediaUploads.isActive(key)) return;
    // Preserve older artwork because other parts of the app may still reference it.
    const label = kind === 'icon' ? 'Profile picture' : 'Profile banner';
    let name = label;
    for (
      let suffix = 2;
      assets.some((asset) => asset.kind === kind && asset.name === name);
      suffix++
    )
      name = `${label} ${suffix}`;
    const currentAppRef = loadedRef;
    const targetRef = encodeURIComponent(currentAppRef);
    const signal = controller.signal;
    error = '';
    notice = '';
    profileNotice = '';
    const previewUrl = URL.createObjectURL(file);
    input.value = '';
    await mediaUploads.start({
      key,
      label,
      previewUrl,
      formatError: (caught) => {
        const message = userErrorMessage(
          caught,
          $t('ui_could_not_create_the_application_asset_266c3598')
        );
        if (operationIsCurrent(currentAppRef, signal)) error = message;
        return message;
      },
      run: async (controls) => {
        validateImage(file);
        controls.setStage('uploading');
        const ticket = await api<UploadTicket>(`/applications/${targetRef}/assets/tickets`, {
          method: 'POST',
          signal: controls.signal,
          body: JSON.stringify({
            filename: file.name || 'application-asset',
            content_type: file.type,
            size: file.size
          })
        });
        await uploadObject(
          ticket,
          file,
          (progress) => controls.setUploadProgress(progress),
          controls.signal
        );
        controls.setScanProgress(0, 45);
        const commit = () =>
          api<ApplicationAsset | AttachmentStatus>(`/applications/${targetRef}/assets`, {
            method: 'POST',
            signal: controls.signal,
            body: JSON.stringify({
              attachment_id: ticket.id,
              kind,
              name
            })
          });
        const created = await completeScannedMediaResource(
          commit,
          (value): value is ApplicationAsset => 'media_hash' in value,
          {
            signal: controls.signal,
            onAttempt: (attempt, max) => controls.setScanProgress(attempt, max)
          }
        );
        controls.setStage('finalizing');
        if (operationIsCurrent(currentAppRef, signal)) {
          savedAssets[created.id] = assetDraft(created);
          updateProfile(created);
          replaceAssets(
            [...assets.filter((item) => item.id !== created.id), created].sort((a, b) =>
              `${a.kind}:${a.name}`.localeCompare(`${b.kind}:${b.name}`)
            )
          );
          profileNotice = `${created.name} saved. No need to save app settings again.`;
        }
        return `${created.name} saved. No need to save app settings again.`;
      }
    });
  }

  async function createAsset(
    file: File | null,
    targetKind = assetKind,
    targetName = assetName.trim()
  ): Promise<void> {
    if (!file || !targetName || busy) return;
    const applicationRef = loadedRef;
    const targetRef = encodeURIComponent(applicationRef);
    const signal = controller.signal;
    busy = 'asset-create';
    error = '';
    notice = '';
    uploadProgress = 0;
    try {
      validateImage(file);
      const ticket = await api<UploadTicket>(`/applications/${targetRef}/assets/tickets`, {
        method: 'POST',
        signal,
        body: JSON.stringify({
          filename: file.name || 'application-asset',
          content_type: file.type,
          size: file.size
        })
      });
      await uploadObject(
        ticket,
        file,
        (progress) => {
          if (operationIsCurrent(applicationRef, signal)) uploadProgress = progress;
        },
        signal
      );
      const commit = () =>
        api<ApplicationAsset | AttachmentStatus>(`/applications/${targetRef}/assets`, {
          method: 'POST',
          signal,
          body: JSON.stringify({
            attachment_id: ticket.id,
            kind: targetKind,
            name: targetName
          })
        });
      const created = await completeScannedMediaResource(
        commit,
        (value): value is ApplicationAsset => 'media_hash' in value,
        { signal }
      );
      if (!operationIsCurrent(applicationRef, signal)) return;
      savedAssets[created.id] = assetDraft(created);
      updateProfile(created);
      replaceAssets(
        [...assets.filter((item) => item.id !== created.id), created].sort((a, b) =>
          `${a.kind}:${a.name}`.localeCompare(`${b.kind}:${b.name}`)
        )
      );
      assetName = '';
      assetFile = null;
      if (assetInput) assetInput.value = '';
      notice = `${created.name} saved. No need to save app settings again.`;
    } catch (caught) {
      if (operationIsCurrent(applicationRef, signal)) {
        error = userErrorMessage(caught, $t('ui_could_not_create_the_application_asset_266c3598'));
      }
    } finally {
      if (operationIsCurrent(applicationRef, signal) && busy === 'asset-create') {
        busy = '';
        uploadProgress = 0;
      }
    }
  }

  async function createEmoji(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    if (!emojiFile || !emojiName.trim() || busy) return;
    const file = emojiFile;
    const applicationRef = loadedRef;
    const targetRef = encodeURIComponent(applicationRef);
    const targetName = emojiName.trim();
    const signal = controller.signal;
    busy = 'emoji-create';
    error = '';
    notice = '';
    uploadProgress = 0;
    try {
      validateImage(file);
      if (!/^[A-Za-z0-9_]{2,32}$/.test(targetName)) {
        throw new Error($t('ui_emoji_names_use_2_32_letters_numbers_or_under_d0100112'));
      }
      const prepared = await prepareImageForUpload(file, { maxWidth: 256, maxHeight: 256 });
      if (prepared.file.size > DEFAULT_EMOJI_MAX_BYTES) {
        throw new Error(
          `Emoji images can be at most ${formatByteLimit(DEFAULT_EMOJI_MAX_BYTES)} (prepared file is ${formatByteLimit(prepared.file.size)}).`
        );
      }
      const ticket = await api<UploadTicket>(`/applications/${targetRef}/emojis/tickets`, {
        method: 'POST',
        signal,
        body: JSON.stringify({
          filename: prepared.file.name || 'application-emoji',
          content_type: prepared.contentType,
          size: prepared.file.size
        })
      });
      await uploadObject(
        ticket,
        prepared.file,
        (progress) => {
          if (operationIsCurrent(applicationRef, signal)) uploadProgress = progress;
        },
        signal
      );
      const commit = () =>
        api<ApplicationEmoji | AttachmentStatus>(`/applications/${targetRef}/emojis`, {
          method: 'POST',
          signal,
          body: JSON.stringify({ attachment_id: ticket.id, name: targetName })
        });
      const created = await completeScannedMediaResource(
        commit,
        (value): value is ApplicationEmoji => 'media_hash' in value,
        { signal, maxAttempts: prepared.animated ? 90 : 45 }
      );
      if (!operationIsCurrent(applicationRef, signal)) return;
      savedEmojis[created.id] = emojiDraft(created);
      emojis = [...emojis.filter((item) => item.id !== created.id), created].sort((a, b) =>
        a.name.localeCompare(b.name)
      );
      emojiName = '';
      emojiFile = null;
      if (emojiInput) emojiInput.value = '';
      notice = `:${created.name}: is ready.`;
    } catch (caught) {
      if (operationIsCurrent(applicationRef, signal)) {
        error = userErrorMessage(caught, $t('ui_could_not_create_the_application_emoji_01e05b11'));
      }
    } finally {
      if (operationIsCurrent(applicationRef, signal) && busy === 'emoji-create') {
        busy = '';
        uploadProgress = 0;
      }
    }
  }

  async function saveAsset(asset: ApplicationAsset): Promise<void> {
    if (busy || !asset.name.trim() || savedAssets[asset.id] === assetDraft(asset)) return;
    const applicationRef = loadedRef;
    const targetRef = encodeURIComponent(applicationRef);
    const operation = `asset-${asset.id}`;
    const signal = controller.signal;
    const name = asset.name.trim();
    const kind = asset.kind;
    busy = operation;
    error = '';
    try {
      const updated = await api<ApplicationAsset>(`/applications/${targetRef}/assets/${asset.id}`, {
        method: 'PATCH',
        signal,
        body: JSON.stringify({ name, kind })
      });
      if (!operationIsCurrent(applicationRef, signal)) return;
      savedAssets[updated.id] = assetDraft(updated);
      updateProfile(updated);
      replaceAssets(assets.map((item) => (item.id === updated.id ? updated : item)));
      notice = `${updated.name} was updated.`;
    } catch (caught) {
      if (operationIsCurrent(applicationRef, signal)) {
        error = userErrorMessage(caught, $t('ui_could_not_update_the_application_asset_8781a9c1'));
      }
    } finally {
      if (operationIsCurrent(applicationRef, signal) && busy === operation) busy = '';
    }
  }

  async function deleteAsset(asset: ApplicationAsset): Promise<void> {
    if (busy) return;
    if (
      !(await confirmDialog({
        title: 'Delete asset',
        message: `Delete ${asset.name}? Existing references will stop resolving.`,
        confirmLabel: 'Delete',
        danger: true
      }))
    )
      return;
    if (busy) return;
    const applicationRef = loadedRef;
    const targetRef = encodeURIComponent(applicationRef);
    const operation = `asset-${asset.id}`;
    const signal = controller.signal;
    busy = operation;
    error = '';
    try {
      await api(`/applications/${targetRef}/assets/${asset.id}`, { method: 'DELETE', signal });
      if (!operationIsCurrent(applicationRef, signal)) return;
      updateProfile(asset, true);
      replaceAssets(assets.filter((item) => item.id !== asset.id));
      notice = `${asset.name} was deleted.`;
    } catch (caught) {
      if (operationIsCurrent(applicationRef, signal)) {
        error = userErrorMessage(caught, $t('ui_could_not_delete_the_application_asset_49766c4f'));
      }
    } finally {
      if (operationIsCurrent(applicationRef, signal) && busy === operation) busy = '';
    }
  }

  async function saveEmoji(emoji: ApplicationEmoji): Promise<void> {
    if (busy || !emoji.name.trim() || savedEmojis[emoji.id] === emojiDraft(emoji)) return;
    const applicationRef = loadedRef;
    const targetRef = encodeURIComponent(applicationRef);
    const operation = `emoji-${emoji.id}`;
    const signal = controller.signal;
    const name = emoji.name.trim();
    busy = operation;
    error = '';
    try {
      const updated = await api<ApplicationEmoji>(`/applications/${targetRef}/emojis/${emoji.id}`, {
        method: 'PATCH',
        signal,
        body: JSON.stringify({ name })
      });
      if (!operationIsCurrent(applicationRef, signal)) return;
      savedEmojis[updated.id] = emojiDraft(updated);
      emojis = emojis.map((item) => (item.id === updated.id ? updated : item));
      notice = `:${updated.name}: was updated.`;
    } catch (caught) {
      if (operationIsCurrent(applicationRef, signal)) {
        error = userErrorMessage(caught, $t('ui_could_not_update_the_application_emoji_96d119d1'));
      }
    } finally {
      if (operationIsCurrent(applicationRef, signal) && busy === operation) busy = '';
    }
  }

  async function deleteEmoji(emoji: ApplicationEmoji): Promise<void> {
    if (busy) return;
    if (
      !(await confirmDialog({
        title: 'Delete emoji',
        message: `Delete :${emoji.name}:? Existing uses may stop rendering.`,
        confirmLabel: 'Delete',
        danger: true
      }))
    )
      return;
    if (busy) return;
    const applicationRef = loadedRef;
    const targetRef = encodeURIComponent(applicationRef);
    const operation = `emoji-${emoji.id}`;
    const signal = controller.signal;
    busy = operation;
    error = '';
    try {
      await api(`/applications/${targetRef}/emojis/${emoji.id}`, { method: 'DELETE', signal });
      if (!operationIsCurrent(applicationRef, signal)) return;
      emojis = emojis.filter((item) => item.id !== emoji.id);
      notice = `:${emoji.name}: was deleted.`;
    } catch (caught) {
      if (operationIsCurrent(applicationRef, signal)) {
        error = userErrorMessage(caught, $t('ui_could_not_delete_the_application_emoji_d6eabef9'));
      }
    } finally {
      if (operationIsCurrent(applicationRef, signal) && busy === operation) busy = '';
    }
  }

  $effect(() => {
    if (applicationRef !== loadedRef) {
      loadedRef = applicationRef;
      assets = [];
      emojis = [];
      busy = '';
      notice = '';
      void reload(applicationRef);
    }
  });

  onDestroy(() => {
    requestGeneration += 1;
    controller.abort();
  });
</script>

<Toast message={notice} onDismiss={() => (notice = '')} />

{#if error}<div class="media-notice error" role="alert">{error}</div>{/if}
{#if notice || profileNotice}<div class="media-notice success" role="status">
    {notice || profileNotice}
  </div>{/if}

{#if loading}
  <p class="state">{$t('ui_loading_application_media_b98a26af')}</p>
{:else}
  <div class="profile-images">
    {#each [{ kind: 'icon' as const, label: $t('ui_profile_picture_a7acc4eb'), hash: iconHash, hint: $t('ui_a_square_image_works_best_this_also_becomes_y_6740dd7e') }, { kind: 'cover' as const, label: $t('ui_profile_banner_82d4157c'), hash: bannerHash, hint: $t('ui_a_wide_image_works_best_this_also_becomes_you_d511f8a0') }] as image (image.kind)}
      {@const currentAsset = assets.find(
        (asset) => asset.kind === image.kind && asset.media_hash === image.hash
      )}
      {@const previewUrl = mediaUploads.previewFor(applicationAssetKey(loadedRef, image.kind))}
      {@const uploadingKind = Boolean(previewUrl)}
      <div class="profile-image" role="group" aria-label={image.label}>
        <h3>{image.label}</h3>
        <div class="profile-preview" class:avatar={image.kind === 'icon'}>
          {#if previewUrl}<img
              src={previewUrl}
              alt={image.label}
              data-preview="pending"
            />{:else if image.hash}<img
              src={assetUrl(image.hash, 'thumbnail_512', mediaDomain)}
              alt={image.label}
            />{:else}<span
              class="profile-placeholder"
              aria-label={`No ${image.label.toLowerCase()} yet`}
            >
              <Icon name={image.kind === 'icon' ? 'user' : 'image'} size={36} />
              {#if image.kind === 'cover'}<span>{$t('ui_no_banner_yet_69b792b3')}</span>{/if}
            </span>{/if}
        </div>
        <p>{image.hint}</p>
        <ImageUploadField
          id={`application-${image.kind}`}
          disabled={Boolean(busy) || uploadingKind}
          onSelect={(file, input) => void uploadProfile(image.kind, file, input)}
        />
        <div class="profile-actions">
          {#if currentAsset}<button
              class="remove-image"
              disabled={Boolean(busy) || uploadingKind}
              onclick={() => deleteAsset(currentAsset)}
              >{$t('ui_remove_value0_3028bf7d', {
                value0: String(image.label.toLowerCase())
              })}</button
            >{/if}
        </div>
      </div>
    {/each}
  </div>
  {#if activeProfileUploads.length > 0}
    <div class="profile-upload-progress" aria-live="polite">
      {#each activeProfileUploads as task (task.key)}
        <UploadProgress
          progress={task.progress}
          stage={task.stage}
          stageLabel={task.stage === 'preparing'
            ? `Preparing ${task.label.toLowerCase()}…`
            : task.stage === 'uploading'
              ? `Uploading ${task.label.toLowerCase()}…`
              : task.stage === 'scanning'
                ? `Scanning ${task.label.toLowerCase()}…`
                : `Applying ${task.label.toLowerCase()}…`}
          label={`${task.label} upload`}
        />
      {/each}
    </div>
  {:else}
    <p class="state" role="status">
      {busy === 'asset-create'
        ? `Uploading image… ${uploadProgress}%`
        : $t('ui_images_save_automatically_after_upload_0e897298')}
    </p>
  {/if}
  <details class="asset-library">
    <summary>{$t('ui_more_assets_and_custom_emoji_2162eec1')}</summary>
    <div class="media-grid">
      <div>
        <h3>{$t('ui_application_assets_e62130d5')}</h3>
        <p>{$t('ui_manage_icons_covers_store_art_achievements_an_0ccb1e56')}</p>
        <form
          class="create"
          onsubmit={(event) => {
            event.preventDefault();
            void createAsset(assetFile);
          }}
        >
          <label
            >{$t('ui_asset_name_8a6233dd')}<input
              bind:value={assetName}
              minlength="1"
              maxlength="100"
              required
            /></label
          >
          <label
            >{$t('ui_kind_f5387f9b')}<select bind:value={assetKind}>
              {#each assetKinds as kind (kind)}<option value={kind}>{kind}</option>{/each}
            </select></label
          >
          <label
            >{$t('ui_image_1aa4cb0b')}<input
              bind:this={assetInput}
              type="file"
              accept="image/png,image/jpeg,image/gif,image/webp"
              required
              onchange={(event) => selectedFile(event, 'asset')}
            /></label
          >
          <button disabled={Boolean(busy) || !assetFile || !assetName.trim()}>
            {busy === 'asset-create' ? `Uploading ${uploadProgress}%` : $t('ui_add_asset_48f15767')}
          </button>
        </form>
        <div class="items">
          {#each assets as asset (asset.id)}
            <article>
              <img src={assetUrl(asset.media_hash, 'thumbnail_512', mediaDomain)} alt="" />
              <div class="fields">
                <label
                  >{$t('ui_name_dcd1d522')}<input
                    bind:value={asset.name}
                    maxlength="100"
                    disabled={Boolean(busy)}
                  /></label
                >
                <label
                  >{$t('ui_kind_f5387f9b')}<select bind:value={asset.kind} disabled={Boolean(busy)}>
                    {#each assetKinds as kind (kind)}<option value={kind}>{kind}</option>{/each}
                  </select></label
                >
                <small
                  >v{asset.version}{asset.width ? ` · ${asset.width}×${asset.height}` : ''}</small
                >
              </div>
              <div class="actions">
                <button
                  disabled={Boolean(busy) ||
                    !asset.name.trim() ||
                    savedAssets[asset.id] === assetDraft(asset)}
                  onclick={() => saveAsset(asset)}>{$t('ui_save_1509f561')}</button
                >
                <button class="danger" disabled={Boolean(busy)} onclick={() => deleteAsset(asset)}
                  >{$t('ui_delete_e2d0a549')}</button
                >
              </div>
            </article>
          {/each}
          {#if !assets.length}<p class="state">
              {$t('ui_no_application_assets_yet_16220926')}
            </p>{/if}
        </div>
      </div>

      <div>
        <h3>{$t('ui_application_emoji_b353123d')}</h3>
        <p>{$t('ui_application_emoji_are_portable_and_do_not_con_17da1315')}</p>
        <form class="create" onsubmit={createEmoji}>
          <label
            >{$t('ui_emoji_name_7d88502e')}<input
              bind:value={emojiName}
              minlength="2"
              maxlength="32"
              pattern="[A-Za-z0-9_]+"
              required
            /></label
          >
          <label
            >{$t('ui_image_1aa4cb0b')}<input
              bind:this={emojiInput}
              type="file"
              accept="image/png,image/jpeg,image/gif,image/webp"
              required
              onchange={(event) => selectedFile(event, 'emoji')}
            /></label
          >
          <button disabled={Boolean(busy) || !emojiFile || !emojiName.trim()}>
            {busy === 'emoji-create' ? `Uploading ${uploadProgress}%` : $t('ui_add_emoji_d8506d01')}
          </button>
        </form>
        <div class="items">
          {#each emojis as emoji (emoji.id)}
            <article>
              <img src={assetUrl(emoji.media_hash, 'thumbnail_128', mediaDomain)} alt="" />
              <div class="fields">
                <label
                  >{$t('ui_name_dcd1d522')}<input
                    bind:value={emoji.name}
                    disabled={Boolean(busy)}
                    minlength="2"
                    maxlength="32"
                  /></label
                >
                <small
                  >{emoji.animated ? $t('ui_animated_d1d63279') : $t('ui_static_1d2c73dc')} ·
                  {emoji.available ? $t('ui_available_e6744473') : $t('ui_unavailable_ca184496')} · v{emoji.version}</small
                >
              </div>
              <div class="actions">
                <button
                  disabled={Boolean(busy) ||
                    !emoji.name.trim() ||
                    savedEmojis[emoji.id] === emojiDraft(emoji)}
                  onclick={() => saveEmoji(emoji)}>{$t('ui_save_1509f561')}</button
                >
                <button class="danger" disabled={Boolean(busy)} onclick={() => deleteEmoji(emoji)}
                  >{$t('ui_delete_e2d0a549')}</button
                >
              </div>
            </article>
          {/each}
          {#if !emojis.length}<p class="state">{$t('ui_no_application_emoji_yet_5453685f')}</p>{/if}
        </div>
      </div>
    </div>
  </details>
{/if}

<style>
  .profile-images {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 260px), 1fr));
    gap: 0.85rem 1.25rem;
    margin-top: 1.25rem;
  }
  .profile-image {
    display: grid;
    grid-template-rows: subgrid;
    grid-row: span 5;
    min-width: 0;
    padding: 1rem;
    border: 1px solid var(--line);
    border-radius: 12px;
  }
  .profile-image h3,
  .profile-image p {
    margin: 0;
  }
  .profile-image h3 {
    font-size: 0.95rem;
    line-height: 1.4;
  }
  .profile-preview {
    height: 160px;
    display: grid;
    place-items: center;
    overflow: hidden;
    border-radius: 8px;
    background: var(--bg);
    border: 1px solid var(--line);
    color: var(--text-muted);
  }
  .profile-preview img {
    width: 100%;
    height: 100%;
    object-fit: cover;
  }
  .profile-preview.avatar img,
  .avatar .profile-placeholder {
    width: 112px;
    height: 112px;
    border-radius: 50%;
    border: 1px solid var(--line);
    background: var(--surface);
  }
  .profile-placeholder {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 0.5rem;
    font-size: 0.8rem;
    text-align: center;
  }
  .profile-image p {
    font-size: 0.8rem;
    line-height: 1.5;
    color: var(--text-muted);
  }
  .profile-actions:empty {
    display: none;
  }
  .profile-upload-progress {
    display: grid;
    gap: 0.5rem;
    margin-top: 0.85rem;
  }
  button.remove-image {
    color: var(--text-muted);
    background: transparent;
    border: 1px solid var(--line);
    font-size: 0.8rem;
    font-weight: 500;
  }
  .asset-library {
    margin-top: 1.25rem;
    border-top: 1px solid var(--line);
    padding-top: 1rem;
  }
  summary {
    cursor: pointer;
    font-weight: 700;
  }
  .media-notice {
    margin: 0.75rem 0;
    border-radius: 8px;
    padding: 0.75rem;
  }
  .media-notice.error {
    color: var(--danger);
    background: color-mix(in srgb, var(--danger) 12%, transparent);
  }
  .media-notice.success {
    color: var(--success, #70c58f);
    background: color-mix(in srgb, var(--success, #70c58f) 12%, transparent);
  }
  .media-grid {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 1.25rem;
  }
  h3 {
    margin-bottom: 0.25rem;
  }
  h3 + p,
  .state,
  small {
    color: var(--text-muted);
  }
  .create,
  .fields {
    display: grid;
    gap: 0.55rem;
  }
  .create {
    margin: 1rem 0;
    border: 1px solid var(--line);
    border-radius: 10px;
    padding: 0.85rem;
    background: var(--bg);
  }
  label {
    display: grid;
    gap: 0.3rem;
    font-size: 0.78rem;
    font-weight: 700;
  }
  input,
  select {
    box-sizing: border-box;
    width: 100%;
    border: 1px solid var(--line);
    border-radius: 7px;
    padding: 0.55rem;
    color: var(--text);
  }
  .items {
    display: grid;
    gap: 0.65rem;
  }
  article {
    display: grid;
    grid-template-columns: 72px minmax(0, 1fr) auto;
    gap: 0.75rem;
    align-items: center;
    border: 1px solid var(--line);
    border-radius: 10px;
    padding: 0.75rem;
  }
  article > img {
    width: 72px;
    height: 72px;
    border-radius: 9px;
    object-fit: contain;
    background: var(--bg);
  }
  .actions {
    display: grid;
    gap: 0.4rem;
  }
  button {
    border: 0;
    border-radius: 7px;
    padding: 0.55rem 0.75rem;
    color: var(--on-accent, white);
    background: var(--accent);
    font: inherit;
    font-weight: 800;
    cursor: pointer;
  }
  button.danger {
    background: var(--danger);
  }
  button:disabled {
    cursor: not-allowed;
    opacity: 0.55;
  }
  @media (max-width: 850px) {
    .media-grid {
      grid-template-columns: 1fr;
    }
  }
  @media (max-width: 560px) {
    article {
      grid-template-columns: 56px minmax(0, 1fr);
    }
    article > img {
      width: 56px;
      height: 56px;
    }
    .actions {
      grid-column: 1 / -1;
      grid-template-columns: 1fr 1fr;
    }
  }
</style>
