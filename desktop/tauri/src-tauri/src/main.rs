#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod diagnostics;
mod hevc;
mod themes;
#[cfg(any(windows, test))]
mod webview_recovery;
#[cfg(target_os = "windows")]
mod windows_hotkeys;
#[cfg(target_os = "windows")]
mod windows_webview;

use std::{
    borrow::Cow,
    collections::{BTreeMap, BTreeSet, VecDeque},
    fmt::Display,
    net::IpAddr,
    str::FromStr,
    sync::{
        Arc,
        atomic::{AtomicU32, AtomicU64, Ordering},
    },
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use base64::{Engine as _, engine::general_purpose::URL_SAFE_NO_PAD};
use bytes::Bytes;
use kaede_api::{ApiClient, ApiClientError, InstanceEndpoint, PublicDownloadPolicy};
use kaede_audio::{
    AudioError, CaptureSettings, InputMode, NativeCapture, NativePlayback, NoiseSuppression,
    ProcessorChain, SpeechProcessor, VOICE_SAMPLE_RATE, input_devices, output_devices,
};
use kaede_auth::{AuthError, LoginOutcome, SessionManager};
use kaede_gateway::{GatewayCommand, GatewayHandle};
use kaede_platform::{
    AccountRegistry, AudioQualityPreference, CredentialVault, DesktopPreferences, DevicePreference,
    InputModePreference, KnownAccount, PlatformError, PlatformPaths, ScreenShareProfilePreference,
    SystemCredentialVault,
};
use kaede_protocol::{Domain, EntityRef};
use kaede_turnstile::EmbeddedTurnstile;
use kaede_voice::{
    ExpectedVoicePolicy, MediaPublishSettings, ScreenShareSettings, VoiceCommand, VoiceError,
    VoiceGrant, VoiceGrantRequest, VoiceHandle, VoiceMediaSettings, VoiceStatus, camera_devices,
    screen_source_thumbnail, screen_sources,
};
use parking_lot::Mutex as SyncMutex;
use reqwest::{Method, header::HeaderValue};
use secrecy::{ExposeSecret, SecretString};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use tauri::{
    AppHandle, Emitter, Manager, State, WebviewUrl, WebviewWindowBuilder,
    ipc::{InvokeBody, Request, Response},
    menu::{Menu, MenuItem},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
};
use tauri_plugin_autostart::{MacosLauncher, ManagerExt};
#[cfg(not(target_os = "windows"))]
use tauri_plugin_global_shortcut::GlobalShortcutExt;
use tauri_plugin_global_shortcut::{Shortcut, ShortcutState};
#[cfg(not(target_os = "windows"))]
use tauri_plugin_notification::NotificationExt;
use tauri_plugin_updater::UpdaterExt;
use tokio::sync::{Mutex, Notify, RwLock, mpsc, oneshot};

type NativeSession = SessionManager<SystemCredentialVault, EmbeddedTurnstile>;

const AUTOSTART_ARGUMENT: &str = "--kaede-autostart";
const MAIN_TRAY_ID: &str = "main";

fn is_autostart_launch(arguments: &[String]) -> bool {
    arguments
        .iter()
        .any(|argument| argument == AUTOSTART_ARGUMENT)
}

struct PendingVoiceGrant {
    handle: String,
    grant: VoiceGrant,
    connection_id: String,
    routing: Option<Value>,
}

type PendingVoiceGrants = Arc<SyncMutex<VecDeque<PendingVoiceGrant>>>;

fn retain_native_grant(
    pending: &PendingVoiceGrants,
    body: &mut Value,
    routing: Option<Value>,
) -> Result<(), NativeError> {
    let invalid = || {
        NativeError::local(
            "INVALID_VOICE_GRANT",
            "The server returned an invalid voice grant.",
        )
    };
    let grant: VoiceGrant = serde_json::from_value(body.clone()).map_err(|_| invalid())?;
    let connection_id = body["connection_id"]
        .as_str()
        .ok_or_else(invalid)?
        .to_owned();
    let handle = uuid::Uuid::new_v4().to_string();
    body["token"] = json!(handle);
    let mut grants = pending.lock();
    if grants.len() >= 8 {
        grants.pop_front();
    }
    grants.push_back(PendingVoiceGrant {
        handle,
        grant,
        connection_id,
        routing,
    });
    Ok(())
}

struct NativeAccount {
    pending_grants: PendingVoiceGrants,
    api: ApiClient,
    session: Arc<NativeSession>,
    account_key: String,
}

struct PendingMfa {
    api: ApiClient,
    session: Arc<NativeSession>,
    account_key: String,
    ticket: SecretString,
}

#[derive(Clone)]
struct NativeGateway {
    commands: kaede_gateway::GatewayCommands,
    events: Arc<Mutex<mpsc::UnboundedReceiver<Value>>>,
    generation: u64,
}

struct NativeState {
    instance: RwLock<Option<Domain>>,
    account: RwLock<Option<Arc<NativeAccount>>>,
    restore_lock: Mutex<()>,
    revoked_media: RwLock<BTreeMap<String, BTreeSet<String>>>,
    pending_mfa: Mutex<Option<PendingMfa>>,
    gateway: RwLock<Option<NativeGateway>>,
    gateway_generation: AtomicU64,
    attached_gateway: Mutex<Option<u64>>,
    gateway_changed: Notify,
    voice: Mutex<Option<VoiceHandle>>,
    input_test: Mutex<Option<InputTest>>,
    voice_target: RwLock<Option<InstalledVoiceTarget>>,
    voice_video: Mutex<Option<(kaede_voice::VoiceVideoFrames, bool)>>,
    voice_install: VoiceInstallFence,
    voice_restart: mpsc::UnboundedSender<VoiceRestartRequest>,
    voice_ui: RwLock<VoiceUiState>,
    voice_volumes: RwLock<BTreeMap<String, [f32; 2]>>,
    push_to_talk_sender: Arc<SyncMutex<Option<mpsc::UnboundedSender<VoiceCommand>>>>,
    hotkey: Arc<SyncMutex<HotkeyRegistration>>,
    preferences: RwLock<DesktopPreferences>,
    paths: PlatformPaths,
    diagnostics: Arc<diagnostics::DiagnosticsManager>,
}

/// Serializes the small voice publication boundary without holding a lock
/// across token fetches, media setup, or `LiveKit` connection work. A newer
/// join/leave can invalidate an in-flight operation, while a completed handle
/// can only be published after checking that generation under the same lock.
struct VoiceInstallFence {
    generation: AtomicU64,
    install: Mutex<()>,
}

impl VoiceInstallFence {
    fn new() -> Self {
        Self {
            generation: AtomicU64::new(0),
            install: Mutex::new(()),
        }
    }

    async fn begin(&self) -> u64 {
        let _guard = self.install.lock().await;
        self.generation.fetch_add(1, Ordering::AcqRel) + 1
    }

    async fn lock_if_current(&self, expected: u64) -> Option<tokio::sync::MutexGuard<'_, ()>> {
        let guard = self.install.lock().await;
        if self.generation.load(Ordering::Acquire) == expected {
            Some(guard)
        } else {
            None
        }
    }

    async fn invalidate(&self) -> tokio::sync::MutexGuard<'_, ()> {
        let guard = self.install.lock().await;
        self.generation.fetch_add(1, Ordering::AcqRel);
        guard
    }

    async fn reserve_restart(
        &self,
        target: &RwLock<Option<InstalledVoiceTarget>>,
    ) -> Option<(u64, VoiceTarget)> {
        let _guard = self.install.lock().await;
        let current = self.generation.load(Ordering::Acquire);
        let installed = target.read().await.clone()?;
        if installed.generation != current {
            return None;
        }
        let generation = self.generation.fetch_add(1, Ordering::AcqRel) + 1;
        Some((generation, installed.target))
    }

    async fn reserve_restart_if_current(
        &self,
        expected: u64,
        target: &RwLock<Option<InstalledVoiceTarget>>,
    ) -> Option<(u64, VoiceTarget)> {
        let _guard = self.install.lock().await;
        if self.generation.load(Ordering::Acquire) != expected {
            return None;
        }
        let installed = target.read().await.clone()?;
        if installed.generation != expected {
            return None;
        }
        let generation = self.generation.fetch_add(1, Ordering::AcqRel) + 1;
        Some((generation, installed.target))
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
struct VoiceRestartRequest {
    generation: u64,
}

#[derive(Clone, Debug, Default)]
struct VoiceUiState {
    muted: bool,
    deafened: bool,
}

#[derive(Clone, Debug)]
struct VoiceTarget {
    reference: String,
    is_call: bool,
    expected_policy: ExpectedVoicePolicy,
    e2ee_key: Option<SecretString>,
    sender_device_id: Option<String>,
    connection_id: String,
    routing: Option<Value>,
}

#[derive(Clone, Debug)]
struct InstalledVoiceTarget {
    generation: u64,
    target: VoiceTarget,
}

#[derive(Clone)]
struct RegisteredHotkey {
    configured: String,
    shortcut: Shortcut,
}

#[derive(Clone)]
struct HotkeyRegistration {
    pressed: BTreeSet<u32>,
    push_to_talk: Option<RegisteredHotkey>,
    priority_push_to_talk: Option<RegisteredHotkey>,
    toggle_mute: Option<RegisteredHotkey>,
    toggle_deafen: Option<RegisteredHotkey>,
    status: String,
}

#[derive(Debug, Serialize)]
struct NativeError {
    code: String,
    message: String,
    status: u16,
    detail: Value,
}

impl NativeError {
    fn local(code: &str, message: impl Into<String>) -> Self {
        Self {
            code: code.to_owned(),
            message: message.into(),
            status: 0,
            detail: Value::Null,
        }
    }

    fn operation(code: &str, message: impl Into<String>, source: impl Display) -> Self {
        tracing::warn!(error_code = code, cause = %source, "native desktop operation failed");
        Self::local(code, message)
    }
}

impl From<ApiClientError> for NativeError {
    fn from(error: ApiClientError) -> Self {
        let message = error.user_message();
        match error {
            ApiClientError::Server { status, error } => Self {
                code: error.code.clone(),
                message,
                status: status.as_u16(),
                detail: serde_json::to_value(&*error).unwrap_or(Value::Null),
            },
            error => {
                let code = match &error {
                    ApiClientError::InvalidEndpoint => "INVALID_NATIVE_ENDPOINT",
                    ApiClientError::InsecureEndpoint => "INSECURE_NATIVE_ENDPOINT",
                    ApiClientError::Transport(_) => "NATIVE_TRANSPORT_ERROR",
                    ApiClientError::Decode(_) => "INVALID_SERVER_RESPONSE",
                    ApiClientError::UploadLengthMismatch => "UPLOAD_FILE_CHANGED",
                    ApiClientError::ForbiddenUploadHeader => "UNSAFE_UPLOAD_INSTRUCTIONS",
                    ApiClientError::UploadRejected(_) => "UPLOAD_REJECTED",
                    ApiClientError::DownloadRejected(_) => "MEDIA_DOWNLOAD_REJECTED",
                    ApiClientError::UnsafeNetworkTarget => "UNSAFE_MEDIA_TARGET",
                    ApiClientError::Resolve(_) => "MEDIA_RESOLUTION_FAILED",
                    ApiClientError::InvalidRedirect => "INVALID_MEDIA_REDIRECT",
                    ApiClientError::ResponseTooLarge => "MEDIA_TOO_LARGE",
                    ApiClientError::Url(_) => "INVALID_SERVER_URL",
                    ApiClientError::Header(_) => "INVALID_UPLOAD_INSTRUCTIONS",
                    ApiClientError::Server { .. } => unreachable!("server errors returned above"),
                };
                Self::operation(code, message, error)
            }
        }
    }
}

impl From<AuthError> for NativeError {
    fn from(error: AuthError) -> Self {
        match error {
            AuthError::Api(error) => error.into(),
            AuthError::Platform(PlatformError::ChallengeCancelled) => Self::local(
                "VERIFICATION_CANCELLED",
                "Verification was cancelled. Try again when you're ready.",
            ),
            AuthError::Platform(PlatformError::Keyring(error)) => Self::operation(
                "CREDENTIAL_STORE_UNAVAILABLE",
                "Kaede could not access your saved sign-in. Unlock your operating-system credential manager and try again.",
                error,
            ),
            AuthError::Platform(PlatformError::InvalidVaultRecord(error)) => Self::operation(
                "SAVED_SESSION_INVALID",
                "Your saved sign-in data is damaged. Remove this saved account and sign in again.",
                error,
            ),
            AuthError::Platform(error) => Self::operation(
                "DESKTOP_AUTHENTICATION_UNAVAILABLE",
                "Desktop sign-in could not access a required operating-system service. Restart Kaede and try again.",
                error,
            ),
            AuthError::MissingNativeTokens => Self::operation(
                "INVALID_AUTHENTICATION_RESPONSE",
                "Your instance returned an incomplete sign-in response. Update Kaede and try again; if it continues, contact your instance administrator.",
                "desktop authentication response did not contain native tokens",
            ),
            AuthError::UnexpectedAuthState => Self::operation(
                "INVALID_AUTHENTICATION_RESPONSE",
                "Your instance returned an unexpected sign-in response. Update Kaede and try again; if it continues, contact your instance administrator.",
                "the server returned an unexpected authentication state",
            ),
            AuthError::PasswordProtocolRequired => Self::local(
                "INVALID_PASSWORD_PROTOCOL",
                "This desktop flow cannot safely prepare password protection. Update Kaede and try again.",
            ),
            AuthError::InvalidPasswordProtocol => Self::local(
                "INVALID_PASSWORD_PROTOCOL",
                "This desktop flow prepared invalid password protection data. Update Kaede and try again.",
            ),
            AuthError::NotAuthenticated => Self::local(
                "NOT_AUTHENTICATED",
                "Your session is no longer available. Sign in again to continue.",
            ),
        }
    }
}

impl From<VoiceError> for NativeError {
    fn from(error: VoiceError) -> Self {
        match error {
            VoiceError::Api(error) => error.into(),
            error => {
                let message = error.user_message();
                let code = match &error {
                    VoiceError::Audio(_) => "VOICE_AUDIO_UNAVAILABLE",
                    VoiceError::LiveKit(_) => "VOICE_SERVICE_UNAVAILABLE",
                    VoiceError::Camera(_) | VoiceError::CameraWorker(_) | VoiceError::NoCamera => {
                        "CAMERA_UNAVAILABLE"
                    }
                    VoiceError::VoiceActivityDenied => "VOICE_ACTIVITY_NOT_ALLOWED",
                    VoiceError::EncryptionPolicyMismatch | VoiceError::EncryptionKeyMissing => {
                        "VOICE_E2EE_POLICY_MISMATCH"
                    }
                    VoiceError::CaptureThread(_) | VoiceError::ScreenWorker(_) => {
                        "SCREEN_CAPTURE_UNAVAILABLE"
                    }
                    VoiceError::ScreenAudio(_) => "SCREEN_AUDIO_UNAVAILABLE",
                    VoiceError::VideoSendBudget => "VIDEO_SEND_BUDGET",
                    VoiceError::Api(_) => unreachable!("API voice errors returned above"),
                };
                Self::operation(code, message, error)
            }
        }
    }
}

fn audio_device_error(code: &str, kind: &str, error: AudioError) -> NativeError {
    let message = match &error {
        AudioError::DeviceNotFound => format!(
            "The selected {kind} is no longer available. Choose another device and try again."
        ),
        AudioError::UnsupportedFormat(_) => format!(
            "The selected {kind} uses an audio format Kaede does not support. Choose another device and try again."
        ),
        AudioError::Backend(_) => format!(
            "Kaede could not access the selected {kind}. Check your system audio permissions and whether another app is using it, then try again."
        ),
    };
    NativeError::operation(code, message, error)
}

#[derive(Clone, Debug, Deserialize)]
struct NativeRequest {
    method: String,
    path: String,
    body: Option<Value>,
    if_match: Option<String>,
    #[serde(default)]
    headers: BTreeMap<String, String>,
}

#[derive(Debug, Default, PartialEq, Eq)]
struct NativeForwardHeaders {
    if_match: Option<String>,
    audit_log_reason: Option<String>,
}

fn native_forward_headers(request: &NativeRequest) -> Result<NativeForwardHeaders, NativeError> {
    let invalid = || {
        NativeError::local(
            "INVALID_NATIVE_HEADER",
            "The desktop client blocked an unsupported request header.",
        )
    };
    let mut forwarded = NativeForwardHeaders {
        if_match: request.if_match.clone(),
        audit_log_reason: None,
    };
    if forwarded
        .if_match
        .as_deref()
        .is_some_and(|value| HeaderValue::from_str(value).is_err())
    {
        return Err(invalid());
    }
    for (name, value) in &request.headers {
        if name.eq_ignore_ascii_case("if-match") {
            if HeaderValue::from_str(value).is_err()
                || forwarded
                    .if_match
                    .as_ref()
                    .is_some_and(|existing| existing != value)
            {
                return Err(invalid());
            }
            forwarded.if_match = Some(value.clone());
        } else if name.eq_ignore_ascii_case("x-audit-log-reason") {
            if forwarded.audit_log_reason.is_some()
                || value.len() > 512
                || HeaderValue::from_str(value).is_err()
            {
                return Err(invalid());
            }
            forwarded.audit_log_reason = Some(value.clone());
        } else {
            return Err(invalid());
        }
    }
    Ok(forwarded)
}

#[derive(Debug, Serialize)]
struct NativeResponse {
    status: u16,
    body: Value,
    headers: BTreeMap<String, String>,
}

#[derive(Debug, Serialize)]
struct NativeSessionBootstrap {
    instance: Option<String>,
    authenticated: bool,
}

#[derive(Debug, Deserialize)]
struct NativeUploadTicket {
    upload_url: String,
    content_type: String,
    size: u64,
    #[serde(default)]
    upload_headers: std::collections::HashMap<String, String>,
}

#[derive(Debug, Serialize)]
#[allow(clippy::struct_excessive_bools)]
struct PlatformInfo {
    locales: Vec<String>,
    native: bool,
    os: &'static str,
    arch: &'static str,
    native_voice: bool,
    native_notifications: bool,
    secure_credentials: bool,
}

#[derive(Debug, Serialize)]
struct NativeUpdateStatus {
    current_version: String,
    supported: bool,
    support_message: Option<&'static str>,
    available: bool,
    version: Option<String>,
    notes: Option<String>,
    published_at: Option<String>,
}

#[derive(Debug, Serialize)]
struct NativeTaskbarPinStatus {
    supported: bool,
    allowed: bool,
    pinned: bool,
}

#[derive(Debug, Serialize)]
struct NativeAutostartStatus {
    enabled: bool,
}

#[derive(Clone, Copy, Debug, Deserialize)]
#[serde(rename_all = "snake_case")]
enum VoiceControl {
    Mute,
    Unmute,
    Deafen,
    Undeafen,
    PushToTalkDown,
    PushToTalkUp,
    PriorityPushToTalkDown,
    PriorityPushToTalkUp,
    CameraOn,
    CameraOff,
    ScreenOn,
    ScreenOff,
}

struct NativeLanguageMenu {
    show: MenuItem<tauri::Wry>,
    leave_voice: MenuItem<tauri::Wry>,
    quit: MenuItem<tauri::Wry>,
}

#[derive(Deserialize)]
struct NativeMenuLabels {
    show: String,
    leave_voice: String,
    quit: String,
}

#[tauri::command]
#[allow(clippy::needless_pass_by_value)] // Tauri injects state and deserializes command arguments by value.
fn native_set_menu_language(
    menu: tauri::State<'_, NativeLanguageMenu>,
    labels: NativeMenuLabels,
) -> Result<(), NativeError> {
    for (item, text) in [
        (&menu.show, &labels.show),
        (&menu.leave_voice, &labels.leave_voice),
        (&menu.quit, &labels.quit),
    ] {
        if text.trim().is_empty() || text.len() > 512 || text.chars().any(char::is_control) {
            return Err(NativeError::local(
                "INVALID_LABEL",
                "Invalid translated menu label.",
            ));
        }
        item.set_text(text).map_err(|error| {
            NativeError::operation("MENU_LANGUAGE", "Could not update menu language.", error)
        })?;
    }
    Ok(())
}

#[tauri::command]
fn native_platform_info() -> PlatformInfo {
    PlatformInfo {
        locales: sys_locale::get_locales().collect(),
        native: true,
        os: std::env::consts::OS,
        arch: std::env::consts::ARCH,
        native_voice: true,
        native_notifications: true,
        secure_credentials: true,
    }
}

#[tauri::command]
#[allow(clippy::needless_pass_by_value)] // Tauri injects AppHandle command arguments by value.
fn native_autostart_status(app: AppHandle) -> Result<NativeAutostartStatus, NativeError> {
    let enabled = app.autolaunch().is_enabled().map_err(|error| {
        NativeError::operation(
            "AUTOSTART_STATUS_FAILED",
            "Kaede could not read the system sign-in startup setting.",
            error,
        )
    })?;
    Ok(NativeAutostartStatus { enabled })
}

#[tauri::command]
fn native_autostart_set(
    app: AppHandle,
    enabled: bool,
) -> Result<NativeAutostartStatus, NativeError> {
    let manager = app.autolaunch();
    let result = if enabled {
        manager.enable()
    } else {
        manager.disable()
    };
    result.map_err(|error| {
        NativeError::operation(
            "AUTOSTART_UPDATE_FAILED",
            "Kaede could not update the system sign-in startup setting.",
            error,
        )
    })?;
    native_autostart_status(app)
}

async fn check_desktop_update(
    app: &AppHandle,
    diagnostics: &diagnostics::DiagnosticsManager,
) -> Result<(NativeUpdateStatus, Option<tauri_plugin_updater::Update>), NativeError> {
    let mut status = NativeUpdateStatus {
        current_version: app.package_info().version.to_string(),
        supported: true,
        support_message: None,
        available: false,
        version: None,
        notes: None,
        published_at: None,
    };
    #[cfg(target_os = "linux")]
    if std::env::var_os("APPIMAGE").is_none() {
        status.supported = false;
        status.support_message = Some(
            "Automatic installation is available for the AppImage build. Package-manager installations should be updated through that package manager.",
        );
        return Ok((status, None));
    }
    let builder = app.updater_builder();
    #[cfg(target_os = "windows")]
    let builder = {
        let handle = app.clone();
        // Windows launches the installer after this hook and can still reject it.
        // Keep the windows and their resources alive until the plugin exits the process.
        builder.on_before_exit(move || {
            if let Some(tray) = handle.tray_by_id(MAIN_TRAY_ID) {
                let _ = tray.set_visible(false);
            }
            handle.state::<NativeState>().diagnostics.mark_clean_exit();
        })
    };
    let updater = builder
        .timeout(Duration::from_secs(30))
        .configure_client(|client| {
            // Stall detection also applies to the package download, independent of its size.
            client
                .connect_timeout(Duration::from_secs(15))
                .read_timeout(Duration::from_mins(1))
        })
        .build()
        .map_err(|error| {
            NativeError::operation(
                "UPDATE_CONFIGURATION_FAILED",
                "Kaede could not initialize its signed update checker.",
                error,
            )
        })?;
    let update = updater.check().await.map_err(|error| {
        diagnostics.record_native("system", "updater.check_failed", "warn", &json!({}));
        NativeError::operation(
            "UPDATE_CHECK_FAILED",
            "Kaede could not check GitHub Releases for updates. Check your connection and try again.",
            error,
        )
    })?;
    if let Some(update) = &update {
        status.available = true;
        status.version = Some(update.version.clone());
        status.notes.clone_from(&update.body);
        status.published_at = update.date.map(|date| date.to_string());
    }
    diagnostics.record_native(
        "system",
        "updater.checked",
        "info",
        &json!({"version": status.version}),
    );
    Ok((status, update))
}

#[tauri::command]
async fn native_update_check(
    app: AppHandle,
    state: State<'_, NativeState>,
) -> Result<NativeUpdateStatus, NativeError> {
    Ok(check_desktop_update(&app, &state.diagnostics).await?.0)
}

#[tauri::command]
async fn native_update_install(
    app: AppHandle,
    state: State<'_, NativeState>,
    expected_version: String,
) -> Result<NativeUpdateStatus, NativeError> {
    static INSTALL_LOCK: Mutex<()> = Mutex::const_new(());
    let _guard = INSTALL_LOCK.try_lock().map_err(|_| {
        NativeError::local("UPDATE_IN_PROGRESS", "An update is already in progress.")
    })?;
    let diagnostics = &state.diagnostics;
    diagnostics.record_native(
        "system",
        "updater.install_requested",
        "info",
        &json!({"version": expected_version}),
    );
    let (status, update) = check_desktop_update(&app, diagnostics).await?;
    if !status.supported {
        return Err(NativeError::local(
            "UPDATE_UNSUPPORTED_INSTALLATION",
            "This Linux installation is managed by a package manager. Update Kaede through that package manager, or use the AppImage build for in-app updates.",
        ));
    }
    // A release can be withdrawn or replaced between the offer and the user's click.
    let Some(update) = update.filter(|release| release.version == expected_version) else {
        return Ok(status);
    };
    diagnostics.record_native(
        "system",
        "updater.downloading",
        "info",
        &json!({"version": update.version}),
    );
    update
        .download_and_install(
            |_, _| {},
            || {
                diagnostics.record_native(
                    "system",
                    "updater.downloaded",
                    "info",
                    &json!({"version": update.version}),
                );
            },
        )
        .await
        .map_err(|error| {
            #[cfg(target_os = "windows")]
            {
                if let Some(tray) = app.tray_by_id(MAIN_TRAY_ID) {
                    let _ = tray.set_visible(true);
                }
                diagnostics.restore_session_after_failed_update();
            }
            diagnostics.record_native(
                "system",
                "updater.install_failed",
                "warn",
                &json!({"version": update.version}),
            );
            NativeError::operation(
                "UPDATE_INSTALL_FAILED",
                "Kaede could not download or install the signed update. Try again shortly.",
                error,
            )
        })?;
    app.restart();
}

#[cfg(target_os = "windows")]
fn windows_taskbar_manager() -> Result<windows::UI::Shell::TaskbarManager, NativeError> {
    use windows::UI::Shell::{ITaskbarManagerDesktopAppSupportStatics, TaskbarManager};

    windows::core::factory::<TaskbarManager, ITaskbarManagerDesktopAppSupportStatics>().map_err(
        |error| {
            NativeError::operation(
                "TASKBAR_PIN_UNAVAILABLE",
                "This Windows version does not support taskbar pin requests from desktop apps. You can right-click Kaede in the taskbar and choose Pin to taskbar.",
                error,
            )
        },
    )?;
    windows::UI::Shell::TaskbarManager::GetDefault().map_err(|error| {
        NativeError::operation(
            "TASKBAR_PIN_UNAVAILABLE",
            "Windows does not offer taskbar pinning to this installation. You can right-click Kaede in the taskbar and choose Pin to taskbar.",
            error,
        )
    })
}

#[cfg(target_os = "windows")]
#[tauri::command]
async fn native_taskbar_pin_status() -> Result<NativeTaskbarPinStatus, NativeError> {
    let manager = windows_taskbar_manager()?;
    let supported = manager.IsSupported().unwrap_or(false);
    let allowed = supported && manager.IsPinningAllowed().unwrap_or(false);
    let pinned = if supported {
        manager
            .IsCurrentAppPinnedAsync()
            .map_err(|error| {
                NativeError::operation(
                    "TASKBAR_PIN_STATUS_FAILED",
                    "Kaede could not read its Windows taskbar pin status.",
                    error,
                )
            })?
            .await
            .unwrap_or(false)
    } else {
        false
    };
    Ok(NativeTaskbarPinStatus {
        supported,
        allowed,
        pinned,
    })
}

#[cfg(not(target_os = "windows"))]
#[tauri::command]
async fn native_taskbar_pin_status() -> Result<NativeTaskbarPinStatus, NativeError> {
    Ok(NativeTaskbarPinStatus {
        supported: false,
        allowed: false,
        pinned: false,
    })
}

#[cfg(target_os = "windows")]
#[tauri::command]
async fn native_taskbar_pin_request(app: AppHandle) -> Result<NativeTaskbarPinStatus, NativeError> {
    let (sender, receiver) = oneshot::channel();
    let foreground_app = app.clone();
    app.run_on_main_thread(move || {
        show_main_window(&foreground_app);
        let operation = windows_taskbar_manager().and_then(|manager| {
            if !manager.IsSupported().unwrap_or(false)
                || !manager.IsPinningAllowed().unwrap_or(false)
            {
                return Err(NativeError::local(
                    "TASKBAR_PIN_NOT_ALLOWED",
                    "Windows is not allowing this app to request a taskbar pin. Right-click Kaede in the taskbar and choose Pin to taskbar.",
                ));
            }
            manager.RequestPinCurrentAppAsync().map_err(|error| {
                NativeError::operation(
                    "TASKBAR_PIN_FAILED",
                    "Windows could not open the taskbar pin confirmation. Right-click Kaede in the taskbar and choose Pin to taskbar.",
                    error,
                )
            })
        });
        let _ = sender.send(operation);
    })
    .map_err(|error| {
        NativeError::operation(
            "TASKBAR_PIN_FAILED",
            "Kaede could not bring its Windows taskbar pin request to the foreground.",
            error,
        )
    })?;
    let operation = receiver.await.map_err(|error| {
        NativeError::operation(
            "TASKBAR_PIN_FAILED",
            "Kaede could not start the Windows taskbar pin request.",
            error,
        )
    })??;
    let pinned = operation
        .await
        .map_err(|error| {
            NativeError::operation(
                "TASKBAR_PIN_FAILED",
                "Windows did not complete the taskbar pin request. You can pin Kaede from its taskbar context menu.",
                error,
            )
        })?;
    Ok(NativeTaskbarPinStatus {
        supported: true,
        allowed: true,
        pinned,
    })
}

#[cfg(not(target_os = "windows"))]
#[tauri::command]
async fn native_taskbar_pin_request(
    _app: AppHandle,
) -> Result<NativeTaskbarPinStatus, NativeError> {
    Err(NativeError::local(
        "TASKBAR_PIN_UNAVAILABLE",
        "Taskbar pinning is only available in the Windows desktop app.",
    ))
}

#[tauri::command]
async fn native_set_instance(
    instance: String,
    state: State<'_, NativeState>,
) -> Result<String, NativeError> {
    let domain = Domain::parse(instance).map_err(|error| {
        NativeError::operation(
            "INVALID_INSTANCE",
            "Enter a valid instance domain, such as chat.example.",
            error,
        )
    })?;
    if state
        .account
        .read()
        .await
        .as_ref()
        .is_some_and(|account| account.api.endpoint().domain() == &domain)
    {
        *state.instance.write().await = Some(domain.clone());
        return Ok(domain.to_string());
    }
    restore_known_account(&state, Some(&domain)).await?;
    Ok(domain.to_string())
}

#[tauri::command]
async fn native_restore_session(
    state: State<'_, NativeState>,
) -> Result<NativeSessionBootstrap, NativeError> {
    let current = state.account.read().await.clone();
    if let Some(account) = current
        && account.session.access_token().await.is_err()
    {
        close_account(&state, &account, false).await?;
    }
    let instance = restore_known_account(&state, None).await?;
    Ok(NativeSessionBootstrap {
        instance: instance.map(|domain| domain.to_string()),
        authenticated: state.account.read().await.is_some(),
    })
}

/// Only non-secret account metadata crosses the `WebView` boundary.
#[tauri::command]
async fn native_saved_accounts(state: State<'_, NativeState>) -> Result<Value, NativeError> {
    let registry = AccountRegistry::load(&state.paths).await.map_err(|error| {
        NativeError::operation(
            "ACCOUNT_REGISTRY_FAILED",
            "Could not read saved accounts.",
            error,
        )
    })?;
    let active = state
        .account
        .read()
        .await
        .as_ref()
        .map(|account| account.account_key.clone());
    Ok(json!({ "accounts": registry.accounts, "active": active }))
}

#[tauri::command]
async fn native_switch_account(
    state: State<'_, NativeState>,
    account_key: String,
) -> Result<String, NativeError> {
    let _restore = state.restore_lock.lock().await;
    let registry = AccountRegistry::load(&state.paths).await.map_err(|error| {
        NativeError::operation(
            "ACCOUNT_REGISTRY_FAILED",
            "Could not read saved accounts.",
            error,
        )
    })?;
    let known = registry
        .accounts
        .iter()
        .find(|account| account.account_key == account_key)
        .ok_or_else(|| {
            NativeError::local(
                "ACCOUNT_NOT_FOUND",
                "This saved account is no longer available. Sign in again.",
            )
        })?;
    let domain = Domain::parse(known.instance.clone()).map_err(|error| {
        NativeError::operation(
            "INVALID_STORED_INSTANCE",
            "This saved account has an invalid instance address.",
            error,
        )
    })?;
    let active = state.account.read().await.clone();
    let (api, session) =
        if let Some(active) = active.filter(|account| account.account_key == account_key) {
            // Reuse the active rotation lock; a second manager could reuse its token.
            (active.api.clone(), active.session.clone())
        } else {
            let api = ApiClient::new(
                InstanceEndpoint::production(domain.clone()).map_err(NativeError::from)?,
            )
            .map_err(NativeError::from)?;
            let session = new_session(api.clone(), known.account_key.clone());
            if !session.restore().await.map_err(NativeError::from)? {
                return Err(NativeError::local(
                    "ACCOUNT_SESSION_EXPIRED",
                    "This account needs to sign in again.",
                ));
            }
            (api, session)
        };
    // Validate and rotate before replacing the working account. Network failures
    // leave the current account and the saved credential available for retry.
    session.refresh().await.map_err(NativeError::from)?;
    remember_account(&state, &domain, &known.account_key, &known.label).await?;
    *state.pending_mfa.lock().await = None;
    activate_account(
        NativeAccount {
            pending_grants: Arc::default(),
            api,
            session,
            account_key,
        },
        &state,
    )
    .await?;
    *state.instance.write().await = Some(domain.clone());
    Ok(domain.to_string())
}

#[tauri::command]
async fn native_forget_account(
    state: State<'_, NativeState>,
    account_key: String,
) -> Result<(), NativeError> {
    let _restore = state.restore_lock.lock().await;
    if state
        .account
        .read()
        .await
        .as_ref()
        .is_some_and(|account| account.account_key == account_key)
    {
        return Err(NativeError::local(
            "ACCOUNT_ACTIVE",
            "Sign out of the active account in Settings.",
        ));
    }
    let registry = AccountRegistry::load(&state.paths).await.map_err(|error| {
        NativeError::operation(
            "ACCOUNT_REGISTRY_FAILED",
            "Could not read saved accounts.",
            error,
        )
    })?;
    if !registry
        .accounts
        .iter()
        .any(|account| account.account_key == account_key)
    {
        return Err(NativeError::local(
            "ACCOUNT_NOT_FOUND",
            "This saved account is no longer available.",
        ));
    }
    SystemCredentialVault
        .delete(&account_key)
        .await
        .map_err(|error| {
            NativeError::operation(
                "ACCOUNT_REMOVE_FAILED",
                "Could not remove the saved sign-in.",
                error,
            )
        })?;
    kaede_platform::cache_vault::forget(account_key.clone()).await;
    forget_account(&state, &account_key).await
}

/// Restore a known account without relying on `WebView` storage. The account
/// index contains no secrets; refresh credentials remain in the platform vault.
async fn restore_known_account(
    state: &NativeState,
    preferred: Option<&Domain>,
) -> Result<Option<Domain>, NativeError> {
    let _restore = state.restore_lock.lock().await;

    if let Some(account) = state.account.read().await.as_ref() {
        let active = account.api.endpoint().domain().clone();
        if preferred.is_none_or(|domain| domain == &active) {
            *state.instance.write().await = Some(active.clone());
            return Ok(Some(active));
        }
    }

    // Selecting another instance suspends the current in-memory connection,
    // but deliberately keeps its refresh credential in the OS vault so the
    // user can switch back without re-entering a password.
    if preferred.is_some() && state.account.write().await.take().is_some() {
        stop_account_gateway(state).await;
        leave_active_voice(state).await;
    }

    let registry = AccountRegistry::load(&state.paths).await.map_err(|error| {
        NativeError::operation(
            "ACCOUNT_REGISTRY_FAILED",
            "Kaede could not read your saved accounts. Restart the app and try again.",
            error,
        )
    })?;
    let known = match preferred {
        Some(domain) => registry
            .accounts
            .iter()
            .filter(|account| account.instance == domain.to_string())
            .max_by_key(|account| account.last_used_unix_ms),
        None => registry.most_recent(),
    };

    let domain = if let Some(known) = known {
        Domain::parse(known.instance.clone()).map_err(|error| {
            NativeError::operation(
                "INVALID_STORED_INSTANCE",
                "A saved account has an invalid instance address. Remove that saved account and sign in again.",
                error,
            )
        })?
    } else if let Some(domain) = preferred {
        domain.clone()
    } else {
        return Ok(None);
    };
    *state.instance.write().await = Some(domain.clone());

    if let Some(known) = known {
        let api = ApiClient::new(
            InstanceEndpoint::production(domain.clone()).map_err(NativeError::from)?,
        )
        .map_err(NativeError::from)?;
        let session = new_session(api.clone(), known.account_key.clone());
        match session.restore().await {
            Ok(true) => {
                activate_account(
                    NativeAccount {
                        pending_grants: Arc::default(),
                        api,
                        session,
                        account_key: known.account_key.clone(),
                    },
                    state,
                )
                .await?;
            }
            Ok(false) => {}
            Err(error) => {
                tracing::warn!(
                    %error,
                    account = %known.account_key,
                    "stored desktop session could not be restored"
                );
                return Err(error.into());
            }
        }
    }
    Ok(Some(domain))
}

async fn configured_api(
    state: &NativeState,
) -> Result<(ApiClient, Option<Arc<NativeAccount>>), NativeError> {
    if let Some(account) = state.account.read().await.as_ref() {
        return Ok((account.api.clone(), Some(account.clone())));
    }

    // A hard process restart can reach an API command before the WebView's
    // startup hook. Retry restoration whenever there is no active account,
    // including when the WebView already remembered the preferred instance.
    let preferred = state.instance.read().await.clone();
    restore_known_account(state, preferred.as_ref()).await?;
    if let Some(account) = state.account.read().await.as_ref() {
        return Ok((account.api.clone(), Some(account.clone())));
    }
    let domain = state
        .instance
        .read()
        .await
        .clone()
        .ok_or_else(|| NativeError::local("INSTANCE_REQUIRED", "Choose your home instance."))?;
    let endpoint = InstanceEndpoint::production(domain).map_err(NativeError::from)?;
    Ok((ApiClient::new(endpoint).map_err(NativeError::from)?, None))
}

async fn require_current_account(
    state: &NativeState,
    account: &Arc<NativeAccount>,
) -> Result<(), NativeError> {
    if state
        .account
        .read()
        .await
        .as_ref()
        .is_some_and(|active| Arc::ptr_eq(active, account))
    {
        Ok(())
    } else {
        Err(NativeError::local(
            "SESSION_CHANGED",
            "The signed-in account changed during this request.",
        ))
    }
}

fn new_session(api: ApiClient, account_key: String) -> Arc<NativeSession> {
    Arc::new(SessionManager::new(
        api,
        Arc::new(SystemCredentialVault),
        Arc::new(EmbeddedTurnstile),
        account_key,
    ))
}

async fn challenge_token(
    session: &NativeSession,
    action: &str,
) -> Result<Option<SecretString>, NativeError> {
    let config = session.config().await.map_err(NativeError::from)?;
    if !config.turnstile.enabled {
        return Ok(None);
    }
    let site_key = config.turnstile.site_key.ok_or_else(|| {
        NativeError::local(
            "TURNSTILE_MISCONFIGURED",
            "The instance challenge is misconfigured.",
        )
    })?;
    session
        .solve_turnstile(site_key, action, uuid::Uuid::new_v4().to_string())
        .await
        .map(Some)
        .map_err(NativeError::from)
}

async fn close_account(
    state: &NativeState,
    closing: &Arc<NativeAccount>,
    remote_logout: bool,
) -> Result<(), NativeError> {
    let mut active = state.account.write().await;
    if !active
        .as_ref()
        .is_some_and(|current| Arc::ptr_eq(current, closing))
    {
        return Ok(());
    }
    *active = None;
    stop_account_gateway(state).await;
    leave_active_voice(state).await;
    let credentials = if remote_logout {
        closing.session.logout().await
    } else {
        closing.session.clear_credentials().await
    };
    let registry = forget_account(state, &closing.account_key).await;
    credentials.map_err(NativeError::from)?;
    registry
}

async fn refresh_account(
    state: &NativeState,
    account: &Arc<NativeAccount>,
) -> Result<(), NativeError> {
    if let Err(error) = account.session.refresh().await {
        if account.session.access_token().await.is_err() {
            close_account(state, account, false).await?;
        }
        return Err(error.into());
    }
    Ok(())
}

async fn activate_account(account: NativeAccount, state: &NativeState) -> Result<(), NativeError> {
    let mut active = state.account.write().await;
    stop_account_gateway(state).await;
    leave_active_voice(state).await;
    start_account_gateway(&account, state).await;
    *active = Some(Arc::new(account));
    Ok(())
}

async fn stop_account_gateway(state: &NativeState) {
    if let Some(gateway) = state.gateway.write().await.take() {
        state.gateway_generation.fetch_add(1, Ordering::SeqCst);
        state.gateway_changed.notify_waiters();
        let _ = gateway.commands.send(GatewayCommand::Shutdown).await;
    }
}

async fn start_account_gateway(account: &NativeAccount, state: &NativeState) {
    let session = account.session.clone();
    let gateway = kaede_gateway::spawn(
        account.api.endpoint().gateway_url().clone(),
        move |refresh| {
            let session = session.clone();
            async move {
                if refresh {
                    session.refresh().await?;
                }
                session.access_token().await
            }
        },
    );
    start_gateway_forwarder(gateway, state, account.pending_grants.clone()).await;
}

async fn start_gateway_forwarder(
    gateway: GatewayHandle,
    state: &NativeState,
    pending_grants: PendingVoiceGrants,
) {
    let mut events = gateway.events;
    let generation = state.gateway_generation.fetch_add(1, Ordering::SeqCst) + 1;
    let (sender, receiver) = mpsc::unbounded_channel();
    *state.gateway.write().await = Some(NativeGateway {
        commands: gateway.commands,
        events: Arc::new(Mutex::new(receiver)),
        generation,
    });
    let status_sender = sender.clone();
    let mut status = gateway.status;
    tokio::spawn(async move {
        while status.changed().await.is_ok() {
            let value = json!({"native_status": &*status.borrow_and_update()});
            if status_sender.send(value).is_err() {
                break;
            }
        }
    });
    tokio::spawn(async move {
        while let Some(mut envelope) = events.recv().await {
            if envelope.t.as_deref() == Some("VOICE_TOKEN")
                && retain_native_grant(&pending_grants, &mut envelope.d["grant"], None).is_err()
            {
                continue;
            }
            if let Ok(value) = serde_json::to_value(envelope)
                && sender.send(value).is_err()
            {
                break;
            }
        }
    });
}

fn unix_time_millis() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis()
        .try_into()
        .unwrap_or(i64::MAX)
}

async fn remember_account(
    state: &NativeState,
    domain: &Domain,
    account_key: &str,
    label: &str,
) -> Result<(), NativeError> {
    let mut registry = AccountRegistry::load(&state.paths)
        .await
        .map_err(|error| {
            NativeError::operation(
                "ACCOUNT_REGISTRY_FAILED",
                "Kaede could not read your saved accounts. Your sign-in succeeded, but this account could not be added to the account chooser.",
                error,
            )
        })?;
    registry.remember(KnownAccount {
        instance: domain.to_string(),
        account_key: account_key.to_owned(),
        label: label.to_owned(),
        last_used_unix_ms: unix_time_millis(),
    });
    registry
        .save(&state.paths)
        .await
        .map_err(|error| {
            NativeError::operation(
                "ACCOUNT_REGISTRY_FAILED",
                "Your sign-in succeeded, but Kaede could not save this account in the account chooser. Check that the app can write to its settings directory.",
                error,
            )
        })
}

async fn forget_account(state: &NativeState, account_key: &str) -> Result<(), NativeError> {
    let mut registry = AccountRegistry::load(&state.paths).await.map_err(|error| {
        NativeError::operation(
            "ACCOUNT_REGISTRY_FAILED",
            "Kaede could not read your saved accounts. Restart the app and try signing out again.",
            error,
        )
    })?;
    registry.forget(account_key);
    registry
        .save(&state.paths)
        .await
        .map_err(|error| {
            NativeError::operation(
                "ACCOUNT_REGISTRY_FAILED",
                "You were signed out, but Kaede could not remove the account from the account chooser. Restart the app and remove it again.",
                error,
            )
        })
}

fn submitted_password_kdf_version(body: &Value) -> Result<u8, NativeError> {
    let Some(value) = body.get("password_kdf_version") else {
        return Err(NativeError::local(
            "INVALID_PASSWORD_PROTOCOL",
            "This Kaede client did not submit password protection metadata. Update the app and try again.",
        ));
    };
    match value.as_u64() {
        Some(2) => Ok(2),
        _ => Err(NativeError::local(
            "INVALID_PASSWORD_PROTOCOL",
            "This Kaede client submitted an unsupported password protection version. Update the app and try again.",
        )),
    }
}

fn submitted_derived_password(body: &Value) -> Result<&str, NativeError> {
    let password = body
        .get("password")
        .and_then(Value::as_str)
        .filter(|value| kaede_auth::validate_authentication_secret(value).is_ok());
    password.ok_or_else(|| {
        NativeError::local(
            "INVALID_PASSWORD_PROTOCOL",
            "This Kaede client did not prepare password protection correctly. Update the app and try again.",
        )
    })
}

fn validate_password_kdf(body: &Value, require_vault_salt: bool) -> Result<(), NativeError> {
    kaede_auth::validate_password_kdf(&body["password_kdf"], require_vault_salt)
        .map_err(NativeError::from)
}

fn validate_native_password_request(
    method: &str,
    path: &str,
    body: &Value,
) -> Result<(), NativeError> {
    let password_bearing = body.get("password").is_some();
    match (method, path) {
        ("POST", "auth/login" | "auth/email/change" | "auth/mfa/setup" | "auth/mfa/disable")
        | ("DELETE", "users/@me" | "users/@me/content") => {
            submitted_derived_password(body)?;
            submitted_password_kdf_version(body)?;
            if path == "auth/login" && body.get("password_upgrade").is_some() {
                return Err(NativeError::local(
                    "INVALID_PASSWORD_PROTOCOL",
                    "Password upgrades are not supported during sign-in. Reset the account password before trying again.",
                ));
            }
        }
        ("POST", "auth/register") => {
            submitted_derived_password(body)?;
            validate_password_kdf(body, true)?;
        }
        ("POST", "auth/password/reset") => {
            submitted_derived_password(body)?;
            validate_password_kdf(body, false)?;
        }
        _ if password_bearing => {
            return Err(NativeError::local(
                "INVALID_PASSWORD_PROTOCOL",
                "This Kaede client attempted to send password material through an unsupported route. Update the app and try again.",
            ));
        }
        _ => {}
    }
    Ok(())
}

async fn login_request(body: &Value, state: &NativeState) -> Result<Value, NativeError> {
    let identifier = body
        .get("identifier")
        .and_then(Value::as_str)
        .ok_or_else(|| NativeError::local("INVALID_LOGIN", "Enter your username or email."))?;
    let password = body
        .get("password")
        .and_then(Value::as_str)
        .ok_or_else(|| NativeError::local("INVALID_LOGIN", "Enter your password."))?;
    let domain = state
        .instance
        .read()
        .await
        .clone()
        .ok_or_else(|| NativeError::local("INSTANCE_REQUIRED", "Choose your home instance."))?;
    let api =
        ApiClient::new(InstanceEndpoint::production(domain.clone()).map_err(NativeError::from)?)
            .map_err(NativeError::from)?;
    let account_key = format!("{}@{}", identifier.trim().to_ascii_lowercase(), domain);
    let session = new_session(api.clone(), account_key.clone());
    let supplied = body
        .get("turnstile_token")
        .and_then(Value::as_str)
        .map(|value| SecretString::from(value.to_owned()));
    let password_kdf_version = submitted_password_kdf_version(body)?;
    if body.get("password_upgrade").is_some() {
        return Err(NativeError::local(
            "INVALID_PASSWORD_PROTOCOL",
            "Password upgrades are not supported during sign-in. Reset the account password before trying again.",
        ));
    }
    debug_assert_eq!(password_kdf_version, 2);
    let mut outcome = session
        .login_with_password_protocol(identifier, password, "Kaede Desktop", supplied.as_ref())
        .await
        .map_err(NativeError::from)?;
    if matches!(outcome, LoginOutcome::ChallengeRequired) {
        let token = challenge_token(&session, kaede_auth::LOGIN_ACTION).await?;
        outcome = session
            .login_with_password_protocol(identifier, password, "Kaede Desktop", token.as_ref())
            .await
            .map_err(NativeError::from)?;
    }
    match outcome {
        LoginOutcome::Authenticated => {
            let remembered_key = account_key.clone();
            activate_account(
                NativeAccount {
                    pending_grants: Arc::default(),
                    api,
                    session,
                    account_key,
                },
                state,
            )
            .await?;
            remember_account(state, &domain, &remembered_key, identifier).await?;
            Ok(json!({"mfa_required": false}))
        }
        LoginOutcome::MfaRequired(ticket) => {
            *state.pending_mfa.lock().await = Some(PendingMfa {
                api,
                session,
                account_key,
                ticket,
            });
            Ok(json!({"mfa_required": true, "mfa_ticket": "native-pending"}))
        }
        LoginOutcome::ChallengeRequired => Err(NativeError::local(
            "TURNSTILE_REQUIRED",
            "Verification is required to sign in.",
        )),
    }
}

async fn mfa_request(body: &Value, state: &NativeState) -> Result<Value, NativeError> {
    let code = body.get("code").and_then(Value::as_str).ok_or_else(|| {
        NativeError::local("MFA_CODE_REQUIRED", "Enter your authentication code.")
    })?;
    let mut pending_guard = state.pending_mfa.lock().await;
    let pending = pending_guard.as_ref().ok_or_else(|| {
        NativeError::local(
            "MFA_TICKET_INVALID",
            "Your sign-in attempt expired. Start sign-in again.",
        )
    })?;
    match pending
        .session
        .complete_mfa(&pending.ticket, code, "Kaede Desktop")
        .await
        .map_err(NativeError::from)?
    {
        LoginOutcome::Authenticated => {
            let pending = pending_guard.take().ok_or_else(|| {
                NativeError::local(
                    "MFA_TICKET_INVALID",
                    "Your sign-in attempt expired. Start sign-in again.",
                )
            })?;
            drop(pending_guard);
            let domain = pending.api.endpoint().domain().clone();
            let remembered_key = pending.account_key.clone();
            activate_account(
                NativeAccount {
                    pending_grants: Arc::default(),
                    api: pending.api,
                    session: pending.session,
                    account_key: pending.account_key,
                },
                state,
            )
            .await?;
            remember_account(state, &domain, &remembered_key, &remembered_key).await?;
            Ok(json!({"mfa_required": false}))
        }
        _ => Err(NativeError::local(
            "MFA_FAILED",
            "Authentication was not completed. Start sign-in again and retry your authentication code.",
        )),
    }
}

async fn register_request(body: &Value, state: &NativeState) -> Result<Value, NativeError> {
    let (api, _) = configured_api(state).await?;
    let session = new_session(api, "registration".to_owned());
    let username = body
        .get("username")
        .and_then(Value::as_str)
        .ok_or_else(|| NativeError::local("INVALID_REGISTRATION", "Enter a username."))?;
    let email = body.get("email").and_then(Value::as_str);
    let password = body
        .get("password")
        .and_then(Value::as_str)
        .ok_or_else(|| NativeError::local("INVALID_REGISTRATION", "Enter a password."))?;
    let password_kdf = body
        .get("password_kdf")
        .filter(|value| !value.is_null())
        .ok_or_else(|| {
            NativeError::local(
                "INVALID_PASSWORD_PROTOCOL",
                "This Kaede client did not prepare password protection metadata. Update the app and try again.",
            )
        })?;
    let challenge = challenge_token(&session, kaede_auth::REGISTER_ACTION).await?;
    let result = session
        .register_with_password_protocol(
            username,
            email,
            password,
            password_kdf,
            body.get("accepted_terms")
                .and_then(Value::as_bool)
                .unwrap_or(false),
            challenge.as_ref(),
        )
        .await
        .map_err(NativeError::from)?;
    serde_json::to_value(result).map_err(|error| {
        NativeError::operation(
            "INVALID_REGISTRATION_RESPONSE",
            "Your account was created, but Kaede could not read the confirmation. Try signing in.",
            error,
        )
    })
}

async fn generic_request(
    api: &ApiClient,
    request: &NativeRequest,
    headers: &NativeForwardHeaders,
) -> Result<NativeResponse, ApiClientError> {
    let method = Method::from_bytes(request.method.as_bytes())
        .map_err(|_| ApiClientError::InvalidEndpoint)?;
    let response = api
        .request_json_response(
            method,
            request.path.trim_start_matches('/'),
            request.body.as_ref(),
            headers.if_match.as_deref(),
            headers.audit_log_reason.as_deref(),
        )
        .await?;
    Ok(NativeResponse {
        status: response.status.as_u16(),
        body: response.body,
        headers: response.headers.into_iter().collect(),
    })
}

#[tauri::command]
async fn native_api_request(
    request: NativeRequest,
    state: State<'_, NativeState>,
) -> Result<NativeResponse, NativeError> {
    let path = request.path.trim_start_matches('/');
    let body = request.body.as_ref().unwrap_or(&Value::Null);
    let forwarded_headers = native_forward_headers(&request)?;
    // The native bridge is the last trusted boundary before network I/O. Do
    // not let an old or damaged bundled webview transmit literal passwords
    // while relying on the server to reject their malformed metadata.
    validate_native_password_request(&request.method, path, body)?;
    let special = match (request.method.as_str(), path) {
        ("POST", "auth/login") => Some(login_request(body, &state).await?),
        ("POST", "auth/mfa") => Some(mfa_request(body, &state).await?),
        ("POST", "auth/register") => Some(register_request(body, &state).await?),
        ("POST", "auth/refresh") => {
            let account = state.account.read().await.clone().ok_or_else(|| {
                NativeError::local(
                    "NOT_AUTHENTICATED",
                    "Your session is no longer available. Sign in again to continue.",
                )
            })?;
            refresh_account(&state, &account).await?;
            Some(json!({"status": "ok"}))
        }
        ("POST", "auth/logout") => {
            let closing = state.account.read().await.clone();
            if let Some(account) = closing {
                close_account(&state, &account, true).await?;
            }
            Some(json!({"status": "ok"}))
        }
        _ => {
            let (api, account) = configured_api(&state).await?;
            let response = generic_request(&api, &request, &forwarded_headers).await;
            if let Some(owner) = &account {
                require_current_account(&state, owner).await?;
            }
            let mut response = match response {
                Ok(response) => response,
                Err(ApiClientError::Server { status, error })
                    if status.as_u16() == 401 && error.code == "AUTHENTICATION_REQUIRED" =>
                {
                    let account = account.as_ref().ok_or_else(|| {
                        NativeError::local(
                            "NOT_AUTHENTICATED",
                            "Your session is no longer available. Sign in again to continue.",
                        )
                    })?;
                    refresh_account(&state, account).await?;
                    require_current_account(&state, account).await?;
                    let response = generic_request(&api, &request, &forwarded_headers).await;
                    require_current_account(&state, account).await?;
                    response.map_err(NativeError::from)?
                }
                Err(error) => return Err(error.into()),
            };
            if request.method == "POST"
                && path
                    .split('?')
                    .next()
                    .is_some_and(|route| route.trim_end_matches('/').ends_with("/voice/token"))
                || ["token", "room", "url", "connection_id"]
                    .iter()
                    .all(|key| response.body.get(*key).is_some())
            {
                let owner = account.as_ref().ok_or_else(|| {
                    NativeError::local("NOT_AUTHENTICATED", "Sign in before joining voice.")
                })?;
                retain_native_grant(
                    &owner.pending_grants,
                    &mut response.body,
                    body.get("routing").cloned(),
                )?;
            }
            if request.method == "DELETE"
                && path == "users/@me"
                && let Some(account) = account.as_ref()
            {
                close_account(&state, account, false).await?;
            }
            if path == "auth/config" {
                let mut body = response.body;
                if body.get("turnstile").is_some() {
                    body["native_challenge"] = body["turnstile"]["enabled"].clone();
                    body["turnstile"]["enabled"] = Value::Bool(false);
                }
                return Ok(NativeResponse { body, ..response });
            }
            return Ok(response);
        }
    };
    let value = special.unwrap_or(Value::Null);
    Ok(NativeResponse {
        status: 200,
        body: value,
        headers: BTreeMap::new(),
    })
}

const ATTACHMENT_SAVE_MAX_BYTES: usize = 100 * 1024 * 1024;
const NATIVE_MEDIA_MAX_BYTES: usize = 20 * 1024 * 1024;
const NATIVE_SOUNDBOARD_MAX_BYTES: usize = 512 * 1024;

#[derive(Debug)]
struct ValidatedSoundboardMedia {
    url: url::Url,
    network_policy: PublicDownloadPolicy,
}

fn validate_soundboard_media_url(
    value: &str,
    authority_domain: &str,
    media_origin: &str,
    configured_authority: &Domain,
    configured_origin: &url::Url,
) -> Result<ValidatedSoundboardMedia, NativeError> {
    let authority = Domain::parse(authority_domain).map_err(|_| {
        NativeError::local(
            "INVALID_SOUNDBOARD_SOURCE",
            "Kaede blocked a guild sound with an invalid source instance.",
        )
    })?;
    let url = url::Url::parse(value).map_err(|_| {
        NativeError::local(
            "INVALID_SOUNDBOARD_URL",
            "Kaede blocked an invalid guild sound link.",
        )
    })?;
    let expected_origin = url::Url::parse(media_origin).map_err(|_| {
        NativeError::local(
            "INVALID_SOUNDBOARD_ORIGIN",
            "Kaede blocked a guild sound with an invalid media origin.",
        )
    })?;
    let canonical_origin = expected_origin.origin().ascii_serialization();
    if url.scheme() != "https"
        || expected_origin.scheme() != "https"
        || expected_origin.path() != "/"
        || expected_origin.query().is_some()
        || expected_origin.fragment().is_some()
        || !expected_origin.username().is_empty()
        || expected_origin.password().is_some()
        || media_origin.trim_end_matches('/') != canonical_origin
        || url.origin().ascii_serialization() != canonical_origin
        || !url.username().is_empty()
        || url.password().is_some()
        || url.fragment().is_some()
    {
        return Err(NativeError::local(
            "UNSAFE_SOUNDBOARD_URL",
            "Kaede blocked a guild sound link from an unexpected media origin.",
        ));
    }
    let media_host = url.host_str().ok_or_else(|| {
        NativeError::local(
            "INVALID_SOUNDBOARD_URL",
            "Kaede blocked an invalid guild sound link.",
        )
    })?;
    let configured_host = configured_origin.host_str().unwrap_or_default();
    let configured_loopback = is_explicit_loopback_host(configured_host);
    let local_media_host = is_explicit_loopback_host(media_host);
    let authority_media_host = media_host == authority.as_str()
        || media_host
            .strip_suffix(authority.as_str())
            .is_some_and(|prefix| prefix.ends_with('.') && prefix.len() > 1);
    let allow_loopback_development = authority == *configured_authority
        && configured_loopback
        && local_media_host
        && (media_host == configured_host || authority_media_host);
    if local_media_host && !allow_loopback_development {
        return Err(NativeError::local(
            "UNSAFE_SOUNDBOARD_URL",
            "Kaede blocked a guild sound link that targets a local or private network.",
        ));
    }
    Ok(ValidatedSoundboardMedia {
        url,
        network_policy: if allow_loopback_development {
            PublicDownloadPolicy::LoopbackDevelopmentOnly
        } else {
            PublicDownloadPolicy::PublicOnly
        },
    })
}

fn is_explicit_loopback_host(value: &str) -> bool {
    value == "localhost"
        || value.ends_with(".localhost")
        || value
            .parse::<IpAddr>()
            .is_ok_and(|address| address.is_loopback())
}

fn valid_sha256(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || matches!(byte, b'a'..=b'f'))
}

fn private_interaction_attachment<'a>(parts: &[&'a str]) -> Option<&'a str> {
    let [
        "api",
        "v1",
        "interactions",
        interaction,
        "responses",
        response,
        "attachments",
        attachment,
        variant,
    ] = parts
    else {
        return None;
    };
    if !matches!(
        *variant,
        "original" | "thumbnail_128" | "thumbnail_512" | "thumbnail_1024" | "poster"
    ) {
        return None;
    }
    let canonical = |value: &str| {
        value
            .parse::<EntityRef>()
            .ok()
            .filter(|r| r.to_string() == value)
    };
    let owner = canonical(interaction)?.domain;
    (canonical(response)?.domain == owner && canonical(attachment)?.domain == owner)
        .then_some(*attachment)
}

fn validate_attachment_media_path(path: &str) -> Result<&str, NativeError> {
    if path.contains(['#', '\\']) || !path.starts_with('/') || path.starts_with("//") {
        return Err(NativeError::local(
            "INVALID_MEDIA_PATH",
            "This media link is invalid. Ask the sender to upload the file again.",
        ));
    }
    if validate_history_media_path(path) {
        return Ok(path.trim_start_matches('/'));
    }
    if path.contains('?') {
        return Err(NativeError::local(
            "INVALID_MEDIA_PATH",
            "This media link is invalid. Ask the sender to upload the file again.",
        ));
    }
    let parts = path.trim_start_matches('/').split('/').collect::<Vec<_>>();
    if private_interaction_attachment(&parts).is_some() {
        return Ok(path.trim_start_matches('/'));
    }
    let ["media", domain, id, variant] = parts.as_slice() else {
        return Err(NativeError::local(
            "INVALID_MEDIA_PATH",
            "This media link is invalid. Ask the sender to upload the file again.",
        ));
    };
    Domain::parse(domain).map_err(|_| {
        NativeError::local(
            "INVALID_MEDIA_PATH",
            "This media link contains an invalid instance address. Ask the sender to upload the file again.",
        )
    })?;
    let numeric_id = id.parse::<u64>().map_err(|_| {
        NativeError::local(
            "INVALID_MEDIA_PATH",
            "This media link contains an invalid file identifier. Ask the sender to upload the file again.",
        )
    })?;
    if numeric_id == 0 || numeric_id > i64::MAX as u64 || numeric_id.to_string() != *id {
        return Err(NativeError::local(
            "INVALID_MEDIA_PATH",
            "This media link contains an invalid file identifier. Ask the sender to upload the file again.",
        ));
    }
    if !matches!(
        *variant,
        "original" | "thumbnail_128" | "thumbnail_512" | "thumbnail_1024" | "poster" | "h264"
    ) {
        return Err(NativeError::local(
            "INVALID_MEDIA_PATH",
            "This media preview is unavailable. Open the original file or ask the sender to upload it again.",
        ));
    }
    Ok(path.trim_start_matches('/'))
}

fn validate_history_media_path(path: &str) -> bool {
    let Some((route, query)) = path.split_once('?') else {
        return false;
    };
    let parts = route.trim_start_matches('/').split('/').collect::<Vec<_>>();
    let [
        "api",
        "v1",
        "dms",
        conversation,
        "history-media",
        message,
        attachment,
        variant,
    ] = parts.as_slice()
    else {
        return false;
    };
    if conversation.parse::<EntityRef>().is_err()
        || message.parse::<EntityRef>().is_err()
        || attachment.parse::<EntityRef>().is_err()
        || !matches!(
            *variant,
            "original" | "thumbnail_128" | "thumbnail_512" | "thumbnail_1024" | "poster" | "h264"
        )
    {
        return false;
    }
    let pairs = url::form_urlencoded::parse(query.as_bytes()).collect::<Vec<_>>();
    if pairs.len() != 2 {
        return false;
    }
    let expires = pairs
        .iter()
        .find(|(key, _)| key == "expires")
        .map(|(_, value)| value.as_ref());
    let token = pairs
        .iter()
        .find(|(key, _)| key == "token")
        .map(|(_, value)| value.as_ref());
    expires.is_some_and(|value| {
        !value.is_empty()
            && value.bytes().all(|byte| byte.is_ascii_digit())
            && value.parse::<u64>().is_ok_and(|timestamp| timestamp > 0)
    }) && token.is_some_and(|value| {
        (40..=48).contains(&value.len())
            && value
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_'))
    })
}

fn attachment_ref_for_media_path(path: &str) -> Option<String> {
    let route = path.split('?').next()?;
    let parts = route.trim_start_matches('/').split('/').collect::<Vec<_>>();
    let reference = match parts.as_slice() {
        ["media", domain, id, _] => format!("{id}@{domain}"),
        ["api", "v1", "dms", _, "history-media", _, attachment, _] => attachment.to_string(),
        _ => private_interaction_attachment(&parts)?.to_owned(),
    };
    reference
        .parse::<EntityRef>()
        .ok()
        .map(|value| value.to_string())
}

#[tauri::command]
async fn native_revoke_media(
    attachment_refs: Vec<String>,
    released_attachment_refs: Option<Vec<String>>,
    state: State<'_, NativeState>,
) -> Result<(), NativeError> {
    let released = released_attachment_refs.unwrap_or_default();
    if attachment_refs.len() + released.len() > 10_000
        || attachment_refs
            .iter()
            .chain(&released)
            .any(|value| value.parse::<EntityRef>().is_err())
    {
        return Err(NativeError::local(
            "INVALID_MEDIA_REVOCATION",
            "Invalid media safety update.",
        ));
    }
    let account = state
        .account
        .read()
        .await
        .clone()
        .ok_or_else(|| NativeError::local("NOT_AUTHENTICATED", "Sign in to continue."))?;
    let mut revoked = state.revoked_media.write().await;
    let refs = revoked.entry(account.account_key.clone()).or_default();
    for reference in released {
        refs.remove(&reference);
    }
    refs.extend(attachment_refs);
    Ok(())
}

async fn require_available_media(
    state: &NativeState,
    account: &str,
    attachment: &str,
) -> Result<(), NativeError> {
    if state
        .revoked_media
        .read()
        .await
        .get(account)
        .is_some_and(|refs| refs.contains(attachment))
    {
        return Err(NativeError::local(
            "CONTENT_UNAVAILABLE",
            "This attachment is unavailable for safety reasons.",
        ));
    }
    Ok(())
}

fn validate_link_preview_media_path(path: &str) -> Option<&str> {
    if path.contains(['?', '#', '\\']) || !path.starts_with('/') || path.starts_with("//") {
        return None;
    }
    let trimmed = path.trim_start_matches('/');
    let parts = trimmed.split('/').collect::<Vec<_>>();
    let ["api", "v1", "link-previews", "media", token] = parts.as_slice() else {
        return None;
    };
    (token.len() == 48
        && token
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f')))
    .then_some(trimmed)
}

#[tauri::command]
async fn native_cache_seed(
    window: tauri::WebviewWindow,
    generation: String,
    state: State<'_, NativeState>,
) -> Result<Response, &'static str> {
    if window.label() != "main" {
        return Err("Cache unavailable");
    }
    let id = uuid::Uuid::parse_str(&generation).map_err(|_| "Invalid cache generation")?;
    let account = state
        .account
        .read()
        .await
        .clone()
        .ok_or("Sign in to continue")?;
    let seed = kaede_platform::cache_vault::seed(account.account_key.clone(), *id.as_bytes())
        .await
        .ok_or("Cache unavailable")?;
    if !state
        .account
        .read()
        .await
        .as_ref()
        .is_some_and(|current| Arc::ptr_eq(current, &account))
    {
        return Err("Session changed");
    }
    Ok(Response::new(seed))
}

#[tauri::command]
#[allow(clippy::needless_pass_by_value)] // Tauri injects AppHandle by value.
fn native_cache_free_bytes(app: AppHandle) -> Option<u64> {
    let directory = app.path().app_local_data_dir().ok()?;
    // The WebView can request a budget before the first local app file exists.
    let existing = directory.ancestors().find(|path| path.is_dir())?;
    fs2::available_space(existing).ok()
}

#[tauri::command]
async fn native_media_request(
    path: String,
    range: Option<[usize; 2]>,
    state: State<'_, NativeState>,
) -> Result<Response, NativeError> {
    let (path, attachment) = if let Some(preview_path) = validate_link_preview_media_path(&path) {
        (preview_path, None)
    } else {
        let validated = validate_attachment_media_path(&path)?;
        let attachment = attachment_ref_for_media_path(validated).ok_or_else(|| {
            NativeError::local("INVALID_MEDIA_PATH", "This media link is invalid.")
        })?;
        (validated, Some(attachment))
    };
    let account = state
        .account
        .read()
        .await
        .clone()
        .ok_or_else(|| NativeError::local("NOT_AUTHENTICATED", "Sign in to continue."))?;
    if let Some(attachment) = attachment.as_deref() {
        require_available_media(&state, &account.account_key, attachment).await?;
    }
    let max_bytes = if path
        .split('?')
        .next()
        .is_some_and(|route| route.ends_with("/original") || route.ends_with("/h264"))
    {
        ATTACHMENT_SAVE_MAX_BYTES
    } else {
        NATIVE_MEDIA_MAX_BYTES
    };
    let bytes = match account.api.get_root_range(path, max_bytes, range).await {
        Ok(bytes) => bytes,
        Err(ApiClientError::Server { status, .. }) if status.as_u16() == 401 => {
            require_current_account(&state, &account).await?;
            refresh_account(&state, &account).await?;
            require_current_account(&state, &account).await?;
            account
                .api
                .get_root_range(path, max_bytes, range)
                .await
                .map_err(NativeError::from)?
        }
        Err(error) => return Err(error.into()),
    };
    if let Some(attachment) = attachment.as_deref() {
        require_available_media(&state, &account.account_key, attachment).await?;
    }
    require_current_account(&state, &account).await?;
    Ok(Response::new(bytes.to_vec()))
}

#[tauri::command]
async fn native_tracker_image(
    channel_ref: EntityRef,
    attachment_id: EntityRef,
    state: State<'_, NativeState>,
) -> Result<Response, NativeError> {
    let account = state
        .account
        .read()
        .await
        .clone()
        .ok_or_else(|| NativeError::local("NOT_AUTHENTICATED", "Sign in to continue."))?;
    // Resolve a fresh capability through the board's access checks. Never accept
    // a download URL from the webview or send session credentials to storage.
    let response = native_api_request(
        NativeRequest {
            method: "POST".into(),
            path: format!("channels/{channel_ref}/tracker/attachments/read"),
            body: Some(json!({ "attachment_id": attachment_id })),
            if_match: None,
            headers: BTreeMap::new(),
        },
        state.clone(),
    )
    .await?;
    require_current_account(&state, &account).await?;
    let url = response
        .body
        .get("url")
        .and_then(Value::as_str)
        .and_then(|value| url::Url::parse(value).ok())
        .filter(|url| {
            url.scheme() == "https" && url.username().is_empty() && url.password().is_none()
        })
        .ok_or_else(|| NativeError::local("INVALID_MEDIA_URL", "Invalid task image link."))?;
    let bytes = account
        .api
        .get_public_bytes_no_redirect(
            &url,
            ATTACHMENT_SAVE_MAX_BYTES,
            PublicDownloadPolicy::PublicOnly,
        )
        .await
        .map_err(NativeError::from)?;
    require_current_account(&state, &account).await?;
    Ok(Response::new(bytes.to_vec()))
}

#[tauri::command]
async fn native_soundboard_media(
    url: String,
    authority_domain: String,
    media_origin: String,
    expected_sha256: String,
    state: State<'_, NativeState>,
) -> Result<Response, NativeError> {
    if !valid_sha256(&expected_sha256) {
        return Err(NativeError::local(
            "INVALID_SOUNDBOARD_DIGEST",
            "Kaede blocked a guild sound with invalid integrity information.",
        ));
    }
    let (api, _) = configured_api(&state).await?;
    let configured_origin = api.endpoint().public_origin();
    let target = validate_soundboard_media_url(
        &url,
        &authority_domain,
        &media_origin,
        api.endpoint().domain(),
        &configured_origin,
    )?;
    let bytes = tokio::time::timeout(
        Duration::from_secs(10),
        api.get_public_bytes_no_redirect(
            &target.url,
            NATIVE_SOUNDBOARD_MAX_BYTES,
            target.network_policy,
        ),
    )
    .await
    .map_err(|error| {
        NativeError::operation(
            "SOUNDBOARD_DOWNLOAD_TIMEOUT",
            "The guild sound download timed out. Ask someone to play it again.",
            error,
        )
    })?
    .map_err(|error| {
        NativeError::operation(
            "SOUNDBOARD_DOWNLOAD_FAILED",
            "The guild sound could not be downloaded safely. Ask someone to play it again.",
            error,
        )
    })?;
    if bytes.is_empty() {
        return Err(NativeError::local(
            "EMPTY_SOUNDBOARD_MEDIA",
            "The guild sound response was empty.",
        ));
    }
    let actual_sha256 = format!("{:x}", Sha256::digest(&bytes));
    if actual_sha256 != expected_sha256 {
        return Err(NativeError::local(
            "SOUNDBOARD_INTEGRITY_FAILED",
            "Kaede blocked a guild sound that failed its integrity check.",
        ));
    }
    Ok(Response::new(bytes.to_vec()))
}

fn attachment_save_payload(payload: &[u8]) -> Option<(&str, &[u8])> {
    let length = u32::from_le_bytes(payload.get(..4)?.try_into().ok()?) as usize;
    if !(1..=4096).contains(&length) {
        return None;
    }
    let filename = std::str::from_utf8(payload.get(4..4 + length)?).ok()?;
    let filename = filename.rsplit(['/', '\\']).next()?;
    if filename.is_empty() || matches!(filename, "." | "..") || filename.contains('\0') {
        return None;
    }
    let bytes = payload.get(4 + length..)?;
    (bytes.len() <= ATTACHMENT_SAVE_MAX_BYTES).then_some((filename, bytes))
}

fn invoke_body_bytes(body: &InvokeBody) -> Option<Cow<'_, [u8]>> {
    match body {
        InvokeBody::Raw(payload) => Some(Cow::Borrowed(payload.as_slice())),
        InvokeBody::Json(Value::Array(items)) => {
            let mut bytes = Vec::with_capacity(items.len());
            for item in items {
                let value = item.as_u64()?;
                let byte = u8::try_from(value).ok()?;
                bytes.push(byte);
            }
            Some(Cow::Owned(bytes))
        }
        InvokeBody::Json(_) => None,
    }
}

#[tauri::command]
async fn native_save_attachment(
    window: tauri::WebviewWindow,
    request: Request<'_>,
) -> Result<(), NativeError> {
    static SAVE_LOCK: Mutex<()> = Mutex::const_new(());
    let _guard = SAVE_LOCK.try_lock().map_err(|_| {
        NativeError::local("SAVE_IN_PROGRESS", "Finish saving the current file first.")
    })?;
    let payload = invoke_body_bytes(request.body()).ok_or_else(|| {
        NativeError::local(
            "INVALID_SAVE_BODY",
            "Kaede could not read the file to save.",
        )
    })?;
    let (filename, bytes) = attachment_save_payload(&payload).ok_or_else(|| {
        NativeError::local(
            "INVALID_SAVE_BODY",
            "Kaede could not read the file to save.",
        )
    })?;
    let mut dialog = rfd::AsyncFileDialog::new()
        .set_parent(&window)
        .set_title("Save As")
        .set_file_name(filename);
    if let Ok(directory) = window.app_handle().path().download_dir() {
        dialog = dialog.set_directory(directory);
    }
    let Some(file) = dialog.save_file().await else {
        return Ok(());
    };
    file.write(bytes).await.map_err(|error| {
        NativeError::operation(
            "SAVE_FAILED",
            "Kaede could not save the file. Check the destination and try again.",
            error,
        )
    })
}

fn parse_native_upload_payload(
    body: &InvokeBody,
) -> Result<(NativeUploadTicket, Bytes), NativeError> {
    let payload = invoke_body_bytes(body).ok_or_else(|| {
        NativeError::local(
            "INVALID_UPLOAD_BODY",
            "Kaede could not read the selected file. Select it again and retry the upload.",
        )
    })?;
    let length_bytes: [u8; 4] = payload
        .get(..4)
        .and_then(|value| value.try_into().ok())
        .ok_or_else(|| {
            NativeError::local(
                "INVALID_UPLOAD_BODY",
                "Upload instructions are missing. Select the file again and retry.",
            )
        })?;
    let ticket_length = u32::from_le_bytes(length_bytes) as usize;
    let ticket_end = 4_usize.checked_add(ticket_length).ok_or_else(|| {
        NativeError::local(
            "INVALID_UPLOAD_BODY",
            "The upload instructions are invalid. Select the file again and retry.",
        )
    })?;
    let ticket: NativeUploadTicket =
        serde_json::from_slice(payload.get(4..ticket_end).ok_or_else(|| {
            NativeError::local(
                "INVALID_UPLOAD_BODY",
                "The upload instructions are incomplete. Select the file again and retry.",
            )
        })?)
        .map_err(|error| {
            NativeError::operation(
                "INVALID_UPLOAD_BODY",
                "Kaede could not read the upload instructions. Select the file again and retry.",
                error,
            )
        })?;
    let bytes = payload.get(ticket_end..).ok_or_else(|| {
        NativeError::local(
            "INVALID_UPLOAD_BODY",
            "Kaede could not read the complete file. Select it again and retry the upload.",
        )
    })?;
    Ok((ticket, Bytes::copy_from_slice(bytes)))
}

#[tauri::command]
async fn native_upload_object(
    request: Request<'_>,
    state: State<'_, NativeState>,
) -> Result<(), NativeError> {
    let (ticket, bytes) = parse_native_upload_payload(request.body())?;
    let url = url::Url::parse(&ticket.upload_url).map_err(|error| {
        NativeError::operation(
            "INVALID_UPLOAD_URL",
            "The upload link is invalid or expired. Select the file again to request a new link.",
            error,
        )
    })?;
    let (api, _) = configured_api(&state).await?;
    api.upload_presigned(
        url,
        &ticket.content_type,
        ticket.size,
        &ticket.upload_headers,
        bytes,
    )
    .await
    .map_err(NativeError::from)
}

#[tauri::command]
async fn native_gateway_next(
    attach: Option<bool>,
    state: State<'_, NativeState>,
) -> Result<Option<Value>, NativeError> {
    let active = state.account.read().await;
    let account = active
        .as_ref()
        .ok_or_else(|| NativeError::local("NOT_AUTHENTICATED", "Sign in to continue."))?;
    if account.session.access_token().await.is_err() {
        let closing = account.clone();
        drop(active);
        close_account(&state, &closing, false).await?;
        return Err(NativeError::local(
            "NOT_AUTHENTICATED",
            "Sign in to continue.",
        ));
    }
    if attach == Some(true) {
        let mut attached = state.attached_gateway.lock().await;
        if *attached == Some(state.gateway_generation.load(Ordering::SeqCst)) {
            // A replacement WebView needs its own READY with a fresh account snapshot.
            stop_account_gateway(&state).await;
            start_account_gateway(account, &state).await;
        }
        *attached = Some(state.gateway_generation.load(Ordering::SeqCst));
    }
    let gateway = state.gateway.read().await.clone().ok_or_else(|| {
        NativeError::local("GATEWAY_DISCONNECTED", "Live updates are reconnecting.")
    })?;
    drop(active);
    Ok(next_account_gateway_event(
        &gateway.events,
        &state.gateway_generation,
        &state.gateway_changed,
        gateway.generation,
    )
    .await)
}

async fn next_account_gateway_event(
    receiver: &Mutex<mpsc::UnboundedReceiver<Value>>,
    current_generation: &AtomicU64,
    account_changed: &Notify,
    generation: u64,
) -> Option<Value> {
    let changed = account_changed.notified();
    let mut receiver = receiver.lock().await;
    if generation != current_generation.load(Ordering::SeqCst) {
        return None;
    }
    // Each gateway has its own queue. Discard a completed poll if the account changed.
    tokio::select! {
        biased;
        () = changed => None,
        result = tokio::time::timeout(Duration::from_secs(25), receiver.recv()) => {
            if generation == current_generation.load(Ordering::SeqCst) {
                result.ok().flatten()
            } else {
                None
            }
        }
    }
}

#[tauri::command]
async fn native_gateway_command(
    command: String,
    payload: Value,
    state: State<'_, NativeState>,
) -> Result<(), NativeError> {
    let command = decode_gateway_command(&command, &payload)?;
    let gateway = state.gateway.read().await.clone().ok_or_else(|| {
        NativeError::local(
            "GATEWAY_DISCONNECTED",
            "Realtime updates are offline. Check your connection and wait for Kaede to reconnect.",
        )
    })?;
    gateway.commands.send(command)
        .await
        .map_err(|_| {
            NativeError::local(
                "GATEWAY_DISCONNECTED",
                "Realtime updates disconnected before this action was sent. Wait for Kaede to reconnect and try again.",
            )
        })
}

fn decode_gateway_command(command: &str, payload: &Value) -> Result<GatewayCommand, NativeError> {
    let decoded = match command {
        "presence" => GatewayCommand::Presence {
            status: payload
                .get("status")
                .and_then(Value::as_str)
                .unwrap_or("online")
                .to_owned(),
            custom_status: payload
                .get("custom_status")
                .and_then(Value::as_str)
                .map(ToOwned::to_owned),
        },
        "request_members" => GatewayCommand::RequestMembers {
            guild_id: required_string(payload, "guild_id")?,
            guild_domain: required_string(payload, "guild_domain")?,
            query: payload
                .get("query")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_owned(),
            limit: u16::try_from(
                payload
                    .get("limit")
                    .and_then(Value::as_u64)
                    .unwrap_or(100)
                    .min(100),
            )
            .unwrap_or(100),
        },
        "subscribe_members" => GatewayCommand::SubscribeMemberList {
            guild_id: required_string(payload, "guild_id")?,
            guild_domain: required_string(payload, "guild_domain")?,
            ranges: serde_json::from_value(payload.get("ranges").cloned().unwrap_or_default())
                .map_err(|error| {
                    NativeError::operation(
                        "INVALID_GATEWAY_COMMAND",
                        "Kaede could not request the member list. Close and reopen the guild, then try again.",
                        error,
                    )
                })?,
        },
        "request_channel_info" => {
            let fields = required_channel_info_fields(payload)?;
            let (guild_id, guild_domain) = canonical_gateway_guild(payload)?;
            GatewayCommand::RequestChannelInfo {
                guild_id,
                guild_domain,
                fields,
            }
        }
        "request_soundboard_sounds" => GatewayCommand::RequestSoundboardSounds {
            guilds: required_gateway_guilds(payload)?,
        },
        "voice_state" => {
            required_gateway_object(
                payload,
                &["self_mute", "self_deaf"],
                "The voice state was invalid. Try those voice controls again.",
            )?;
            GatewayCommand::VoiceState {
                self_mute: required_gateway_bool(
                    payload,
                    "self_mute",
                    "The microphone state was invalid. Try that voice control again.",
                )?,
                self_deaf: required_gateway_bool(
                    payload,
                    "self_deaf",
                    "The deafen state was invalid. Try that voice control again.",
                )?,
            }
        }
        _ => {
            return Err(NativeError::local(
                "INVALID_GATEWAY_COMMAND",
                "This realtime action is not supported by this version of Kaede. Update the app and try again.",
            ));
        }
    };
    Ok(decoded)
}

fn required_gateway_guilds(payload: &Value) -> Result<Vec<(String, String)>, NativeError> {
    required_gateway_object(
        payload,
        &["guilds"],
        "The soundboard guild list was invalid.",
    )?;
    let guilds = payload
        .get("guilds")
        .and_then(Value::as_array)
        .filter(|guilds| (1..=100).contains(&guilds.len()))
        .ok_or_else(|| {
            NativeError::local(
                "INVALID_GATEWAY_COMMAND",
                "The soundboard guild list was invalid.",
            )
        })?;
    let mut seen = BTreeSet::new();
    guilds
        .iter()
        .map(|guild| {
            let parsed = required_gateway_guild(guild)?;
            if !seen.insert(format!("{}@{}", parsed.0, parsed.1)) {
                return Err(NativeError::local(
                    "INVALID_GATEWAY_COMMAND",
                    "The soundboard guild list contained a duplicate guild.",
                ));
            }
            Ok(parsed)
        })
        .collect()
}

fn required_channel_info_fields(payload: &Value) -> Result<Vec<String>, NativeError> {
    required_gateway_object(
        payload,
        &["guild_id", "guild_domain", "fields"],
        "The live voice channel information request was invalid.",
    )?;
    let fields = payload
        .get("fields")
        .and_then(Value::as_array)
        .filter(|fields| (1..=2).contains(&fields.len()))
        .ok_or_else(|| {
            NativeError::local(
                "INVALID_GATEWAY_COMMAND",
                "The live voice channel information fields were invalid.",
            )
        })?;
    let mut seen = BTreeSet::new();
    let mut rendered = Vec::with_capacity(fields.len());
    for field in fields {
        let Some(field) = field.as_str() else {
            return Err(NativeError::local(
                "INVALID_GATEWAY_COMMAND",
                "The live voice channel information fields were invalid.",
            ));
        };
        if !matches!(field, "status" | "voice_start_time") || !seen.insert(field) {
            return Err(NativeError::local(
                "INVALID_GATEWAY_COMMAND",
                "The live voice channel information fields were invalid.",
            ));
        }
        rendered.push(field.to_owned());
    }
    Ok(rendered)
}

fn required_gateway_guild(payload: &Value) -> Result<(String, String), NativeError> {
    required_gateway_object(
        payload,
        &["guild_id", "guild_domain"],
        "The gateway guild reference was invalid.",
    )?;
    canonical_gateway_guild(payload)
}

fn canonical_gateway_guild(payload: &Value) -> Result<(String, String), NativeError> {
    let id = required_string(payload, "guild_id")?;
    let domain = required_string(payload, "guild_domain")?;
    let wire = format!("{id}@{domain}");
    let guild = EntityRef::from_str(&wire).map_err(|_| {
        NativeError::local(
            "INVALID_GATEWAY_COMMAND",
            "The gateway guild reference was invalid.",
        )
    })?;
    if guild.to_string() != wire {
        return Err(NativeError::local(
            "INVALID_GATEWAY_COMMAND",
            "The gateway guild reference was not canonical.",
        ));
    }
    Ok((guild.id.to_string(), guild.domain.to_string()))
}

fn required_gateway_object<'a>(
    payload: &'a Value,
    keys: &[&str],
    message: &str,
) -> Result<&'a serde_json::Map<String, Value>, NativeError> {
    payload
        .as_object()
        .filter(|object| {
            object.len() == keys.len() && keys.iter().all(|key| object.contains_key(*key))
        })
        .ok_or_else(|| NativeError::local("INVALID_GATEWAY_COMMAND", message))
}

fn required_gateway_bool(payload: &Value, key: &str, message: &str) -> Result<bool, NativeError> {
    payload
        .get(key)
        .and_then(Value::as_bool)
        .ok_or_else(|| NativeError::local("INVALID_GATEWAY_COMMAND", message))
}

fn required_string(value: &Value, key: &str) -> Result<String, NativeError> {
    let label = match key {
        "guild_id" | "guild_domain" => "guild information",
        _ => "required information",
    };
    value
        .get(key)
        .and_then(Value::as_str)
        .map(ToOwned::to_owned)
        .ok_or_else(|| {
            NativeError::local(
                "INVALID_NATIVE_ARGUMENT",
                format!(
                    "Kaede could not complete this action because {label} is missing. Reopen this screen and try again."
                ),
            )
        })
}

fn configured_hotkey(
    configured: Option<&str>,
    code: &str,
    label: &str,
) -> Result<Option<RegisteredHotkey>, NativeError> {
    let Some(configured) = configured.map(str::trim).filter(|value| !value.is_empty()) else {
        return Ok(None);
    };
    let shortcut = Shortcut::from_str(configured).map_err(|error| {
        NativeError::operation(
            code,
            format!("That {label} shortcut is invalid. Enter one key with optional modifier keys."),
            error,
        )
    })?;
    #[cfg(target_os = "windows")]
    if windows_hotkeys::key_to_vk(&shortcut.key).is_none() {
        return Err(NativeError::local(
            code,
            "That key is not supported as a voice shortcut.",
        ));
    }
    Ok(Some(RegisteredHotkey {
        configured: configured.to_owned(),
        shortcut,
    }))
}

fn hotkey_status(registration: &HotkeyRegistration) -> String {
    let status = |registered: Option<&RegisteredHotkey>| {
        registered.map_or_else(
            || "disabled".to_owned(),
            |registered| format!("active globally: {}", registered.configured),
        )
    };
    format!(
        "Push to talk is {}; priority push to talk is {}; toggle mute is {}; toggle deafen is {}.",
        status(registration.push_to_talk.as_ref()),
        status(registration.priority_push_to_talk.as_ref()),
        status(registration.toggle_mute.as_ref()),
        status(registration.toggle_deafen.as_ref())
    )
}

fn hotkeys_conflict(
    push_to_talk: Option<&RegisteredHotkey>,
    priority_push_to_talk: Option<&RegisteredHotkey>,
) -> bool {
    push_to_talk
        .zip(priority_push_to_talk)
        .is_some_and(|(normal, priority)| normal.shortcut == priority.shortcut)
}

fn replace_global_hotkeys(
    app: &AppHandle,
    registration: &mut HotkeyRegistration,
    push_to_talk: Option<&str>,
    priority_push_to_talk: Option<&str>,
    toggle_mute: Option<&str>,
    toggle_deafen: Option<&str>,
) -> Result<bool, NativeError> {
    let next = [
        configured_hotkey(push_to_talk, "INVALID_PUSH_TO_TALK_HOTKEY", "push-to-talk")?,
        configured_hotkey(
            priority_push_to_talk,
            "INVALID_PRIORITY_PUSH_TO_TALK_HOTKEY",
            "priority push-to-talk",
        )?,
        configured_hotkey(toggle_mute, "INVALID_MUTE_HOTKEY", "toggle mute")?,
        configured_hotkey(toggle_deafen, "INVALID_DEAFEN_HOTKEY", "toggle deafen")?,
    ];
    for (index, binding) in next.iter().enumerate() {
        if next[..index]
            .iter()
            .any(|other| hotkeys_conflict(binding.as_ref(), other.as_ref()))
        {
            return Err(NativeError::local(
                "PUSH_TO_TALK_HOTKEY_CONFLICT",
                "Each voice action needs a different shortcut.",
            ));
        }
    }
    let previous = [
        registration.push_to_talk.clone(),
        registration.priority_push_to_talk.clone(),
        registration.toggle_mute.clone(),
        registration.toggle_deafen.clone(),
    ];
    let changed = previous
        .iter()
        .zip(&next)
        .any(|(a, b)| a.as_ref().map(|v| v.shortcut) != b.as_ref().map(|v| v.shortcut));
    #[cfg(target_os = "windows")]
    let _ = app;
    #[cfg(not(target_os = "windows"))]
    if changed {
        let manager = app.global_shortcut();
        let mut removed = Vec::new();
        for binding in previous.iter().flatten() {
            if let Err(error) = manager.unregister(binding.shortcut) {
                for shortcut in removed {
                    let _ = manager.register(shortcut);
                }
                return Err(NativeError::operation(
                    "GLOBAL_HOTKEY_UNAVAILABLE",
                    "Could not replace shortcuts. Previous bindings were retained.",
                    error,
                ));
            }
            removed.push(binding.shortcut);
        }
        let mut installed = Vec::new();
        for binding in next.iter().flatten() {
            if let Err(error) = manager.register(binding.shortcut) {
                for shortcut in installed {
                    let _ = manager.unregister(shortcut);
                }
                for binding in previous.iter().flatten() {
                    let _ = manager.register(binding.shortcut);
                }
                return Err(NativeError::operation(
                    "GLOBAL_HOTKEY_UNAVAILABLE",
                    "That shortcut is unavailable. Previous bindings were restored.",
                    error,
                ));
            }
            installed.push(binding.shortcut);
        }
    }
    let [ptt, priority, mute, deafen] = next;
    registration.pressed.clear();
    registration.push_to_talk = ptt;
    registration.priority_push_to_talk = priority;
    registration.toggle_mute = mute;
    registration.toggle_deafen = deafen;
    registration.status = hotkey_status(registration);
    Ok(changed)
}

fn handle_voice_shortcut(app: &AppHandle, shortcut: &Shortcut, pressed: bool) {
    let state = app.state::<NativeState>();

    let toggle = {
        let mut hotkey = state.hotkey.lock();
        if pressed {
            if !hotkey.pressed.insert(shortcut.id()) {
                return;
            }
        } else {
            hotkey.pressed.remove(&shortcut.id());
        }
        if !pressed {
            None
        } else if hotkey
            .toggle_mute
            .as_ref()
            .is_some_and(|key| key.shortcut == *shortcut)
        {
            Some(false)
        } else if hotkey
            .toggle_deafen
            .as_ref()
            .is_some_and(|key| key.shortcut == *shortcut)
        {
            Some(true)
        } else {
            None
        }
    };
    if let Some(deafen) = toggle {
        tauri::async_runtime::spawn(toggle_global_voice(app.clone(), deafen));
        return;
    }
    let command = {
        let hotkey = state.hotkey.lock();
        if hotkey
            .push_to_talk
            .as_ref()
            .is_some_and(|registered| registered.shortcut == *shortcut)
        {
            Some(VoiceCommand::SetPushToTalk(pressed))
        } else if hotkey
            .priority_push_to_talk
            .as_ref()
            .is_some_and(|registered| registered.shortcut == *shortcut)
        {
            Some(VoiceCommand::SetPriorityPushToTalk(pressed))
        } else {
            None
        }
    };
    if let Some(command) = command
        && let Some(sender) = state.push_to_talk_sender.lock().as_ref()
    {
        let _ = sender.send(command);
    }
}

async fn toggle_global_voice(app: AppHandle, deafen: bool) {
    let state = app.state::<NativeState>();
    let voice = state.voice.lock().await;
    let mut ui = state.voice_ui.write().await;
    let (muted, deafened) = if deafen {
        (ui.muted || !ui.deafened, !ui.deafened)
    } else {
        (!ui.muted, if ui.muted { false } else { ui.deafened })
    };
    let Some(handle) = voice.as_ref() else {
        ui.muted = muted;
        ui.deafened = deafened;
        return;
    };
    let gateway = state.gateway.read().await.clone();
    let published = if let Some(gateway) = gateway {
        gateway
            .commands
            .send(GatewayCommand::VoiceState {
                self_mute: muted,
                self_deaf: deafened,
            })
            .await
            .is_ok()
    } else {
        false
    };
    // Closing capture remains possible during an outage; opening it requires signaling.
    if !published && (!muted || (!deafened && ui.deafened)) {
        return;
    }
    if handle.commands.send(VoiceCommand::SetMuted(muted)).is_err() {
        return;
    }
    if handle
        .commands
        .send(VoiceCommand::SetDeafened(deafened))
        .is_err()
    {
        return;
    }
    ui.muted = muted;
    ui.deafened = deafened;
}

fn release_voice_hotkeys(sender: Option<&mpsc::UnboundedSender<VoiceCommand>>) {
    let Some(sender) = sender else { return };
    let _ = sender.send(VoiceCommand::SetPushToTalk(false));
    let _ = sender.send(VoiceCommand::SetPriorityPushToTalk(false));
}

#[tauri::command]
#[allow(clippy::needless_pass_by_value)]
fn native_hotkey_status(state: State<'_, NativeState>) -> String {
    state.hotkey.lock().status.clone()
}

#[tauri::command]
async fn native_screen_audio_apps() -> Vec<kaede_voice::AudioApplication> {
    tokio::task::spawn_blocking(kaede_voice::screen_audio_applications)
        .await
        .unwrap_or_default()
}

#[tauri::command]
async fn native_camera_devices() -> Result<Vec<kaede_voice::CameraDevice>, NativeError> {
    let cameras = tokio::task::spawn_blocking(camera_devices)
        .await
        .map_err(|error| {
            NativeError::operation(
                "CAMERA_ENUMERATION_FAILED",
                "Could not list cameras. Try again.",
                error,
            )
        })?
        .map_err(NativeError::from)?;
    Ok(cameras)
}

#[tauri::command]
async fn native_audio_devices() -> Result<Value, NativeError> {
    let inputs = tokio::task::spawn_blocking(input_devices)
        .await
        .map_err(|error| {
            NativeError::operation(
                "AUDIO_ENUMERATION_FAILED",
                "Kaede's audio-device scan stopped unexpectedly. Restart the app and open voice settings again.",
                error,
            )
        })?
        .map_err(|error| audio_device_error("AUDIO_ENUMERATION_FAILED", "microphone", error))?;
    let outputs = tokio::task::spawn_blocking(output_devices)
        .await
        .map_err(|error| {
            NativeError::operation(
                "AUDIO_ENUMERATION_FAILED",
                "Kaede's audio-device scan stopped unexpectedly. Restart the app and open voice settings again.",
                error,
            )
        })?
        .map_err(|error| audio_device_error("AUDIO_ENUMERATION_FAILED", "speaker", error))?;
    let cameras = tokio::task::spawn_blocking(camera_devices)
        .await
        .map_err(|error| {
            NativeError::operation(
                "CAMERA_ENUMERATION_FAILED",
                "Kaede's camera scan stopped unexpectedly. Restart the app and open voice settings again.",
                error,
            )
        })?
        .map_err(NativeError::from)?;
    let screens = tokio::task::spawn_blocking(screen_sources)
        .await
        .map_err(|error| {
            NativeError::operation(
                "SCREEN_ENUMERATION_FAILED",
                "Kaede could not list screens and windows. Check screen-recording permission, restart the app, and try again.",
                error,
            )
        })?;
    Ok(json!({
        "inputs": inputs,
        "outputs": outputs,
        "cameras": cameras,
        "screens": screens,
    }))
}

#[tauri::command]
async fn native_screen_thumbnail(source_id: String) -> Result<Response, NativeError> {
    if source_id.len() > 128
        || !source_id
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b':' | b'-' | b'_'))
    {
        return Err(NativeError::local(
            "INVALID_SCREEN_SOURCE",
            "That screen-share source is invalid. Refresh the source list and try again.",
        ));
    }
    let thumbnail = tokio::task::spawn_blocking(move || screen_source_thumbnail(&source_id))
        .await
        .map_err(|error| {
            NativeError::operation(
                "SCREEN_PREVIEW_FAILED",
                "Kaede could not prepare that screen preview.",
                error,
            )
        })?
        .ok_or_else(|| {
            NativeError::local(
                "SCREEN_PREVIEW_UNAVAILABLE",
                "That window or display could not be previewed. It may have closed or require the system picker.",
            )
        })?;
    let mut packet = Vec::with_capacity(12 + thumbnail.rgba.len());
    packet.extend_from_slice(b"KST1");
    packet.extend_from_slice(&thumbnail.width.to_le_bytes());
    packet.extend_from_slice(&thumbnail.height.to_le_bytes());
    packet.extend_from_slice(&thumbnail.rgba);
    Ok(Response::new(packet))
}

fn capture_settings(preferences: &DesktopPreferences) -> CaptureSettings {
    CaptureSettings {
        device_id: preferences
            .input_device
            .as_ref()
            .map(|device| device.id.clone()),
        mode: match preferences.input_mode {
            InputModePreference::PushToTalk => InputMode::PushToTalk,
            InputModePreference::VoiceActivity => InputMode::VoiceActivity,
        },
        vad_threshold: preferences.vad_threshold,
        noise_suppression: match preferences.noise_suppression {
            kaede_platform::NoiseSuppressionPreference::Off => NoiseSuppression::Off,
            kaede_platform::NoiseSuppressionPreference::Standard => NoiseSuppression::Standard,
            kaede_platform::NoiseSuppressionPreference::VoiceIsolation => {
                NoiseSuppression::VoiceIsolation
            }
        },
        echo_cancellation: preferences.echo_cancellation,
        automatic_gain_control: preferences.automatic_gain_control,
    }
}

fn media_publish_settings(preferences: &DesktopPreferences) -> MediaPublishSettings {
    MediaPublishSettings {
        opus_dtx: preferences.opus_dtx,
        audio_max_bitrate: match preferences.audio_quality {
            AudioQualityPreference::DataSaver => 24_000,
            AudioQualityPreference::Standard => 48_000,
            AudioQualityPreference::High => 96_000,
            AudioQualityPreference::Studio => 128_000,
        },
    }
}

fn screen_share_settings(preferences: &DesktopPreferences) -> ScreenShareSettings {
    let mut settings = match preferences.screen_share_profile {
        ScreenShareProfilePreference::DataSaver => ScreenShareSettings {
            width: 1280,
            height: 720,
            frame_rate: 15,
            max_bitrate: 1_200_000,
            preserve_resolution: true,
            ..ScreenShareSettings::default()
        },
        ScreenShareProfilePreference::Smooth => ScreenShareSettings::default(),
        ScreenShareProfilePreference::Sharp => ScreenShareSettings {
            width: 1920,
            height: 1080,
            frame_rate: 30,
            max_bitrate: 4_500_000,
            preserve_resolution: true,
            ..ScreenShareSettings::default()
        },
        ScreenShareProfilePreference::Source => ScreenShareSettings {
            width: 3840,
            height: 2160,
            frame_rate: 30,
            max_bitrate: 8_000_000,
            preserve_resolution: true,
            ..ScreenShareSettings::default()
        },
    };
    settings.share_audio = preferences.share_system_audio;
    settings
}

// Dropping the sender stops capture even when the settings window disappears.
struct InputTest {
    stop: std::sync::mpsc::Sender<()>,
    worker: tokio::task::JoinHandle<()>,
    level: Arc<AtomicU32>,
}

#[tauri::command]
async fn native_test_input(
    device_id: Option<String>,
    state: State<'_, NativeState>,
) -> Result<(), NativeError> {
    const FRAME: Duration = Duration::from_millis(10);
    const DELAY_FRAMES: usize = 25;

    let mut current = state.input_test.lock().await;
    if current.is_some() {
        return Ok(());
    }
    let preferences = state.preferences.read().await;
    let mut settings = capture_settings(&preferences);
    settings.device_id = device_id;
    let output = preferences
        .output_device
        .as_ref()
        .map(|device| device.id.clone());
    drop(preferences);
    let (stop, stopped) = std::sync::mpsc::channel();
    let (ready, opened) = tokio::sync::oneshot::channel();
    let level = Arc::new(AtomicU32::new(0));
    let meter = level.clone();
    let worker = tokio::task::spawn_blocking(move || {
        let capture = match NativeCapture::open(&settings) {
            Ok(capture) => capture,
            Err(error) => {
                let _ = ready.send(Err(audio_device_error(
                    "AUDIO_INPUT_FAILED",
                    "microphone",
                    error,
                )));
                return;
            }
        };
        let playback = match NativePlayback::open(output.as_deref()) {
            Ok(playback) => playback,
            Err(error) => {
                let _ = ready.send(Err(audio_device_error(
                    "AUDIO_OUTPUT_FAILED",
                    "speaker",
                    error,
                )));
                return;
            }
        };
        // The test has its own gate and never receives call hotkey events.
        capture.gate.set_push_to_talk(true);
        let render_reference = playback.render_reference();
        let mut processors = ProcessorChain::default();
        processors.push(Box::new(SpeechProcessor::from_settings(&settings)));
        if ready.send(Ok(())).is_err() {
            return;
        }
        let mut pending = VecDeque::<Vec<f32>>::with_capacity(DELAY_FRAMES);
        let mut next_frame = Instant::now() + FRAME;
        while matches!(
            stopped.recv_timeout(next_frame.saturating_duration_since(Instant::now())),
            Err(std::sync::mpsc::RecvTimeoutError::Timeout)
        ) {
            next_frame = (next_frame + FRAME).max(Instant::now());
            if pending.len() == DELAY_FRAMES
                && let Some(samples) = pending.pop_front()
            {
                playback.push_voice_frame(&samples, VOICE_SAMPLE_RATE, 1);
            }
            let render = render_reference.drain((VOICE_SAMPLE_RATE / 100) as usize);
            processors.observe_render(&render, VOICE_SAMPLE_RATE);
            pending.push_back(capture.drain_voice_frame(FRAME, &mut processors));
            meter.store(capture.gate.level().to_bits(), Ordering::Relaxed);
        }
    });
    opened.await.map_err(|error| {
        NativeError::operation(
            "AUDIO_INPUT_FAILED",
            "The microphone test stopped unexpectedly. Try again.",
            error,
        )
    })??;
    *current = Some(InputTest {
        stop,
        worker,
        level,
    });
    Ok(())
}

#[tauri::command]
async fn native_stop_input_test(state: State<'_, NativeState>) -> Result<(), NativeError> {
    let mut current = state.input_test.lock().await;
    if let Some(test) = current.take() {
        drop(test.stop);
        test.worker.await.map_err(|error| {
            NativeError::operation(
                "AUDIO_INPUT_FAILED",
                "The microphone test stopped unexpectedly.",
                error,
            )
        })?;
    }
    Ok(())
}

#[tauri::command]
#[allow(clippy::cast_precision_loss, clippy::cast_possible_truncation)]
async fn native_test_output(
    device_id: Option<String>,
    _state: State<'_, NativeState>,
) -> Result<(), NativeError> {
    let output = device_id;
    tokio::task::spawn_blocking(move || {
        let playback = NativePlayback::open(output.as_deref())
            .map_err(|error| audio_device_error("AUDIO_OUTPUT_FAILED", "speaker", error))?;
        let frame_samples = (VOICE_SAMPLE_RATE / 100) as usize;
        for frame in 0..60 {
            let samples = (0..frame_samples)
                .map(|sample| {
                    let position = frame * frame_samples + sample;
                    let envelope = if frame < 5 {
                        frame as f32 / 5.0
                    } else if frame > 54 {
                        (60 - frame) as f32 / 5.0
                    } else {
                        1.0
                    };
                    (std::f32::consts::TAU * 440.0 * position as f32 / VOICE_SAMPLE_RATE as f32)
                        .sin()
                        * 0.12
                        * envelope
                })
                .collect::<Vec<_>>();
            playback.push_voice_frame(&samples, VOICE_SAMPLE_RATE, 1);
            std::thread::sleep(Duration::from_millis(10));
        }
        Ok(())
    })
    .await
    .map_err(|error| {
        NativeError::operation(
            "AUDIO_OUTPUT_FAILED",
            "The speaker test stopped unexpectedly. Restart Kaede and try the test again.",
            error,
        )
    })?
}

#[tauri::command]
#[allow(clippy::too_many_arguments)] // Tauri maps these stable IPC fields by parameter name.
async fn native_voice_join(
    reference: String,
    is_call: bool,
    expected_policy: ExpectedVoicePolicy,
    e2ee_key: Option<String>,
    sender_device_id: Option<String>,
    connection_id: String,
    grant_handle: String,
    state: State<'_, NativeState>,
) -> Result<(), NativeError> {
    let account =
        state.account.read().await.clone().ok_or_else(|| {
            NativeError::local("NOT_AUTHENTICATED", "Sign in before joining voice.")
        })?;
    let pending = {
        let mut grants = account.pending_grants.lock();
        grants
            .iter()
            .position(|g| g.handle == grant_handle && g.connection_id == connection_id)
            .and_then(|index| grants.remove(index))
    }
    .ok_or_else(|| {
        NativeError::local(
            "VOICE_GRANT_EXPIRED",
            "Join this voice room again to get a fresh grant.",
        )
    })?;
    let generation = state.voice_install.begin().await;
    if !state
        .account
        .read()
        .await
        .as_ref()
        .is_some_and(|a| Arc::ptr_eq(a, &account))
    {
        return Err(NativeError::local(
            "SESSION_CHANGED",
            "The account changed before the voice call connected.",
        ));
    }
    join_native_voice_reserved(
        VoiceTarget {
            reference,
            is_call,
            expected_policy,
            e2ee_key: e2ee_key.map(SecretString::from),
            sender_device_id,
            connection_id,
            routing: pending.routing,
        },
        Some(pending.grant),
        &state,
        generation,
    )
    .await
}

#[allow(clippy::too_many_lines)] // One fenced join keeps validation and installation ordered.
async fn join_native_voice_reserved(
    target: VoiceTarget,
    prepared: Option<VoiceGrant>,
    state: &NativeState,
    generation: u64,
) -> Result<(), NativeError> {
    let join_started = Instant::now();
    state.diagnostics.record_native(
        "voice",
        "native.join_start",
        "info",
        &json!({
            "is_call": target.is_call,
            "e2ee": target.expected_policy.e2ee,
            "has_prepared_grant": prepared.is_some(),
            "generation": generation,
        }),
    );
    let entity = EntityRef::from_str(&target.reference).map_err(|error| {
        NativeError::operation(
            "INVALID_VOICE_REFERENCE",
            "This voice channel reference is invalid. Close and reopen the channel, then try joining again.",
            error,
        )
    })?;
    if !target.is_call
        && (target.expected_policy.channel_id != entity.id.to_string()
            || target.expected_policy.channel_domain != entity.domain.as_str())
    {
        return Err(NativeError::local(
            "VOICE_E2EE_POLICY_MISMATCH",
            "The voice channel changed before Kaede could join. Refresh the conversation and try again.",
        ));
    }
    if target.expected_policy.e2ee != target.e2ee_key.is_some() {
        return Err(NativeError::local(
            "VOICE_E2EE_POLICY_MISMATCH",
            "The voice encryption policy did not match the supplied media key. Nothing was connected.",
        ));
    }
    let account =
        state.account.read().await.clone().ok_or_else(|| {
            NativeError::local("NOT_AUTHENTICATED", "Sign in before joining voice.")
        })?;
    let preferences = state.preferences.read().await.clone();
    let capture = capture_settings(&preferences);
    let media = media_publish_settings(&preferences);
    let output = preferences
        .output_device
        .as_ref()
        .map(|device| device.id.clone());
    let media = VoiceMediaSettings {
        capture,
        output_device: output,
        publish: media,
        // A join establishes LiveKit publication before returning its handle.
        // Keep both media directions closed until the generation fence accepts
        // the handle and we can reconcile the latest UI state atomically.
        initially_muted: true,
        initially_deafened: true,
    };
    let media_key = target
        .e2ee_key
        .as_ref()
        .map(|encoded| {
            let encoded = encoded.expose_secret();
            let decoded = URL_SAFE_NO_PAD.decode(encoded).map_err(|error| {
                NativeError::operation(
                    "INVALID_E2EE_MEDIA_KEY",
                    "The encrypted call key was invalid. Refresh the conversation and try again.",
                    error,
                )
            })?;
            if decoded.len() != 32 || URL_SAFE_NO_PAD.encode(&decoded) != encoded {
                return Err(NativeError::local(
                    "INVALID_E2EE_MEDIA_KEY",
                    "The encrypted call key was invalid. Refresh the conversation and try again.",
                ));
            }
            Ok(decoded)
        })
        .transpose()?;
    let grant_request = VoiceGrantRequest {
        sender_device_id: target.sender_device_id.as_deref(),
        connection_id: &target.connection_id,
        takeover: false,
        routing: target.routing.as_ref(),
    };
    let started_restart = {
        let Some(_install_guard) = state.voice_install.lock_if_current(generation).await else {
            return Ok(());
        };
        let voice = state.voice.lock().await;
        if let Some(existing) = voice.as_ref() {
            existing.begin_restart();
            true
        } else {
            false
        }
    };
    let join_result = if let Some(grant) = prepared {
        let expected_room_kind = if target.is_call { "d" } else { "g" };
        let mut parts = grant.room.split('.');
        if parts.next() != Some(expected_room_kind)
            || parts.next().is_none()
            || parts.next() != Some(entity.id.to_string().as_str())
            || parts.next().is_some()
        {
            Err(NativeError::local(
                "INVALID_VOICE_REFERENCE",
                "The voice grant belongs to a different room.",
            ))
        } else {
            Box::pin(kaede_voice::join(
                grant,
                media,
                target.expected_policy.clone(),
                media_key,
                !target.is_call,
            ))
            .await
            .map_err(NativeError::from)
        }
    } else if target.is_call {
        kaede_voice::join_call(
            account.api.clone(),
            &entity,
            media,
            target.expected_policy.clone(),
            media_key,
            grant_request,
        )
        .await
        .map_err(NativeError::from)
    } else {
        kaede_voice::join_channel(
            account.api.clone(),
            &entity,
            media,
            target.expected_policy.clone(),
            media_key,
            grant_request,
        )
        .await
        .map_err(NativeError::from)
    };
    let mut handle = match join_result {
        Ok(handle) => handle,
        Err(error) => {
            state.diagnostics.record_native(
                "voice",
                "native.join_failed",
                "error",
                &json!({
                    "duration_ms": u64::try_from(join_started.elapsed().as_millis()).unwrap_or(u64::MAX),
                    "code": error.code,
                    "message": error.message,
                    "is_call": target.is_call,
                    "e2ee": target.expected_policy.e2ee,
                }),
            );
            if started_restart
                && let Some(_install_guard) = state.voice_install.lock_if_current(generation).await
            {
                let voice = state.voice.lock().await;
                if let Some(existing) = voice.as_ref()
                    && existing.cancel_restart(error.message.clone()).await
                    && let Some(installed) = state.voice_target.write().await.as_mut()
                {
                    installed.generation = generation;
                }
            }
            return Err(error);
        }
    };
    state.diagnostics.record_native(
        "voice",
        "native.join_complete",
        "info",
        &json!({
            "duration_ms": u64::try_from(join_started.elapsed().as_millis()).unwrap_or(u64::MAX),
            "is_call": target.is_call,
            "e2ee": target.expected_policy.e2ee,
            "audio_quality": preferences.audio_quality,
            "screen_share_profile": preferences.screen_share_profile,
            "noise_suppression": preferences.noise_suppression,
        }),
    );
    let status_watcher = handle.status.clone();
    let video_degraded_watcher = handle.video_degraded.clone();
    let diag_watcher = Arc::clone(&state.diagnostics);
    tauri::async_runtime::spawn(observe_native_voice_diagnostics(
        status_watcher,
        video_degraded_watcher,
        diag_watcher,
        join_started,
    ));
    let grant_stale = handle.grant_stale.clone();
    let Some(install_guard) = state.voice_install.lock_if_current(generation).await else {
        handle.leave().await;
        return Ok(());
    };
    // Voice controls also take this lock before updating voice_ui. Whichever
    // operation wins therefore applies the user's latest state to the handle
    // that remains installed; a control cannot be stranded on the old room.
    let mut installed_voice = state.voice.lock().await;
    let voice_ui = state.voice_ui.read().await.clone();
    let gateway = state.gateway.read().await.clone();
    if (voice_ui.muted || voice_ui.deafened)
        && let Some(gateway) = gateway
    {
        let _ = gateway
            .commands
            .send(GatewayCommand::VoiceState {
                self_mute: voice_ui.muted || voice_ui.deafened,
                self_deaf: voice_ui.deafened,
            })
            .await;
    }
    if let Some(gate) = handle.input_level.as_ref() {
        gate.set_muted(voice_ui.muted || voice_ui.deafened);
    }
    for (identity, volumes) in state.voice_volumes.read().await.iter() {
        for (index, volume) in volumes.iter().enumerate() {
            let _ = handle.commands.send(VoiceCommand::SetVolume {
                identity: identity.clone(),
                stream: index == 1,
                volume: *volume,
            });
        }
    }
    let _ = handle.commands.send(VoiceCommand::SetMuted(voice_ui.muted));
    let _ = handle
        .commands
        .send(VoiceCommand::SetDeafened(voice_ui.deafened));
    let latest_preferences = state.preferences.read().await.clone();
    if audio_capture_or_output_changed(&preferences, &latest_preferences) {
        let (completed, _receiver) = oneshot::channel();
        let _ = handle.commands.send(VoiceCommand::ReconfigureAudio {
            capture: capture_settings(&latest_preferences),
            output_device: latest_preferences
                .output_device
                .as_ref()
                .map(|device| device.id.clone()),
            completed,
        });
    }
    *state.push_to_talk_sender.lock() = Some(handle.commands.clone());
    *state.voice_video.lock().await = handle.video_frames.take().map(|frames| (frames, false));
    let previous = installed_voice.replace(handle);
    *state.voice_target.write().await = Some(InstalledVoiceTarget { generation, target });
    drop(installed_voice);
    drop(install_guard);
    tauri::async_runtime::spawn(forward_voice_restart(
        grant_stale,
        generation,
        state.voice_restart.clone(),
    ));
    if let Some(previous) = previous {
        previous.leave().await;
    }
    Ok(())
}

async fn observe_native_voice_diagnostics(
    mut status_rx: tokio::sync::watch::Receiver<VoiceStatus>,
    video_degraded: Arc<std::sync::atomic::AtomicBool>,
    diagnostics: Arc<diagnostics::DiagnosticsManager>,
    join_started: Instant,
) {
    let mut last_state = String::new();
    let mut last_degraded = false;
    loop {
        let current = status_rx.borrow_and_update().clone();
        let (state_name, level, detail) = match current {
            VoiceStatus::Disconnected => ("disconnected", "info", None),
            VoiceStatus::Connecting => ("connecting", "info", None),
            VoiceStatus::Reconnecting => ("reconnecting", "warn", None),
            VoiceStatus::Failed(message) | VoiceStatus::TransportLost(message) => {
                ("failed", "error", Some(message))
            }
            VoiceStatus::Connected {
                screen_sharing,
                camera_enabled,
                ..
            } => (
                "connected",
                "info",
                Some(format!("screen={screen_sharing} camera={camera_enabled}")),
            ),
            VoiceStatus::MediaError { message, .. } => ("media_error", "error", Some(message)),
        };
        if state_name != last_state {
            last_state = state_name.to_owned();
            diagnostics.record_native(
                "voice",
                &format!("native.state_{state_name}"),
                level,
                &json!({
                    "since_join_ms": u64::try_from(join_started.elapsed().as_millis()).unwrap_or(u64::MAX),
                    "detail": detail,
                }),
            );
        }
        let degraded = video_degraded.load(Ordering::Relaxed);
        if degraded != last_degraded {
            last_degraded = degraded;
            diagnostics.record_native(
                "streaming",
                if degraded { "video.degraded" } else { "video.recovered" },
                if degraded { "warn" } else { "info" },
                &json!({
                    "degraded": degraded,
                    "since_join_ms": u64::try_from(join_started.elapsed().as_millis()).unwrap_or(u64::MAX),
                }),
            );
        }
        if status_rx.changed().await.is_err() {
            return;
        }
    }
}

async fn forward_voice_restart(
    mut grant_stale: tokio::sync::watch::Receiver<bool>,
    generation: u64,
    restart: mpsc::UnboundedSender<VoiceRestartRequest>,
) {
    loop {
        if *grant_stale.borrow_and_update() {
            let _ = restart.send(VoiceRestartRequest { generation });
            return;
        }
        if grant_stale.changed().await.is_err() {
            return;
        }
    }
}

#[tauri::command]
async fn native_voice_volume(
    identity: String,
    stream: bool,
    volume: f32,
    state: State<'_, NativeState>,
) -> Result<(), NativeError> {
    if !volume.is_finite() || !(0.0..=1.0).contains(&volume) || identity.len() > 512 {
        return Err(NativeError::local(
            "INVALID_VOLUME",
            "Choose a volume between 0 and 100%.",
        ));
    }
    let voice = state.voice.lock().await;
    let handle = voice
        .as_ref()
        .ok_or_else(|| NativeError::local("VOICE_NOT_CONNECTED", "Join a call first."))?;
    handle
        .commands
        .send(VoiceCommand::SetVolume {
            identity: identity.clone(),
            stream,
            volume,
        })
        .map_err(|_| NativeError::local("VOICE_DISCONNECTED", "The call has ended."))?;
    state
        .voice_volumes
        .write()
        .await
        .entry(identity)
        .or_insert([1.0, 1.0])[usize::from(stream)] = volume;
    Ok(())
}

#[tauri::command]
#[allow(clippy::too_many_lines)] // Keeps screen-share timing diagnostics alongside voice control dispatch.
async fn native_voice_control(
    control: VoiceControl,
    audio_process: Option<u32>,
    state: State<'_, NativeState>,
) -> Result<(), NativeError> {
    let mut voice = state.voice.lock().await;
    let preferences = state.preferences.read().await.clone();
    let mut camera_completion = None;
    let mut screen_completion = None;
    let command = match control {
        VoiceControl::Mute => VoiceCommand::SetMuted(true),
        VoiceControl::Unmute => VoiceCommand::SetMuted(false),
        VoiceControl::Deafen => VoiceCommand::SetDeafened(true),
        VoiceControl::Undeafen => VoiceCommand::SetDeafened(false),
        VoiceControl::PushToTalkDown => VoiceCommand::SetPushToTalk(true),
        VoiceControl::PushToTalkUp => VoiceCommand::SetPushToTalk(false),
        VoiceControl::PriorityPushToTalkDown => VoiceCommand::SetPriorityPushToTalk(true),
        VoiceControl::PriorityPushToTalkUp => VoiceCommand::SetPriorityPushToTalk(false),
        VoiceControl::CameraOn | VoiceControl::CameraOff => {
            let (completed, receiver) = oneshot::channel();
            camera_completion = Some(receiver);
            VoiceCommand::SetCamera {
                enabled: matches!(control, VoiceControl::CameraOn),
                device_id: preferences.camera_device.map(|device| device.id),
                completed,
            }
        }
        VoiceControl::ScreenOn | VoiceControl::ScreenOff => {
            let (completed, receiver) = oneshot::channel();
            screen_completion = Some(receiver);
            VoiceCommand::SetScreenShare {
                enabled: matches!(control, VoiceControl::ScreenOn),
                source_id: preferences
                    .screen_source
                    .as_ref()
                    .map(|device| device.id.clone()),
                settings: ScreenShareSettings {
                    audio_process,
                    ..screen_share_settings(&preferences)
                },
                completed,
            }
        }
    };
    if let Some(handle) = voice.as_mut() {
        handle.commands.send(command).map_err(|_| {
            NativeError::local(
                "VOICE_DISCONNECTED",
                "The voice session ended before that change was applied. Join voice again and retry.",
            )
        })?;
    } else if !matches!(
        control,
        VoiceControl::Mute | VoiceControl::Unmute | VoiceControl::Deafen | VoiceControl::Undeafen
    ) {
        return Err(NativeError::local(
            "VOICE_NOT_CONNECTED",
            "Join a voice channel before using voice controls.",
        ));
    }
    if let Some(completed) = camera_completion {
        drop(voice);
        return completed
            .await
            .map_err(|_| {
                NativeError::local("CAMERA_INTERRUPTED", "Camera access was interrupted.")
            })?
            .map_err(|message| NativeError::local("CAMERA_FAILED", message));
    }
    if let Some(completed) = screen_completion {
        let screen_started = Instant::now();
        let enabling = matches!(control, VoiceControl::ScreenOn);
        // A system picker can stay open while the user mutes or leaves the call.
        drop(voice);
        let outcome = completed
            .await
            .map_err(|_| {
                NativeError::local(
                    "SCREEN_SHARE_INTERRUPTED",
                    "Screen sharing was interrupted.",
                )
            })?
            .map_err(|message| NativeError::local("SCREEN_SHARE_FAILED", message));
        let duration_ms = u64::try_from(screen_started.elapsed().as_millis()).unwrap_or(u64::MAX);
        match &outcome {
            Ok(()) => state.diagnostics.record_native(
                "streaming",
                if enabling {
                    "native.screen_share_start"
                } else {
                    "native.screen_share_stop"
                },
                "info",
                &json!({
                    "duration_ms": duration_ms,
                    "profile": preferences.screen_share_profile,
                    "share_system_audio": preferences.share_system_audio,
                    "has_audio_process": audio_process.is_some(),
                }),
            ),
            Err(error) => state.diagnostics.record_native(
                "streaming",
                "native.screen_share_error",
                "error",
                &json!({
                    "duration_ms": duration_ms,
                    "enabling": enabling,
                    "code": error.code,
                    "message": error.message,
                }),
            ),
        }
        return outcome;
    }
    let mut ui = state.voice_ui.write().await;
    match control {
        VoiceControl::Mute => ui.muted = true,
        VoiceControl::Unmute => ui.muted = false,
        VoiceControl::Deafen => {
            ui.deafened = true;
            ui.muted = true;
        }
        VoiceControl::Undeafen => ui.deafened = false,
        _ => {}
    }
    Ok(())
}

#[tauri::command]
async fn native_media_quality_set(
    screen_profile: ScreenShareProfilePreference,
    audio_quality: AudioQualityPreference,
    share_system_audio: bool,
    source_id: Option<String>,
    state: State<'_, NativeState>,
) -> Result<(), NativeError> {
    let source = source_id.as_deref().and_then(|requested| {
        screen_sources()
            .into_iter()
            .find(|candidate| candidate.id == requested)
            .map(|candidate| DevicePreference {
                id: candidate.id,
                label: candidate.label,
            })
    });
    if source_id.is_some() && source.is_none() {
        return Err(NativeError::local(
            "SCREEN_SOURCE_UNAVAILABLE",
            "That window or display is no longer available. Refresh the source list and choose it again.",
        ));
    }
    let mut preferences = state.preferences.write().await;
    let previous_preferences = preferences.clone();
    let restart_voice = preferences.audio_quality != audio_quality;
    preferences.screen_share_profile = screen_profile;
    preferences.audio_quality = audio_quality;
    preferences.share_system_audio = share_system_audio;
    preferences.screen_source = source;
    preferences.save(&state.paths).await.map_err(|error| {
        NativeError::operation(
            "PREFERENCES_SAVE_FAILED",
            "Kaede could not save media quality settings. Check the app configuration directory and try again.",
            error,
        )
    })?;
    drop(preferences);
    state.diagnostics.record_native(
        "streaming",
        "media_quality.set",
        "info",
        &json!({
            "screen_profile": screen_profile,
            "audio_quality": audio_quality,
            "share_system_audio": share_system_audio,
            "restart_voice": restart_voice,
        }),
    );
    let restart = if restart_voice {
        state
            .voice_install
            .reserve_restart(&state.voice_target)
            .await
    } else {
        None
    };
    if let Some((generation, target)) = restart
        && let Err(error) = join_native_voice_reserved(target, None, &state, generation).await
    {
        let rollback_result = previous_preferences.save(&state.paths).await;
        *state.preferences.write().await = previous_preferences;
        if let Err(rollback_error) = rollback_result {
            tracing::error!(%rollback_error, "failed to roll back media preferences after voice restart failure");
        }
        return Err(error);
    }
    Ok(())
}

async fn leave_active_voice(state: &NativeState) {
    state
        .diagnostics
        .record_native("voice", "native.leave", "info", &json!({}));
    let install_guard = state.voice_install.invalidate().await;
    *state.push_to_talk_sender.lock() = None;
    *state.voice_video.lock().await = None;
    let mut voice_guard = state.voice.lock().await;
    let voice = voice_guard.take();
    *state.voice_target.write().await = None;
    // Mute and deafen belong to the client, so the next call inherits them.
    state.voice_volumes.write().await.clear();
    drop(install_guard);
    if let Some(voice) = voice {
        voice.leave().await;
    }
    // Status readers wait until the old room actually closes.
    drop(voice_guard);
}

#[tauri::command]
async fn native_voice_leave(state: State<'_, NativeState>) -> Result<(), NativeError> {
    leave_active_voice(&state).await;
    Ok(())
}

#[tauri::command]
async fn native_voice_status(state: State<'_, NativeState>) -> Result<Value, NativeError> {
    let test_level = state
        .input_test
        .lock()
        .await
        .as_ref()
        .map(|test| f32::from_bits(test.level.load(Ordering::Relaxed)));
    let voice = state.voice.lock().await;
    let Some(voice) = voice.as_ref() else {
        let ui = state.voice_ui.read().await;
        return Ok(
            json!({"state": "disconnected", "muted": ui.muted, "deafened": ui.deafened, "input_level": test_level.unwrap_or(0.0)}),
        );
    };
    let mut value = match voice.status.borrow().clone() {
        VoiceStatus::Disconnected => json!({"state": "disconnected"}),
        VoiceStatus::Connecting => json!({"state": "connecting"}),
        VoiceStatus::Reconnecting => json!({"state": "reconnecting"}),
        VoiceStatus::TransportLost(message) => {
            json!({"state": "failed", "recoverable": true, "message": message})
        }
        VoiceStatus::Failed(message) => json!({"state": "failed", "message": message}),
        VoiceStatus::Connected {
            room,
            can_speak,
            can_stream,
            screen_sharing,
            camera_enabled,
        } => json!({"state": "connected", "room": room, "can_speak": can_speak,
                "can_stream": can_stream, "screen": screen_sharing, "camera": camera_enabled}),
        VoiceStatus::MediaError {
            message,
            room,
            can_speak,
            can_stream,
            screen_sharing,
            camera_enabled,
        } => json!({"state": "media_error", "message": message, "room": room,
                "can_speak": can_speak, "can_stream": can_stream,
                "screen": screen_sharing, "camera": camera_enabled}),
    };
    let ui = state.voice_ui.read().await;
    if let Value::Object(map) = &mut value {
        map.insert("move_session_id".to_owned(), json!(voice.move_session_id));
        map.insert(
            "video_degraded".to_owned(),
            Value::Bool(
                voice
                    .video_degraded
                    .load(std::sync::atomic::Ordering::Acquire),
            ),
        );
        map.insert(
            "listening_volumes".to_owned(),
            json!(*state.voice_volumes.read().await),
        );
        map.insert("muted".to_owned(), Value::Bool(ui.muted));
        map.insert("deafened".to_owned(), Value::Bool(ui.deafened));
        if voice
            .input_level
            .as_ref()
            .is_some_and(|gate| gate.silent_microphone())
        {
            map.insert("silent_microphone".to_owned(), Value::Bool(true));
        }
        map.insert(
            "speech_frames".to_owned(),
            json!(
                voice
                    .input_level
                    .as_ref()
                    .map_or(0, |gate| gate.speech_frames())
            ),
        );
        map.insert(
            "input_level".to_owned(),
            json!(
                test_level
                    .unwrap_or_else(|| voice.input_level.as_ref().map_or(0.0, |gate| gate.level()))
            ),
        );
        map.insert(
            "remote_participants".to_owned(),
            json!(voice.remote_participants()),
        );
        map.insert(
            "priority_speakers".to_owned(),
            json!(
                voice
                    .priority_speakers
                    .borrow()
                    .iter()
                    .cloned()
                    .collect::<Vec<_>>()
            ),
        );
    }
    Ok(value)
}

#[tauri::command]
async fn native_voice_video_window(app: tauri::AppHandle, mode: String) -> Result<(), NativeError> {
    if !matches!(mode.as_str(), "pip" | "popout" | "close") {
        return Err(NativeError::local(
            "INVALID_WINDOW_MODE",
            "Unknown video window mode.",
        ));
    }
    if mode == "close" {
        if let Some(window) = app.get_webview_window("voice-video") {
            let _ = window.close();
        }
        return Ok(());
    }
    let pip = mode == "pip";
    let window = if let Some(window) = app.get_webview_window("voice-video") {
        window
    } else {
        let builder =
            WebviewWindowBuilder::new(&app, "voice-video", WebviewUrl::App("voice-video".into()));
        #[cfg(windows)]
        let builder = builder.background_color(tauri::window::Color(16, 16, 20, 255));
        let built = builder
            .title("Kaede · Call video")
            .inner_size(
                if pip { 420.0 } else { 960.0 },
                if pip { 280.0 } else { 640.0 },
            )
            .min_inner_size(240.0, 160.0)
            .build();
        #[cfg(windows)]
        let built = built.inspect(windows_webview::monitor);
        built.map_err(|_| {
            NativeError::local("VIDEO_WINDOW_FAILED", "Could not open the video window.")
        })?
    };
    window.set_always_on_top(pip).map_err(|_| {
        NativeError::local("VIDEO_WINDOW_FAILED", "Could not change the video window.")
    })?;
    let _ = window.set_size(tauri::LogicalSize::new(
        if pip { 420.0 } else { 960.0 },
        if pip { 280.0 } else { 640.0 },
    ));
    let _ = window.show();
    let _ = window.unminimize();
    let _ = window.set_focus();
    Ok(())
}

#[tauri::command]
#[allow(clippy::needless_pass_by_value)] // Tauri injects AppHandle command arguments by value.
fn native_voice_video_detached(app: tauri::AppHandle) -> bool {
    app.get_webview_window("voice-video").is_some()
}

#[tauri::command]
async fn native_voice_next_video(
    app: tauri::AppHandle,
    window: tauri::WebviewWindow,
    state: State<'_, NativeState>,
    view: Option<(u32, u32)>,
) -> Result<tauri::ipc::Response, NativeError> {
    // Exactly one presentation drains the native frame queue.
    let detached = window.label() == "voice-video";
    if detached != app.get_webview_window("voice-video").is_some() {
        tokio::time::sleep(Duration::from_millis(250)).await;
        return Ok(tauri::ipc::Response::new(Vec::<u8>::new()));
    }
    let mut receiver = state.voice_video.lock().await;
    let Some((receiver, was_detached)) = receiver.as_mut() else {
        return Ok(tauri::ipc::Response::new(Vec::<u8>::new()));
    };
    if *was_detached && !detached {
        receiver.replay_preview();
    }
    *was_detached = detached;
    let Some(frame) = tokio::time::timeout(
        Duration::from_millis(250),
        receiver.recv_for_view(!detached, view.unwrap_or((u32::MAX, u32::MAX))),
    )
    .await
    .ok()
    .flatten() else {
        return Ok(tauri::ipc::Response::new(Vec::<u8>::new()));
    };
    let participant = frame.participant.as_bytes();
    let participant_length: u16 = participant.len().try_into().map_err(|_| {
        NativeError::local(
            "INVALID_VIDEO_FRAME",
            "An incoming video stream could not be displayed. Leave voice and join again; update Kaede if it keeps happening.",
        )
    })?;
    let mut packet = Vec::with_capacity(16 + participant.len() + frame.rgba.len());
    packet.extend_from_slice(b"KVD2");
    packet.extend_from_slice(&frame.width.to_le_bytes());
    packet.extend_from_slice(&frame.height.to_le_bytes());
    packet.extend_from_slice(&participant_length.to_le_bytes());
    packet.push(u8::from(frame.removed));
    packet.push(frame.source as u8);
    packet.extend_from_slice(participant);
    packet.extend_from_slice(&frame.rgba);
    Ok(tauri::ipc::Response::new(packet))
}

#[tauri::command]
async fn native_themes(
    selected: String,
    state: State<'_, NativeState>,
) -> Result<themes::Catalog, NativeError> {
    let directory = state.paths.data_dir.join("themes");
    tauri::async_runtime::spawn_blocking(move || themes::scan(&directory, &selected))
        .await
        .map_err(|error| {
            NativeError::operation("THEMES_FAILED", "Could not load desktop themes.", error)
        })?
        .map_err(|error| {
            NativeError::operation(
                "THEMES_FAILED",
                "Could not read the themes folder. Check that it exists and is readable.",
                error,
            )
        })
}

#[tauri::command]
async fn native_open_themes_folder(state: State<'_, NativeState>) -> Result<(), NativeError> {
    let directory = state.paths.data_dir.join("themes");
    tauri::async_runtime::spawn_blocking(move || {
        std::fs::create_dir_all(&directory)?;
        themes::open_folder(&directory)
    })
    .await
    .map_err(|error| {
        NativeError::operation(
            "THEMES_FOLDER_FAILED",
            "Could not open the themes folder.",
            error,
        )
    })?
    .map_err(|error| {
        NativeError::operation(
            "THEMES_FOLDER_FAILED",
            "Could not open the themes folder in your file manager.",
            error,
        )
    })
}

#[tauri::command]
async fn native_preferences_get(state: State<'_, NativeState>) -> Result<Value, NativeError> {
    serde_json::to_value(&*state.preferences.read().await).map_err(|error| {
        NativeError::operation(
            "PREFERENCES_INVALID",
            "Kaede could not read your desktop preferences. Restart the app; if the problem continues, reset desktop settings.",
            error,
        )
    })
}

fn audio_capture_or_output_changed(
    previous: &DesktopPreferences,
    next: &DesktopPreferences,
) -> bool {
    previous.input_device != next.input_device
        || previous.output_device != next.output_device
        || previous.input_mode != next.input_mode
        || (previous.vad_threshold - next.vad_threshold).abs() > f32::EPSILON
        || previous.noise_suppression != next.noise_suppression
        || previous.echo_cancellation != next.echo_cancellation
        || previous.automatic_gain_control != next.automatic_gain_control
}

async fn rollback_preferences_and_hotkeys(
    app: &AppHandle,
    state: &NativeState,
    previous: DesktopPreferences,
) {
    {
        let mut hotkey = state.hotkey.lock();
        if let Err(rollback_error) = replace_global_hotkeys(
            app,
            &mut hotkey,
            previous.push_to_talk_hotkey.as_deref(),
            previous.priority_push_to_talk_hotkey.as_deref(),
            previous.toggle_mute_hotkey.as_deref(),
            previous.toggle_deafen_hotkey.as_deref(),
        ) {
            tracing::error!(
                ?rollback_error,
                "failed to restore voice shortcuts after preference update failure"
            );
        }
    }
    if let Err(rollback_error) = previous.save(&state.paths).await {
        tracing::error!(
            %rollback_error,
            "failed to roll back desktop preferences after voice update failure"
        );
    }
    *state.preferences.write().await = previous;
}

#[tauri::command]
async fn native_preferences_set(
    mut preferences: DesktopPreferences,
    app: AppHandle,
    state: State<'_, NativeState>,
) -> Result<(), NativeError> {
    let previous = state.preferences.read().await.clone();
    // Local diagnostics is toggled explicitly via native_diagnostics_set_enabled.
    preferences.diagnostics_enabled = previous.diagnostics_enabled;
    let reconfigure_audio = audio_capture_or_output_changed(&previous, &preferences);
    let hotkey_result = {
        let mut hotkey = state.hotkey.lock();
        replace_global_hotkeys(
            &app,
            &mut hotkey,
            preferences.push_to_talk_hotkey.as_deref(),
            preferences.priority_push_to_talk_hotkey.as_deref(),
            preferences.toggle_mute_hotkey.as_deref(),
            preferences.toggle_deafen_hotkey.as_deref(),
        )
    };
    let hotkeys_changed = match hotkey_result {
        Ok(changed) => changed,
        Err(error) => {
            release_voice_hotkeys(state.push_to_talk_sender.lock().as_ref());
            return Err(error);
        }
    };
    if hotkeys_changed {
        release_voice_hotkeys(state.push_to_talk_sender.lock().as_ref());
    }
    if let Err(error) = preferences.save(&state.paths).await {
        let mut hotkey = state.hotkey.lock();
        if let Err(rollback_error) = replace_global_hotkeys(
            &app,
            &mut hotkey,
            previous.push_to_talk_hotkey.as_deref(),
            previous.priority_push_to_talk_hotkey.as_deref(),
            previous.toggle_mute_hotkey.as_deref(),
            previous.toggle_deafen_hotkey.as_deref(),
        ) {
            tracing::error!(
                ?rollback_error,
                "failed to restore voice shortcuts after preference-save failure"
            );
        }
        return Err(NativeError::operation(
            "PREFERENCES_SAVE_FAILED",
            "Kaede could not save your desktop preferences. Check that the app can write to its settings directory and try again.",
            error,
        ));
    }
    *state.preferences.write().await = preferences.clone();
    // Bitrate and DTX are set when publishing the microphone on the next join.
    // Replacing the room here would also interrupt the camera and screen share.
    if reconfigure_audio {
        let completion = {
            let voice = state.voice.lock().await;
            if let Some(handle) = voice.as_ref() {
                let (completed, receiver) = oneshot::channel();
                handle
                    .commands
                    .send(VoiceCommand::ReconfigureAudio {
                        capture: capture_settings(&preferences),
                        output_device: preferences
                            .output_device
                            .as_ref()
                            .map(|device| device.id.clone()),
                        completed,
                    })
                    .ok()
                    .map(|()| receiver)
            } else {
                None
            }
        };
        if let Some(receiver) = completion
            && let Ok(Err(error)) = receiver.await
        {
            rollback_preferences_and_hotkeys(&app, &state, previous).await;
            return Err(NativeError::from(error));
        }
    }
    Ok(())
}

#[derive(Clone)]
struct NotificationDestination {
    route: String,
    account: std::sync::Weak<NativeAccount>,
}

fn notification_route(path: &str) -> bool {
    let parts: Vec<_> = path.split('/').collect();
    let valid = |component: &str| {
        let value = component.replace("%40", "@");
        value
            .parse::<EntityRef>()
            .is_ok_and(|r| r.to_string() == value)
    };
    match parts.as_slice() {
        ["", "home", channel] => valid(channel),
        ["", "g", guild, channel] => valid(guild) && valid(channel),
        _ => false,
    }
}

impl NotificationDestination {
    fn activate(&self, app: &AppHandle) {
        let destination = self.clone();
        let app = app.clone();
        tauri::async_runtime::spawn(async move {
            let Some(owner) = destination.account.upgrade() else {
                return;
            };
            let state = app.state::<NativeState>();
            let active = state.account.read().await;
            if active.as_ref().is_some_and(|a| Arc::ptr_eq(a, &owner))
                && let Some(window) = app.get_webview_window("main")
            {
                let _ = window.show();
                let _ = window.unminimize();
                let _ = window.set_focus();
                let _ = app.emit_to("main", "kaede-notification-open", destination.route);
            }
        });
    }
}

#[tauri::command]
async fn native_notify(
    app: AppHandle,
    title: String,
    body: String,
    sensitive: bool,
    deep_link: Option<String>,
    state: State<'_, NativeState>,
) -> Result<(), NativeError> {
    let body = if sensitive {
        "Open Kaede Chat to view this message."
    } else {
        &body
    };
    let destination = if let Some(route) = deep_link {
        if !notification_route(&route) {
            return Err(NativeError::local(
                "INVALID_NOTIFICATION_ROUTE",
                "This notification destination is unavailable.",
            ));
        }
        state
            .account
            .read()
            .await
            .as_ref()
            .map(|owner| NotificationDestination {
                route,
                account: Arc::downgrade(owner),
            })
    } else {
        None
    };
    show_native_notification(&app, &title, body, destination)
}

#[tauri::command]
#[allow(clippy::needless_pass_by_value)] // Tauri injects the window by value; Windows consumes the owned image buffer.
fn native_set_unread_badge(
    window: tauri::WebviewWindow,
    count: u32,
    rgba: Vec<u8>,
) -> Result<(), NativeError> {
    if window.label() != "main" {
        return Err(NativeError::local(
            "BADGE_WINDOW",
            "Only the main window can update the badge.",
        ));
    }
    #[cfg(target_os = "windows")]
    let result = {
        let icon = if count == 0 {
            None
        } else {
            if rgba.len() != 32 * 32 * 4 {
                return Err(NativeError::local(
                    "BADGE_IMAGE",
                    "Invalid taskbar badge image.",
                ));
            }
            Some(tauri::image::Image::new_owned(rgba, 32, 32))
        };
        window.set_overlay_icon(icon)
    };
    #[cfg(not(target_os = "windows"))]
    let result = {
        let _ = rgba;
        window.set_badge_count((count > 0).then_some(i64::from(count)))
    };
    result.map_err(|error| {
        NativeError::operation("BADGE_UPDATE", "Could not update the unread badge.", error)
    })
}

#[tauri::command]
fn native_notifications_prepare() -> Result<(), NativeError> {
    prepare_native_notifications()
}

#[cfg(target_os = "windows")]
// This is intentionally distinct from the old raw bundle identifier. Windows
// caches unpackaged notification identities; a human-readable, stable AUMID
// lets the registered DisplayName take effect for portable builds as well.
const WINDOWS_NOTIFICATION_APP_ID: &str = "KaedeChat.Desktop";

#[cfg(target_os = "windows")]
fn prepare_native_notifications() -> Result<(), NativeError> {
    use winreg::{RegKey, enums::HKEY_CURRENT_USER};

    let current_user = RegKey::predef(HKEY_CURRENT_USER);
    let (key, _) = current_user
        .create_subkey(format!(
            r"SOFTWARE\Classes\AppUserModelId\{WINDOWS_NOTIFICATION_APP_ID}"
        ))
        .map_err(|error| {
            NativeError::operation(
                "NOTIFICATION_IDENTITY_FAILED",
                "Windows notifications could not be configured. Check that Kaede is allowed to send notifications, then restart the app.",
                error,
            )
        })?;
    key.set_value("DisplayName", &"Kaede Chat")
        .and_then(|_| key.set_value("IconBackgroundColor", &"0"))
        .map_err(|error| {
            NativeError::operation(
                "NOTIFICATION_IDENTITY_FAILED",
                "Windows notifications could not be configured. Check that Kaede is allowed to send notifications, then restart the app.",
                error,
            )
        })?;
    if let Ok(executable) = std::env::current_exe() {
        let icon_path = executable.to_string_lossy().into_owned();
        key.set_value("IconUri", &icon_path).map_err(|error| {
            NativeError::operation(
                "NOTIFICATION_IDENTITY_FAILED",
                "Windows notifications could not use the Kaede app identity. Restart the app; if this continues, reinstall Kaede.",
                error,
            )
        })?;
    }
    Ok(())
}

#[cfg(not(target_os = "windows"))]
#[allow(clippy::unnecessary_wraps)]
fn prepare_native_notifications() -> Result<(), NativeError> {
    Ok(())
}

#[cfg(target_os = "windows")]
fn show_native_notification(
    app: &AppHandle,
    title: &str,
    body: &str,
    destination: Option<NotificationDestination>,
) -> Result<(), NativeError> {
    prepare_native_notifications()?;
    let mut toast = tauri_winrt_notification::Toast::new(WINDOWS_NOTIFICATION_APP_ID)
        .title(title)
        .text1(body);
    if let Some(destination) = destination {
        let app = app.clone();
        toast = toast.on_activated(move |_| {
            destination.activate(&app);
            Ok(())
        });
    }
    toast.show()
        .map_err(|error| {
            NativeError::operation(
                "NOTIFICATION_FAILED",
                "Windows did not display the notification. Allow Kaede notifications in Windows Settings and turn off Do Not Disturb, then try again.",
                error,
            )
        })
}

#[cfg(not(target_os = "windows"))]
fn show_native_notification(
    app: &AppHandle,
    title: &str,
    body: &str,
    destination: Option<NotificationDestination>,
) -> Result<(), NativeError> {
    if let Some(destination) = destination {
        #[cfg(target_os = "macos")]
        let _ = notify_rust::set_application(if tauri::is_dev() {
            "com.apple.Terminal"
        } else {
            &app.config().identifier
        });
        let handle = notify_rust::Notification::new()
            .appname("Kaede Chat")
            .summary(title)
            .body(body)
            .action("default", "Open")
            .show()
            .map_err(|e| {
                NativeError::operation(
                    "NOTIFICATION_FAILED",
                    "Your system could not display the notification.",
                    e,
                )
            })?;
        let app = app.clone();
        #[cfg(target_os = "macos")]
        tauri::async_runtime::spawn_blocking(move || {
            handle.wait_for_action(|action| {
                if matches!(action, "default" | "Open") {
                    destination.activate(&app);
                }
            })
        });
        #[cfg(not(target_os = "macos"))]
        tauri::async_runtime::spawn(async move {
            handle
                .wait_for_action_async(|action| {
                    if matches!(action, notify_rust::NotificationResponse::Default) {
                        destination.activate(&app);
                    }
                })
                .await;
        });
        return Ok(());
    }
    app.notification()
        .builder()
        .title(title)
        .body(body)
        .show()
        .map_err(|error| {
            NativeError::operation(
                "NOTIFICATION_FAILED",
                "Your system did not display the notification. Allow Kaede notifications and turn off Do Not Disturb, then try again.",
                error,
            )
        })
}

fn allowed_navigation(url: &url::Url, app_origin: &url::Url) -> bool {
    url.scheme() == app_origin.scheme()
        && url.host_str() == app_origin.host_str()
        && url.port_or_known_default() == app_origin.port_or_known_default()
        && url.username().is_empty()
        && url.password().is_none()
}

fn open_external_navigation(url: &url::Url) {
    if !matches!(url.scheme(), "http" | "https") {
        return;
    }
    let url = url.to_string();
    std::thread::spawn(move || {
        #[cfg(windows)]
        {
            use windows::{Foundation::Uri, System::Launcher, core::HSTRING};

            // Explorer can open Documents instead of following a signed attachment URL.
            let result = Uri::CreateUri(&HSTRING::from(url.as_str()))
                .and_then(|uri| Launcher::LaunchUriAsync(&uri))
                .and_then(|launch| launch.join());
            match result {
                Ok(true) => {}
                Ok(false) => tracing::warn!("Windows declined to open external link"),
                Err(error) => tracing::warn!(code = error.code().0, "could not open external link"),
            }
        }
        #[cfg(not(windows))]
        {
            #[cfg(target_os = "macos")]
            let mut command = std::process::Command::new("open");
            #[cfg(not(target_os = "macos"))]
            let mut command = std::process::Command::new("xdg-open");
            if let Err(error) = command.arg(url).status() {
                tracing::warn!(%error, "could not open external link");
            }
        }
    });
}

#[tauri::command]
#[allow(clippy::needless_pass_by_value)] // Tauri injects state by value.
fn native_diagnostics_status(state: State<'_, NativeState>) -> diagnostics::DiagnosticsStatus {
    state.diagnostics.status()
}

#[tauri::command]
async fn native_diagnostics_set_enabled(
    enabled: bool,
    state: State<'_, NativeState>,
) -> Result<diagnostics::DiagnosticsStatus, NativeError> {
    let mut preferences = state.preferences.write().await;
    let previous = preferences.diagnostics_enabled;
    preferences.diagnostics_enabled = enabled;
    if let Err(error) = preferences.save(&state.paths).await {
        preferences.diagnostics_enabled = previous;
        return Err(NativeError::operation(
            "DIAGNOSTICS_PREF_SAVE_FAILED",
            "Kaede could not save your local diagnostics setting. Check that the app can write to its settings folder and try again.",
            error,
        ));
    }
    drop(preferences);
    state.diagnostics.set_enabled(enabled);
    Ok(state.diagnostics.status())
}

#[tauri::command]
async fn native_diagnostics_record(
    events: Vec<diagnostics::FrontendTelemetryEvent>,
    state: State<'_, NativeState>,
) -> Result<usize, NativeError> {
    let diagnostics = Arc::clone(&state.diagnostics);
    tauri::async_runtime::spawn_blocking(move || diagnostics.record_frontend_batch(events))
        .await
        .map_err(|error| {
            NativeError::operation(
                "DIAGNOSTICS_WRITE_FAILED",
                "Could not record diagnostics.",
                error,
            )
        })
}

async fn collect_voice_snapshot(state: &NativeState) -> Value {
    let ui = state.voice_ui.read().await.clone();
    let voice = state.voice.lock().await;
    let Some(voice) = voice.as_ref() else {
        return json!({
            "state": "disconnected",
            "muted": ui.muted,
            "deafened": ui.deafened,
        });
    };
    let degraded = voice.video_degraded.load(Ordering::Relaxed);
    match voice.status.borrow().clone() {
        VoiceStatus::Disconnected => json!({
            "state": "disconnected",
            "muted": ui.muted,
            "deafened": ui.deafened,
            "video_degraded": degraded,
        }),
        VoiceStatus::Connecting => json!({
            "state": "connecting",
            "muted": ui.muted,
            "deafened": ui.deafened,
            "video_degraded": degraded,
        }),
        VoiceStatus::Reconnecting => json!({
            "state": "reconnecting",
            "muted": ui.muted,
            "deafened": ui.deafened,
            "video_degraded": degraded,
        }),
        VoiceStatus::Failed(message) | VoiceStatus::TransportLost(message) => json!({
            "state": "failed",
            "message": message,
            "muted": ui.muted,
            "deafened": ui.deafened,
            "video_degraded": degraded,
        }),
        VoiceStatus::Connected {
            can_speak,
            can_stream,
            screen_sharing,
            camera_enabled,
            ..
        } => json!({
            "state": "connected",
            "can_speak": can_speak,
            "can_stream": can_stream,
            "screen": screen_sharing,
            "camera": camera_enabled,
            "muted": ui.muted,
            "deafened": ui.deafened,
            "video_degraded": degraded,
        }),
        VoiceStatus::MediaError {
            message,
            can_speak,
            can_stream,
            screen_sharing,
            camera_enabled,
            ..
        } => json!({
            "state": "media_error",
            "message": message,
            "can_speak": can_speak,
            "can_stream": can_stream,
            "screen": screen_sharing,
            "camera": camera_enabled,
            "muted": ui.muted,
            "deafened": ui.deafened,
            "video_degraded": degraded,
        }),
    }
}

#[tauri::command]
#[allow(clippy::too_many_lines)] // Gathers system, device, and window snapshots before opening Save As.
async fn native_diagnostics_export(
    app: AppHandle,
    client_snapshot: Option<Value>,
    state: State<'_, NativeState>,
) -> Result<diagnostics::DiagnosticsExportResult, NativeError> {
    let window = app.get_webview_window("main").ok_or_else(|| {
        NativeError::local(
            "WINDOW_UNAVAILABLE",
            "Kaede could not open the save dialog because the main window is unavailable.",
        )
    })?;
    let status = state.diagnostics.status();
    if !status.enabled && status.log_files == 0 && status.crash_count == 0 {
        return Err(NativeError::local(
            "DIAGNOSTICS_DISABLED",
            "Enable local diagnostics first to record data before creating a diagnostic package.",
        ));
    }

    let preferences = state.preferences.read().await.clone();
    let voice_snapshot = collect_voice_snapshot(&state).await;
    let window_info = json!({
        "scale_factor": window.scale_factor().ok(),
        "inner_size": window.inner_size().ok().map(|size| json!({ "width": size.width, "height": size.height })),
        "outer_size": window.outer_size().ok().map(|size| json!({ "width": size.width, "height": size.height })),
        "is_maximized": window.is_maximized().ok(),
        "is_minimized": window.is_minimized().ok(),
        "is_visible": window.is_visible().ok(),
        "is_focused": window.is_focused().ok(),
    });
    let devices_snapshot = tauri::async_runtime::spawn_blocking(|| {
        let inputs = input_devices().ok().map(|list| {
            list.into_iter()
                .map(|device| {
                    json!({
                        "label": device.label,
                        "is_default": device.is_default,
                        "channels": device.channels,
                        "sample_rate": device.sample_rate,
                    })
                })
                .collect::<Vec<_>>()
        });
        let outputs = output_devices().ok().map(|list| {
            list.into_iter()
                .map(|device| {
                    json!({
                        "label": device.label,
                        "is_default": device.is_default,
                        "channels": device.channels,
                        "sample_rate": device.sample_rate,
                    })
                })
                .collect::<Vec<_>>()
        });
        let cameras = camera_devices().ok().map(|list| {
            list.into_iter()
                .map(|camera| json!({ "label": camera.label }))
                .collect::<Vec<_>>()
        });
        let screens = screen_sources()
            .into_iter()
            .map(|screen| json!({ "label": screen.label, "kind": screen.kind }))
            .collect::<Vec<_>>();
        json!({
            "inputs": inputs,
            "outputs": outputs,
            "cameras": cameras,
            "screens": screens,
        })
    })
    .await
    .unwrap_or(Value::Null);

    let system_info = json!({
        "app_version": env!("CARGO_PKG_VERSION"),
        "os": std::env::consts::OS,
        "arch": std::env::consts::ARCH,
        "family": std::env::consts::FAMILY,
        "diagnostics_status": status,
        "preferences": preferences,
        "window": window_info,
        "voice": voice_snapshot,
        "devices": devices_snapshot,
        "client": client_snapshot.unwrap_or(Value::Null),
    });

    let diagnostics = Arc::clone(&state.diagnostics);
    let (filename, bytes) = tauri::async_runtime::spawn_blocking(move || {
        diagnostics.build_diagnostic_zip(&system_info)
    })
    .await
    .map_err(|error| {
        NativeError::operation(
            "DIAGNOSTICS_EXPORT_FAILED",
            "Kaede could not build the diagnostic package.",
            error,
        )
    })?;

    let mut dialog = rfd::AsyncFileDialog::new()
        .set_parent(&window)
        .set_title("Save Diagnostic Package")
        .add_filter("ZIP archive", &["zip"])
        .set_file_name(&filename);
    if let Ok(directory) = window.app_handle().path().download_dir() {
        dialog = dialog.set_directory(directory);
    }
    let Some(file) = dialog.save_file().await else {
        return Ok(diagnostics::DiagnosticsExportResult {
            saved: false,
            filename: None,
            bytes: None,
        });
    };
    let byte_len = u64::try_from(bytes.len()).unwrap_or(0);
    file.write(&bytes).await.map_err(|error| {
        NativeError::operation(
            "DIAGNOSTICS_SAVE_FAILED",
            "Kaede could not save the diagnostic package. Check the destination folder and try again.",
            error,
        )
    })?;
    Ok(diagnostics::DiagnosticsExportResult {
        saved: true,
        filename: Some(filename),
        bytes: Some(byte_len),
    })
}

#[tauri::command]
async fn native_diagnostics_open_folder(state: State<'_, NativeState>) -> Result<(), NativeError> {
    let directory = state.diagnostics.root_dir().to_path_buf();
    tauri::async_runtime::spawn_blocking(move || {
        std::fs::create_dir_all(&directory)?;
        themes::open_folder(&directory)
    })
    .await
    .map_err(|error| {
        NativeError::operation(
            "DIAGNOSTICS_FOLDER_FAILED",
            "Could not open the diagnostics folder.",
            error,
        )
    })?
    .map_err(|error| {
        NativeError::operation(
            "DIAGNOSTICS_FOLDER_FAILED",
            "Could not open the diagnostics folder in your file manager.",
            error,
        )
    })
}

#[tauri::command]
async fn native_diagnostics_clear(
    state: State<'_, NativeState>,
) -> Result<diagnostics::DiagnosticsStatus, NativeError> {
    let diagnostics = Arc::clone(&state.diagnostics);
    tauri::async_runtime::spawn_blocking(move || diagnostics.clear())
        .await
        .map_err(|error| {
            NativeError::operation(
                "DIAGNOSTICS_CLEAR_FAILED",
                "Kaede could not clear local diagnostic files.",
                error,
            )
        })?
        .map_err(|error| {
            NativeError::operation(
                "DIAGNOSTICS_CLEAR_FAILED",
                "Kaede could not remove one or more diagnostic files.",
                error,
            )
        })?;
    Ok(state.diagnostics.status())
}

#[allow(clippy::too_many_lines)]
fn main() {
    let arguments = std::env::args().collect::<Vec<_>>();
    if arguments.get(1).map(String::as_str) == Some(kaede_turnstile::HELPER_FLAG) {
        tracing_subscriber::fmt()
            .with_env_filter(
                tracing_subscriber::EnvFilter::try_from_default_env()
                    .unwrap_or_else(|_| "kaede=info".into()),
            )
            .init();
        let result = match (arguments.get(2), arguments.get(3), arguments.get(4)) {
            (Some(url), Some(origin), Some(request_id)) => {
                kaede_turnstile::run_helper(url, origin, request_id)
            }
            _ => Err(kaede_platform::PlatformError::Other(
                "verification helper arguments are missing".to_owned(),
            )),
        };
        if let Err(error) = result {
            tracing::error!(%error, "browser verification helper failed");
            eprintln!(
                "Kaede could not complete browser verification. Close the verification window and try again."
            );
            std::process::exit(1);
        }
        return;
    }
    let launched_at_sign_in = is_autostart_launch(&arguments);

    let paths = PlatformPaths::discover().unwrap_or_else(|error| {
        eprintln!(
            "Kaede could not open its private application-data directory ({error}). Check that your account can access the system application-data folder, then restart Kaede."
        );
        std::process::exit(1);
    });
    let (preferences, startup_notice) = match tauri::async_runtime::block_on(
        DesktopPreferences::load(&paths),
    ) {
        Ok(preferences) => (preferences, None),
        Err(error) => {
            eprintln!("desktop preferences could not be loaded ({error}); using defaults");
            (
                    DesktopPreferences::default(),
                    Some(
                        "Kaede could not read your saved desktop settings, so safe defaults were restored. Review and save Voice & Video settings to replace the damaged settings file."
                            .to_owned(),
                    ),
                )
        }
    };
    let diagnostics = diagnostics::DiagnosticsManager::new(
        paths.diagnostics_dir(),
        env!("CARGO_PKG_VERSION"),
        preferences.diagnostics_enabled,
    );
    {
        use tracing_subscriber::{layer::SubscriberExt, util::SubscriberInitExt};
        let filter = tracing_subscriber::EnvFilter::try_from_default_env()
            .unwrap_or_else(|_| "kaede=info".into());
        tracing_subscriber::registry()
            .with(filter)
            .with(tracing_subscriber::fmt::layer())
            .with(diagnostics::DiagnosticsTracingLayer::new(Arc::clone(
                &diagnostics,
            )))
            .init();
    }
    diagnostics::install_panic_hook(Arc::clone(&diagnostics));
    diagnostics.initialize_session();

    if let Err(error) = themes::initialize(&paths.data_dir.join("themes")) {
        tracing::warn!(%error, "desktop themes could not be initialized");
    }
    let (voice_restart_tx, mut voice_restart_rx) = mpsc::unbounded_channel();
    let push_to_talk_sender = Arc::new(SyncMutex::new(None::<mpsc::UnboundedSender<VoiceCommand>>));
    let hotkey = Arc::new(SyncMutex::new(HotkeyRegistration {
        pressed: BTreeSet::new(),
        push_to_talk: None,
        priority_push_to_talk: None,
        toggle_mute: None,
        toggle_deafen: None,
        status: "Push to talk is disabled; priority push to talk is disabled.".to_owned(),
    }));
    let state = NativeState {
        instance: RwLock::new(None),
        account: RwLock::new(None),
        restore_lock: Mutex::new(()),
        revoked_media: RwLock::new(BTreeMap::new()),
        pending_mfa: Mutex::new(None),
        gateway: RwLock::new(None),
        gateway_generation: AtomicU64::new(0),
        attached_gateway: Mutex::new(None),
        gateway_changed: Notify::new(),
        voice: Mutex::new(None),
        input_test: Mutex::new(None),
        voice_target: RwLock::new(None),
        voice_video: Mutex::new(None),
        voice_install: VoiceInstallFence::new(),
        voice_restart: voice_restart_tx,
        voice_ui: RwLock::new(VoiceUiState::default()),
        voice_volumes: RwLock::new(BTreeMap::new()),
        push_to_talk_sender,
        hotkey,
        preferences: RwLock::new(preferences),
        paths,
        diagnostics,
    };

    tauri::Builder::default()
        // WebView2 also injects startup scripts into third-party player frames.
        .plugin(
            tauri::plugin::Builder::<_, ()>::new("prototype-protection")
                .js_init_script("if (window === window.top) Object.freeze(Object.prototype);")
                .build(),
        )
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .plugin(tauri_plugin_autostart::init(
            MacosLauncher::LaunchAgent,
            Some(vec![AUTOSTART_ARGUMENT]),
        ))
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_handler(|app, shortcut, event| {
                    handle_voice_shortcut(app, shortcut, event.state == ShortcutState::Pressed);
                })
                .build(),
        )
        .plugin(tauri_plugin_single_instance::init(
            |app, arguments, _working_directory| {
                if !is_autostart_launch(&arguments) {
                    show_main_window(app);
                }
            },
        ))
        .manage(state)
        .manage(hevc::Decoders::default())
        .setup(move |app| {
            #[cfg(target_os = "windows")]
            windows_hotkeys::start(app.handle().clone());
            let voice_restart_handle = app.handle().clone();
            tauri::async_runtime::spawn(async move {
                while let Some(request) = voice_restart_rx.recv().await {
                    let state = voice_restart_handle.state::<NativeState>();
                    let Some((generation, target)) = state
                        .voice_install
                        .reserve_restart_if_current(request.generation, &state.voice_target)
                        .await
                    else {
                        continue;
                    };
                    if let Err(error) =
                        join_native_voice_reserved(target, None, &state, generation).await
                    {
                        tracing::warn!(?error, "native voice grant refresh failed");
                        if let Some(_install_guard) =
                            state.voice_install.lock_if_current(generation).await
                            && let Some(voice) = state.voice.lock().await.as_ref()
                        {
                            voice.mark_failed(error.message.clone());
                        }
                    }
                }
            });
            // Warm the persisted account and OS credential vault immediately.
            // The frontend and configured_api also await/retry this same
            // serialized operation, which closes the hard-restart race.
            let restore_handle = app.handle().clone();
            tauri::async_runtime::spawn(async move {
                let state = restore_handle.state::<NativeState>();
                if let Err(error) = restore_known_account(&state, None).await {
                    tracing::warn!(?error, "desktop session could not be restored at startup");
                }
            });
            let app_origin = if cfg!(dev) {
                app.config().build.dev_url.clone()
            } else {
                None
            };
            let app_origin = match app_origin {
                Some(origin) => origin,
                None => url::Url::parse(if cfg!(target_os = "windows") {
                    "http://tauri.localhost"
                } else {
                    "tauri://localhost"
                })?,
            };
            let builder = WebviewWindowBuilder::new(app, "main", WebviewUrl::App("index.html".into()));
            #[cfg(windows)]
            let builder = builder.background_color(windows_webview::initial_background_color());
            let window = builder
                    .title(format!("Kaede Chat · {}", env!("CARGO_PKG_VERSION")))
                    .inner_size(1360.0, 860.0)
                    .min_inner_size(920.0, 620.0)
                    .resizable(true)
                    .visible(!launched_at_sign_in)
                    .center()
                    .disable_drag_drop_handler()
                    .on_new_window(|url, _features| {
                        open_external_navigation(&url);
                        tauri::webview::NewWindowResponse::Deny
                    })
                    .on_navigation(move |url| {
                        if allowed_navigation(url, &app_origin) {
                            return true;
                        }
                        open_external_navigation(url);
                        false
                    })
                    .build()?;
            #[cfg(windows)]
            windows_webview::monitor(&window);
            if let Some(notice) = startup_notice.as_deref()
                && let Err(error) =
                    show_native_notification(app.handle(), "Desktop settings were reset", notice, None)
            {
                tracing::warn!(?error, "desktop settings warning could not be displayed");
            }
            {
                let state = app.state::<NativeState>();
                let preferences = state.preferences.blocking_read().clone();
                let mut hotkey = state.hotkey.lock();
                if let Err(error) = replace_global_hotkeys(
                    app.handle(),
                    &mut hotkey,
                    preferences.push_to_talk_hotkey.as_deref(),
                    preferences.priority_push_to_talk_hotkey.as_deref(),
            preferences.toggle_mute_hotkey.as_deref(),
            preferences.toggle_deafen_hotkey.as_deref(),
                ) {
                    hotkey.status = error.message;
                }
            }
            let _ = window.set_title(&format!("Kaede Chat · {}", env!("CARGO_PKG_VERSION")));
            let video_app = app.handle().clone();
            tauri::async_runtime::spawn(async move {
                loop {
                    tokio::time::sleep(Duration::from_millis(250)).await;
                    let state = video_app.state::<NativeState>();
                    let voice = state.voice.lock().await;
                    if let Some(voice) = voice.as_ref() {
                        let detached = video_app.get_webview_window("voice-video");
                        let attached = detached.is_none();
                        let presentation = detached.or_else(|| video_app.get_webview_window("main"));
                        let visible = presentation.is_some_and(|window|
                            window.is_visible().unwrap_or(false) && !window.is_minimized().unwrap_or(true));
                        let _ = voice.commands.send(VoiceCommand::SetVideoVisible {
                            remote: visible, local_preview: attached && visible,
                        });
                    } else if let Some(window) = video_app.get_webview_window("voice-video") {
                        let _ = window.close();
                    }
                }
            });
            let show = MenuItem::with_id(app, "show", "Show Kaede Chat", true, None::<&str>)?;
            let leave_voice =
                MenuItem::with_id(app, "leave_voice", "Leave voice", true, None::<&str>)?;
            let quit = MenuItem::with_id(app, "quit", "Quit", true, None::<&str>)?;
            let menu = Menu::with_items(app, &[&show, &leave_voice, &quit])?;
            app.manage(NativeLanguageMenu { show, leave_voice, quit });
            let mut tray = TrayIconBuilder::with_id(MAIN_TRAY_ID)
                .tooltip("Kaede Chat")
                .menu(&menu)
                .show_menu_on_left_click(false)
                .on_menu_event(|app, event| match event.id.as_ref() {
                    "show" => show_main_window(app),
                    "leave_voice" => {
                        let app = app.clone();
                        tauri::async_runtime::spawn(async move {
                            let state = app.state::<NativeState>();
                            leave_active_voice(&state).await;
                        });
                    }
                    "quit" => app.exit(0),
                    _ => {}
                })
                .on_tray_icon_event(|tray, event| {
                    if matches!(
                        event,
                        TrayIconEvent::Click {
                            button: MouseButton::Left,
                            button_state: MouseButtonState::Up,
                            ..
                        }
                    ) {
                        show_main_window(tray.app_handle());
                    }
                });
            if let Some(icon) = app.default_window_icon() {
                tray = tray.icon(icon.clone());
            }
            tray.build(app)?;
            Ok(())
        })
        .on_page_load(|webview, payload| {
            if matches!(payload.event(), tauri::webview::PageLoadEvent::Started) {
                webview.state::<hevc::Decoders>().detach(webview.label());
            }
        })
        .on_window_event(|window, event| {
            if matches!(event, tauri::WindowEvent::Destroyed) {
                window.state::<hevc::Decoders>().detach(window.label());
            }
            let diagnostics = &window.state::<NativeState>().diagnostics;
            match event {
                tauri::WindowEvent::CloseRequested { api, .. } if window.label() == "main" => {
                    api.prevent_close();
                    let _ = window.hide();
                }
                tauri::WindowEvent::ScaleFactorChanged {
                    scale_factor,
                    new_inner_size,
                    ..
                } => {
                    diagnostics.record_window_geometry(
                        window.label(), new_inner_size.width, new_inner_size.height, Some(*scale_factor),
                    );
                }
                tauri::WindowEvent::ThemeChanged(theme) => {
                    diagnostics.record_native(
                        "window",
                        "theme_changed",
                        "info",
                        &json!({
                            "window": window.label(),
                            "theme": format!("{theme:?}"),
                        }),
                    );
                }
                tauri::WindowEvent::Resized(size) => {
                    diagnostics.record_window_geometry(window.label(), size.width, size.height, None);
                }
                tauri::WindowEvent::Destroyed => {
                    diagnostics.record_native(
                        "window",
                        "destroyed",
                        "info",
                        &json!({ "window": window.label() }),
                    );
                }
                _ => {}
            }
        })
        .invoke_handler(tauri::generate_handler![
            native_themes,
            native_open_themes_folder,
            native_platform_info,
            native_set_menu_language,
            native_update_check,
            native_update_install,
            native_autostart_status,
            native_autostart_set,
            native_taskbar_pin_status,
            native_taskbar_pin_request,
            native_diagnostics_status,
            native_diagnostics_set_enabled,
            native_diagnostics_record,
            native_diagnostics_export,
            native_diagnostics_open_folder,
            native_diagnostics_clear,
            native_set_instance,
            native_restore_session,
            native_saved_accounts,
            native_switch_account,
            native_forget_account,
            native_api_request,
            native_cache_free_bytes,
            native_cache_seed,
            native_media_request,
            hevc::native_hevc_available,
            hevc::native_hevc_packet,
            native_revoke_media,
            native_tracker_image,
            native_soundboard_media,
            native_upload_object,
            native_save_attachment,
            native_gateway_next,
            native_gateway_command,
            native_audio_devices,
            native_camera_devices,
            native_screen_audio_apps,
            native_screen_thumbnail,
            native_test_input,
            native_stop_input_test,
            native_test_output,
            native_voice_join,
            native_voice_control,
            native_voice_volume,
            native_media_quality_set,
            native_voice_leave,
            native_voice_status,
            native_voice_next_video,
            native_voice_video_window,
            native_voice_video_detached,
            native_preferences_get,
            native_preferences_set,
            native_hotkey_status,
            native_notifications_prepare,
            native_notify,
            native_set_unread_badge,
        ])
        .build(tauri::generate_context!())
        .unwrap_or_else(|error| {
            tracing::error!(%error, "desktop application failed to start");
            eprintln!(
                "Kaede could not start its desktop window. Restart the app; if it keeps failing, check the system logs or reinstall Kaede."
            );
            std::process::exit(1);
        })
        .run(|app_handle, event| {
            if matches!(event, tauri::RunEvent::Exit) {
                app_handle.state::<NativeState>().diagnostics.mark_clean_exit();
            }
        });
}

fn show_main_window(app: &tauri::AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.show();
        let _ = window.unminimize();
        let _ = window.set_focus();
    }
}

#[cfg(test)]
mod tests {
    use std::{
        collections::{BTreeMap, BTreeSet},
        error::Error,
    };

    use kaede_api::ApiClientError;
    use kaede_auth::AuthError;
    use kaede_protocol::{ApiError, Domain};
    use reqwest::StatusCode;
    use serde_json::Value;

    use super::{
        GatewayCommand, HotkeyRegistration, InstalledVoiceTarget, InvokeBody, NativeError,
        NativeRequest, PublicDownloadPolicy, VoiceCommand, VoiceInstallFence, VoiceRestartRequest,
        VoiceTarget, attachment_save_payload, configured_hotkey, decode_gateway_command,
        forward_voice_restart, hotkey_status, hotkeys_conflict, invoke_body_bytes,
        is_autostart_launch, native_forward_headers, parse_native_upload_payload,
        release_voice_hotkeys, submitted_password_kdf_version, valid_sha256,
        validate_attachment_media_path, validate_link_preview_media_path,
        validate_native_password_request, validate_soundboard_media_url,
    };

    #[test]
    fn native_voice_grant_replaces_the_bearer_and_retains_routing() {
        let mut body = serde_json::json!({
            "token": "server-token", "url": "wss://voice.example", "room": "g.1.2",
            "connection_id": "connection-one", "generation": 1,
            "expires_at": "2030-01-01T00:00:00Z", "can_speak": true, "can_stream": false,
            "bitrate": 64000, "user_limit": 0, "rtc_region": null, "video_quality_mode": 1,
            "e2ee": false
        });
        let pending = super::PendingVoiceGrants::default();
        let routing = serde_json::json!({"region": "test"});
        assert!(super::retain_native_grant(&pending, &mut body, Some(routing.clone())).is_ok());
        let retained = pending.lock();
        let first = &retained[0];
        assert!(uuid::Uuid::parse_str(&first.handle).is_ok());
        assert_eq!(body["token"], first.handle);
        assert_eq!(first.connection_id, "connection-one");
        assert_eq!(first.routing.as_ref(), Some(&routing));
        assert!(!body.to_string().contains("server-token"));
    }

    #[test]
    fn audio_devices_hot_swap_and_publish_options_apply_on_join() {
        let base = super::DesktopPreferences::default();
        let mut switched_devices = base.clone();
        switched_devices.input_device = Some(super::DevicePreference {
            id: "mic-2".to_owned(),
            label: "USB mic".to_owned(),
        });
        switched_devices.output_device = Some(super::DevicePreference {
            id: "out-2".to_owned(),
            label: "Headphones".to_owned(),
        });
        assert!(super::audio_capture_or_output_changed(
            &base,
            &switched_devices
        ));

        let mut next_join = base.clone();
        next_join.audio_quality = super::AudioQualityPreference::High;
        next_join.opus_dtx = !base.opus_dtx;
        assert!(!super::audio_capture_or_output_changed(&base, &next_join));
        let publish = super::media_publish_settings(&next_join);
        assert_eq!(publish.audio_max_bitrate, 96_000);
        assert_eq!(publish.opus_dtx, next_join.opus_dtx);
    }

    #[test]
    fn private_response_media_is_bound_to_its_attachment_authority() {
        let path = "/api/v1/interactions/1@chat.example/responses/2@chat.example/attachments/3@chat.example/original";
        assert_eq!(validate_attachment_media_path(path).ok(), Some(&path[1..]));
        assert_eq!(
            super::attachment_ref_for_media_path(path).as_deref(),
            Some("3@chat.example")
        );
        assert!(
            validate_attachment_media_path(&path.replace("3@chat.example", "3@peer.example"))
                .is_err()
        );
    }

    #[test]
    fn attachment_save_payload_preserves_bytes_and_rejects_invalid_names() {
        fn payload(filename: &[u8], contents: &[u8]) -> Vec<u8> {
            let mut payload = u32::try_from(filename.len())
                .unwrap_or_default()
                .to_le_bytes()
                .to_vec();
            payload.extend_from_slice(filename);
            payload.extend_from_slice(contents);
            payload
        }

        let contents = [0, 1, 255];
        let valid = payload("../folder\\写真.png".as_bytes(), &contents);
        assert_eq!(
            attachment_save_payload(&valid),
            Some(("写真.png", contents.as_slice()))
        );
        assert_eq!(
            attachment_save_payload(&payload(b"empty.txt", &[])),
            Some(("empty.txt", &[][..]))
        );
        for filename in [b"".as_slice(), b"..", b"folder/", b"bad\0name", &[255]] {
            assert!(attachment_save_payload(&payload(filename, &contents)).is_none());
        }
        assert!(attachment_save_payload(&[1, 0, 0]).is_none());
        assert!(attachment_save_payload(&[10, 0, 0, 0, b'a']).is_none());
        assert!(attachment_save_payload(&u32::MAX.to_le_bytes()).is_none());
    }

    #[test]
    fn invoke_body_bytes_accepts_raw_and_json_postmessage_fallback() {
        let raw = InvokeBody::Raw(vec![0, 1, 255]);
        assert_eq!(invoke_body_bytes(&raw).as_deref(), Some(&[0, 1, 255][..]));

        let fallback = InvokeBody::Json(serde_json::json!([0, 1, 255]));
        assert_eq!(
            invoke_body_bytes(&fallback).as_deref(),
            Some(&[0, 1, 255][..])
        );

        assert!(invoke_body_bytes(&InvokeBody::Json(serde_json::json!([256]))).is_none());
        assert!(invoke_body_bytes(&InvokeBody::Json(serde_json::json!([-1]))).is_none());
        assert!(invoke_body_bytes(&InvokeBody::Json(serde_json::json!({"0": 1}))).is_none());
    }

    #[test]
    fn parse_native_upload_payload_accepts_raw_and_json_postmessage_fallback()
    -> Result<(), Box<dyn Error>> {
        let jpeg = vec![0xff, 0xd8, 0xff, 0xdb, 0x00, 0x04, 0x00, 0x00, 0xff, 0xd9];
        let ticket_json = serde_json::to_vec(&serde_json::json!({
            "upload_url": "https://media.kaede.chat/upload/icon",
            "content_type": "image/jpeg",
            "size": jpeg.len(),
            "upload_headers": { "x-amz-acl": "private" }
        }))?;
        let ticket_len = u32::try_from(ticket_json.len())?;
        let mut frame = Vec::with_capacity(4 + ticket_json.len() + jpeg.len());
        frame.extend_from_slice(&ticket_len.to_le_bytes());
        frame.extend_from_slice(&ticket_json);
        frame.extend_from_slice(&jpeg);

        for body in [
            InvokeBody::Raw(frame.clone()),
            InvokeBody::Json(Value::Array(
                frame.iter().map(|byte| Value::from(*byte)).collect(),
            )),
        ] {
            let Ok((ticket, bytes)) = parse_native_upload_payload(&body) else {
                panic!("valid upload payload must parse");
            };
            assert_eq!(ticket.upload_url, "https://media.kaede.chat/upload/icon");
            assert_eq!(ticket.content_type, "image/jpeg");
            assert_eq!(ticket.size, u64::try_from(jpeg.len())?);
            assert_eq!(
                ticket.upload_headers.get("x-amz-acl").map(String::as_str),
                Some("private")
            );
            assert_eq!(bytes.as_ref(), jpeg.as_slice());
        }

        let Err(invalid) = parse_native_upload_payload(&InvokeBody::Json(serde_json::json!({})))
        else {
            panic!("non-array JSON body must be rejected");
        };
        assert_eq!(invalid.code, "INVALID_UPLOAD_BODY");
        assert_eq!(
            invalid.message,
            "Kaede could not read the selected file. Select it again and retry the upload."
        );

        let Err(truncated) = parse_native_upload_payload(&InvokeBody::Raw(vec![10, 0, 0, 0, b'{']))
        else {
            panic!("truncated ticket frame must be rejected");
        };
        assert_eq!(truncated.code, "INVALID_UPLOAD_BODY");
        Ok(())
    }

    #[test]
    fn link_preview_media_path_validation_matches_backend_token_contract() {
        let valid = format!("/api/v1/link-previews/media/{}", "a1".repeat(24));
        assert_eq!(validate_link_preview_media_path(&valid), Some(&valid[1..]));
        assert!(validate_link_preview_media_path(&format!("{valid}?extra=1")).is_none());
        assert!(validate_link_preview_media_path("/api/v1/link-previews/media/short").is_none());
        assert!(
            validate_link_preview_media_path(&format!(
                "/api/v1/link-previews/media/{}",
                "A1".repeat(24)
            ))
            .is_none()
        );
        assert!(
            validate_link_preview_media_path("//evil.example/api/v1/link-previews/media/0")
                .is_none()
        );
    }

    #[test]
    fn voice_shortcuts_are_distinct_and_report_both_states() {
        let Ok(normal) = configured_hotkey(
            Some("Ctrl+Shift+Space"),
            "INVALID_PUSH_TO_TALK_HOTKEY",
            "push-to-talk",
        ) else {
            panic!("normal shortcut must parse");
        };
        let Ok(same) = configured_hotkey(
            Some("Ctrl+Shift+Space"),
            "INVALID_PRIORITY_PUSH_TO_TALK_HOTKEY",
            "priority push-to-talk",
        ) else {
            panic!("equivalent priority shortcut must parse");
        };
        assert!(hotkeys_conflict(normal.as_ref(), same.as_ref()));

        let Ok(priority) = configured_hotkey(
            Some("Alt+Shift+Space"),
            "INVALID_PRIORITY_PUSH_TO_TALK_HOTKEY",
            "priority push-to-talk",
        ) else {
            panic!("priority shortcut must parse");
        };
        assert!(!hotkeys_conflict(normal.as_ref(), priority.as_ref()));
        let registration = HotkeyRegistration {
            pressed: BTreeSet::new(),
            push_to_talk: normal,
            priority_push_to_talk: priority,
            toggle_mute: None,
            toggle_deafen: None,
            status: String::new(),
        };
        let status = hotkey_status(&registration);
        assert!(status.contains("Ctrl+Shift+Space"));
        assert!(status.contains("Alt+Shift+Space"));
    }

    #[test]
    fn queued_shortcut_presses_preserve_both_releases() {
        let (sender, mut receiver) = tokio::sync::mpsc::unbounded_channel();
        for _ in 0..3 {
            assert!(sender.send(VoiceCommand::SetPushToTalk(true)).is_ok());
        }
        release_voice_hotkeys(Some(&sender));

        for _ in 0..3 {
            assert!(matches!(
                receiver.try_recv(),
                Ok(VoiceCommand::SetPushToTalk(true))
            ));
        }
        assert!(matches!(
            receiver.try_recv(),
            Ok(VoiceCommand::SetPushToTalk(false))
        ));
        assert!(matches!(
            receiver.try_recv(),
            Ok(VoiceCommand::SetPriorityPushToTalk(false))
        ));
    }

    fn plaintext_voice_target() -> VoiceTarget {
        VoiceTarget {
            reference: "1@example.com".to_owned(),
            is_call: false,
            expected_policy: kaede_voice::ExpectedVoicePolicy {
                e2ee: false,
                room: "voice-room".to_owned(),
                channel_id: "1".to_owned(),
                channel_domain: "example.com".to_owned(),
                bitrate: 64_000,
                user_limit: 0,
                rtc_region: None,
                video_quality_mode: 1,
                encryption_policy_generation: None,
                encryption_epoch: None,
                media_protocol: None,
                media_suite: None,
                media_session_id: None,
                media_epoch: None,
            },
            e2ee_key: None,
            sender_device_id: None,
            connection_id: "voice-connection".to_owned(),
            routing: None,
        }
    }

    fn derived_password() -> String {
        "A".repeat(43)
    }

    #[tokio::test]
    async fn account_switch_cancels_old_poll_and_preserves_new_ready() {
        use super::next_account_gateway_event;
        use serde_json::json;
        use std::sync::atomic::{AtomicU64, Ordering};
        use tokio::sync::{Mutex, Notify, mpsc};

        let (old_sender, old_receiver) = mpsc::unbounded_channel();
        let (new_sender, new_receiver) = mpsc::unbounded_channel();
        let old_receiver = Mutex::new(old_receiver);
        let new_receiver = Mutex::new(new_receiver);
        let generation = AtomicU64::new(1);
        let changed = Notify::new();
        let old_poll = next_account_gateway_event(&old_receiver, &generation, &changed, 1);
        let switch = async {
            tokio::task::yield_now().await;
            generation.store(2, Ordering::SeqCst);
            changed.notify_waiters();
            assert!(old_sender.send(json!({"t": "MESSAGE_CREATE"})).is_ok());
            assert!(new_sender.send(json!({"t": "READY"})).is_ok());
        };
        let (result, ()) = tokio::join!(old_poll, switch);
        assert_eq!(result, None);
        assert_eq!(
            next_account_gateway_event(&old_receiver, &generation, &changed, 1).await,
            None
        );
        assert_eq!(
            next_account_gateway_event(&new_receiver, &generation, &changed, 2).await,
            Some(json!({"t": "READY"}))
        );
    }

    #[tokio::test]
    async fn voice_install_fence_rejects_superseded_completion() {
        let fence = VoiceInstallFence::new();
        let first = fence.begin().await;
        let second = fence.begin().await;

        assert!(fence.lock_if_current(first).await.is_none());
        assert!(fence.lock_if_current(second).await.is_some());
    }

    #[tokio::test]
    async fn voice_install_fence_invalidates_an_unpublished_join() {
        let fence = VoiceInstallFence::new();
        let joining = fence.begin().await;
        drop(fence.invalidate().await);

        assert!(fence.lock_if_current(joining).await.is_none());
    }

    #[tokio::test]
    async fn voice_restart_snapshot_and_generation_share_the_leave_fence() {
        let fence = VoiceInstallFence::new();
        let installed = fence.begin().await;
        let target = tokio::sync::RwLock::new(Some(InstalledVoiceTarget {
            generation: installed,
            target: plaintext_voice_target(),
        }));
        let Some((restart, _)) = fence.reserve_restart(&target).await else {
            panic!("an active voice target should reserve a restart generation");
        };

        let leave_guard = fence.invalidate().await;
        *target.write().await = None;
        drop(leave_guard);

        assert!(fence.lock_if_current(restart).await.is_none());
        assert!(fence.reserve_restart(&target).await.is_none());
    }

    #[tokio::test]
    async fn stale_voice_grant_forwards_one_restart_request() {
        let (grant_stale, receiver) = tokio::sync::watch::channel(false);
        let (restart, mut requests) = tokio::sync::mpsc::unbounded_channel();
        let forwarding = tokio::spawn(forward_voice_restart(receiver, 7, restart));

        assert!(grant_stale.send(true).is_ok());
        assert_eq!(
            requests.recv().await,
            Some(VoiceRestartRequest { generation: 7 })
        );
        assert!(forwarding.await.is_ok());
        assert!(requests.try_recv().is_err());
    }

    #[tokio::test]
    async fn voice_permission_restart_is_deduplicated_and_room_fenced() {
        let fence = VoiceInstallFence::new();
        let installed = fence.begin().await;
        let target = tokio::sync::RwLock::new(Some(InstalledVoiceTarget {
            generation: installed,
            target: plaintext_voice_target(),
        }));
        let Some((restart, retained)) = fence.reserve_restart_if_current(installed, &target).await
        else {
            panic!("the installed room should reserve one restart");
        };

        assert_eq!(retained.reference, "1@example.com");
        assert!(
            fence
                .reserve_restart_if_current(installed, &target)
                .await
                .is_none()
        );
        assert!(fence.lock_if_current(restart).await.is_some());

        let stale_room = restart;
        let current_room = fence.begin().await;
        assert!(
            fence
                .reserve_restart_if_current(stale_room, &target)
                .await
                .is_none()
        );
        assert!(
            fence
                .reserve_restart_if_current(current_room, &target)
                .await
                .is_none()
        );
    }

    #[tokio::test]
    async fn preference_restart_cannot_supersede_an_explicit_join() {
        let fence = VoiceInstallFence::new();
        let installed = fence.begin().await;
        let target = tokio::sync::RwLock::new(Some(InstalledVoiceTarget {
            generation: installed,
            target: plaintext_voice_target(),
        }));

        let joining = fence.begin().await;

        assert!(fence.reserve_restart(&target).await.is_none());
        assert!(fence.lock_if_current(joining).await.is_some());
    }

    fn password_kdf(include_vault_salt: bool) -> serde_json::Value {
        if include_vault_salt {
            serde_json::json!({
                "version": 2,
                "algorithm": "PBKDF2-SHA256",
                "iterations": 600_000,
                "auth_salt": "A".repeat(22),
                "vault_salt": "A".repeat(22),
            })
        } else {
            serde_json::json!({
                "version": 2,
                "algorithm": "PBKDF2-SHA256",
                "iterations": 600_000,
                "auth_salt": "A".repeat(22),
            })
        }
    }

    fn assert_invalid_password_request(method: &str, path: &str, body: &serde_json::Value) {
        let Err(error) = validate_native_password_request(method, path, body) else {
            panic!("malformed password request should be rejected: {method} {path}");
        };
        assert_eq!(error.code, "INVALID_PASSWORD_PROTOCOL");
    }

    #[test]
    fn autostart_argument_is_detected_without_hiding_regular_launches() {
        assert!(is_autostart_launch(&[
            "kaede-chat".to_owned(),
            "--kaede-autostart".to_owned()
        ]));
        assert!(!is_autostart_launch(&["kaede-chat".to_owned()]));
    }

    #[test]
    fn gateway_command_decoder_preserves_qualified_soundboard_and_voice_state() {
        let Ok(GatewayCommand::RequestSoundboardSounds { guilds }) = decode_gateway_command(
            "request_soundboard_sounds",
            &serde_json::json!({
                "guilds": [
                    {"guild_id": "7", "guild_domain": "alpha.example"},
                    {"guild_id": "7", "guild_domain": "beta.example"},
                ],
            }),
        ) else {
            panic!("qualified soundboard guilds should decode");
        };
        assert_eq!(
            guilds,
            vec![
                ("7".to_owned(), "alpha.example".to_owned()),
                ("7".to_owned(), "beta.example".to_owned()),
            ]
        );

        let Ok(GatewayCommand::RequestChannelInfo {
            guild_id,
            guild_domain,
            fields,
        }) = decode_gateway_command(
            "request_channel_info",
            &serde_json::json!({
                "guild_id": "7",
                "guild_domain": "alpha.example",
                "fields": ["status", "voice_start_time"],
            }),
        )
        else {
            panic!("qualified channel info request should decode");
        };
        assert_eq!(guild_id, "7");
        assert_eq!(guild_domain, "alpha.example");
        assert_eq!(fields, ["status", "voice_start_time"]);

        let Ok(GatewayCommand::VoiceState {
            self_mute,
            self_deaf,
        }) = decode_gateway_command(
            "voice_state",
            &serde_json::json!({"self_mute": true, "self_deaf": false}),
        )
        else {
            panic!("voice state should decode");
        };
        assert!(self_mute);
        assert!(!self_deaf);
    }

    fn assert_invalid_gateway_commands<const N: usize>(cases: [(&str, Value); N]) {
        for (command, payload) in cases {
            let Err(error) = decode_gateway_command(command, &payload) else {
                panic!("ambiguous gateway command should be rejected: {command}");
            };
            assert!(matches!(
                error.code.as_str(),
                "INVALID_GATEWAY_COMMAND" | "INVALID_NATIVE_ARGUMENT"
            ));
        }
    }

    #[test]
    fn gateway_decoder_rejects_ambiguous_soundboard_and_voice_payloads() {
        let oversized_guilds = (1..=101)
            .map(|id| {
                serde_json::json!({
                    "guild_id": id.to_string(),
                    "guild_domain": "alpha.example",
                })
            })
            .collect::<Vec<_>>();
        assert_invalid_gateway_commands([
            (
                "voice_state",
                serde_json::json!({"self_mute": 1, "self_deaf": false}),
            ),
            (
                "voice_state",
                serde_json::json!({"self_mute": false, "self_deaf": false, "extra": true}),
            ),
            (
                "request_soundboard_sounds",
                serde_json::json!({"guilds": [{"guild_id": "7"}]}),
            ),
            (
                "request_soundboard_sounds",
                serde_json::json!({"guilds": []}),
            ),
            (
                "request_soundboard_sounds",
                serde_json::json!({
                    "guilds": [
                        {"guild_id": "7", "guild_domain": "alpha.example"},
                        {"guild_id": "7", "guild_domain": "alpha.example"},
                    ],
                }),
            ),
            (
                "request_soundboard_sounds",
                serde_json::json!({
                    "guilds": [{"guild_id": "07", "guild_domain": "alpha.example"}],
                }),
            ),
            (
                "request_soundboard_sounds",
                serde_json::json!({
                    "guilds": [{"guild_id": "7", "guild_domain": "Alpha.Example"}],
                }),
            ),
            (
                "request_soundboard_sounds",
                serde_json::json!({
                    "guilds": [{
                        "guild_id": "7",
                        "guild_domain": "alpha.example",
                        "extra": true,
                    }],
                }),
            ),
            (
                "request_soundboard_sounds",
                serde_json::json!({
                    "guilds": [{"guild_id": "7", "guild_domain": "alpha.example"}],
                    "extra": true,
                }),
            ),
            (
                "request_soundboard_sounds",
                serde_json::json!({"guilds": oversized_guilds}),
            ),
        ]);
    }

    #[test]
    fn gateway_decoder_rejects_ambiguous_channel_info_payloads() {
        assert_invalid_gateway_commands([
            (
                "request_channel_info",
                serde_json::json!({
                    "guild_id": "7",
                    "guild_domain": "alpha.example",
                    "fields": [],
                }),
            ),
            (
                "request_channel_info",
                serde_json::json!({
                    "guild_id": "7",
                    "guild_domain": "alpha.example",
                    "fields": ["status", "status"],
                }),
            ),
            (
                "request_channel_info",
                serde_json::json!({
                    "guild_id": "7",
                    "guild_domain": "alpha.example",
                    "fields": ["unknown"],
                }),
            ),
            (
                "request_channel_info",
                serde_json::json!({
                    "guild_id": "07",
                    "guild_domain": "alpha.example",
                    "fields": ["status"],
                }),
            ),
            (
                "request_channel_info",
                serde_json::json!({
                    "guild_id": "7",
                    "guild_domain": "alpha.example",
                    "fields": ["status"],
                    "extra": true,
                }),
            ),
            ("unknown", serde_json::json!({})),
        ]);
    }

    #[test]
    fn native_request_headers_are_case_insensitive_and_fail_closed() {
        let request = NativeRequest {
            method: "PATCH".to_owned(),
            path: "/guilds/1".to_owned(),
            body: Some(serde_json::json!({"name": "Community"})),
            if_match: Some("\"version-3\"".to_owned()),
            headers: BTreeMap::from([(
                "x-AuDiT-LoG-ReAsOn".to_owned(),
                "keep the audit trail useful".to_owned(),
            )]),
        };
        let Ok(forwarded) = native_forward_headers(&request) else {
            panic!("allowlisted headers should be accepted");
        };
        assert_eq!(forwarded.if_match.as_deref(), Some("\"version-3\""));
        assert_eq!(
            forwarded.audit_log_reason.as_deref(),
            Some("keep the audit trail useful")
        );

        for headers in [
            BTreeMap::from([(
                "Authorization".to_owned(),
                "Bearer attacker-controlled".to_owned(),
            )]),
            BTreeMap::from([("If-Match".to_owned(), "different-version".to_owned())]),
            BTreeMap::from([
                ("X-Audit-Log-Reason".to_owned(), "first".to_owned()),
                ("x-audit-log-reason".to_owned(), "second".to_owned()),
            ]),
            BTreeMap::from([(
                "x-audit-log-reason".to_owned(),
                "reason\r\nInjected: yes".to_owned(),
            )]),
            BTreeMap::from([("if-match".to_owned(), "version\r\nInjected: yes".to_owned())]),
        ] {
            let rejected = NativeRequest {
                headers,
                ..request.clone()
            };
            let Err(error) = native_forward_headers(&rejected) else {
                panic!("unsafe headers must fail closed");
            };
            assert_eq!(error.code, "INVALID_NATIVE_HEADER");
        }
    }

    #[test]
    fn password_protocol_version_is_required_and_only_accepts_version_two() {
        let Err(missing) = submitted_password_kdf_version(&serde_json::json!({})) else {
            panic!("missing password protocol should be rejected");
        };
        assert_eq!(missing.code, "INVALID_PASSWORD_PROTOCOL");
        assert_eq!(
            submitted_password_kdf_version(&serde_json::json!({"password_kdf_version": 2})).ok(),
            Some(2)
        );
        for version in [0, 1, 3] {
            let Err(error) = submitted_password_kdf_version(
                &serde_json::json!({"password_kdf_version": version}),
            ) else {
                panic!("unknown password protocol should be rejected");
            };
            assert_eq!(error.code, "INVALID_PASSWORD_PROTOCOL");
        }
    }

    #[test]
    fn native_password_boundary_accepts_canonical_v2_payloads() {
        for path in [
            "auth/login",
            "auth/email/change",
            "auth/mfa/setup",
            "auth/mfa/disable",
        ] {
            assert!(
                validate_native_password_request(
                    "POST",
                    path,
                    &serde_json::json!({
                        "password": derived_password(),
                        "password_kdf_version": 2,
                    }),
                )
                .is_ok(),
                "{path}"
            );
        }
        assert!(
            validate_native_password_request(
                "POST",
                "auth/register",
                &serde_json::json!({
                    "password": derived_password(),
                    "password_kdf": password_kdf(true),
                }),
            )
            .is_ok()
        );
        assert!(
            validate_native_password_request(
                "POST",
                "auth/password/reset",
                &serde_json::json!({
                    "password": derived_password(),
                    "password_kdf": password_kdf(false),
                }),
            )
            .is_ok()
        );
    }

    #[test]
    fn native_password_boundary_rejects_raw_and_malformed_material() {
        for path in [
            "auth/login",
            "auth/email/change",
            "auth/mfa/setup",
            "auth/mfa/disable",
        ] {
            assert_invalid_password_request(
                "POST",
                path,
                &serde_json::json!({
                    "password": "literal-password",
                    "password_kdf_version": 2,
                }),
            );
            assert_invalid_password_request(
                "POST",
                path,
                &serde_json::json!({
                    "password": derived_password(),
                    "password_kdf_version": 1,
                }),
            );
        }
        assert_invalid_password_request(
            "POST",
            "auth/login",
            &serde_json::json!({
                "password": derived_password(),
                "password_kdf_version": 2,
                "password_upgrade": {},
            }),
        );

        for path in ["auth/register", "auth/password/reset"] {
            assert_invalid_password_request(
                "POST",
                path,
                &serde_json::json!({
                    "password": "literal-password",
                    "password_kdf": password_kdf(path == "auth/register"),
                }),
            );
        }

        let mut invalid_registration_kdf = password_kdf(true);
        invalid_registration_kdf["iterations"] = serde_json::json!(1);
        assert_invalid_password_request(
            "POST",
            "auth/register",
            &serde_json::json!({
                "password": derived_password(),
                "password_kdf": invalid_registration_kdf,
            }),
        );
        assert_invalid_password_request(
            "POST",
            "auth/register",
            &serde_json::json!({
                "password": derived_password(),
                "password_kdf": password_kdf(false),
            }),
        );

        let mut reset_kdf_with_vault = password_kdf(true);
        reset_kdf_with_vault["algorithm"] = serde_json::json!("PBKDF2-SHA256");
        assert_invalid_password_request(
            "POST",
            "auth/password/reset",
            &serde_json::json!({
                "password": derived_password(),
                "password_kdf": reset_kdf_with_vault,
            }),
        );
    }

    #[test]
    fn native_password_boundary_blocks_unsupported_routes_before_network_io() {
        let payload = serde_json::json!({
            "password": derived_password(),
            "password_kdf_version": 2,
        });
        for path in ["users/@me", "users/@me/content"] {
            assert!(validate_native_password_request("DELETE", path, &payload).is_ok());
            assert_invalid_password_request(
                "DELETE",
                path,
                &serde_json::json!({"password": "raw"}),
            );
        }
        assert_invalid_password_request("GET", "auth/login", &payload);
        assert_invalid_password_request("POST", "auth/login?retry=1", &payload);
        assert_invalid_password_request("POST", "users/@me", &payload);
        assert!(
            validate_native_password_request(
                "POST",
                "users/@me",
                &serde_json::json!({"display_name": "Kaede"}),
            )
            .is_ok()
        );
    }

    #[test]
    fn attachment_media_paths_are_narrowly_scoped() {
        assert_eq!(
            super::attachment_ref_for_media_path("media/chat.example/60/thumbnail_512"),
            Some("60@chat.example".to_owned())
        );
        let reference_path = concat!(
            "api/v1/dms/43@home.example/history-media/50@remote.example/",
            "60@remote.example/original?expires=1&token=token"
        );
        assert_eq!(
            super::attachment_ref_for_media_path(reference_path),
            Some("60@remote.example".to_owned())
        );
        let Ok(valid_path) =
            validate_attachment_media_path("/media/chat.example/75512661369970688/thumbnail_512")
        else {
            panic!("expected a valid attachment path");
        };
        assert_eq!(
            valid_path,
            "media/chat.example/75512661369970688/thumbnail_512"
        );
        assert_eq!(
            validate_attachment_media_path("/media/chat.example/75512661369970688/h264").ok(),
            Some("media/chat.example/75512661369970688/h264")
        );
        let history_path = "/api/v1/dms/43@home.example/history-media/50@remote.example/60@remote.example/original?expires=2000000000&token=abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNO";
        assert_eq!(
            validate_attachment_media_path(history_path).ok(),
            Some(history_path.trim_start_matches('/'))
        );
        assert!(super::validate_history_media_path(
            &history_path.replace("/original?", "/h264?")
        ));
        let expired_history_path = "/api/v1/dms/43@home.example/history-media/50@remote.example/60@remote.example/original?expires=1&token=abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNO";
        assert_eq!(
            validate_attachment_media_path(expired_history_path).ok(),
            Some(expired_history_path.trim_start_matches('/'))
        );
        for rejected in [
            "/media/chat.example/0/original",
            "/media/chat.example/01/original",
            "/media/chat.example/75512661369970688/unknown",
            "/media/../75512661369970688/original",
            "/media/chat.example/75512661369970688/original?token=secret",
            "/media/chat.example/75512661369970688/original/extra",
            "https://remote.example/media/60",
            "//remote.example/media/60",
            "/api/v1/dms/43@home.example/history-media/50@remote.example/60@remote.example/original?expires=2000000000&token=bad",
            "/api/v1/users/@me?expires=2000000000&token=abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNO",
        ] {
            assert!(
                validate_attachment_media_path(rejected).is_err(),
                "{rejected}"
            );
        }
    }

    #[test]
    fn soundboard_media_capabilities_are_bound_to_the_exact_guild_authority()
    -> Result<(), Box<dyn Error>> {
        let configured_authority = Domain::parse("home.example")?;
        let configured_origin = url::Url::parse("https://home.example")?;
        let validate = |value: &str, authority: &str, media_origin: &str| {
            validate_soundboard_media_url(
                value,
                authority,
                media_origin,
                &configured_authority,
                &configured_origin,
            )
        };
        let valid = validate_soundboard_media_url(
            "https://media.guild.example/sounds/one?signature=opaque",
            "Guild.Example",
            "https://media.guild.example",
            &configured_authority,
            &configured_origin,
        );
        let target = valid.map_err(|error| error.message)?;
        assert_eq!(
            target.url.as_str(),
            "https://media.guild.example/sounds/one?signature=opaque"
        );
        assert_eq!(target.network_policy, PublicDownloadPolicy::PublicOnly);
        let object_storage = validate(
            "https://kaede-sounds.s3.example.com/sounds/one?signature=opaque",
            "guild.example",
            "https://kaede-sounds.s3.example.com",
        );
        assert!(matches!(
            object_storage,
            Ok(target) if target.network_policy == PublicDownloadPolicy::PublicOnly
        ));
        assert!(
            validate(
                "https://media.guild.example:8443/sounds/one",
                "guild.example",
                "https://media.guild.example",
            )
            .is_err()
        );
        for rejected in [
            "http://media.guild.example/sounds/one",
            "https://media.guild.example.attacker.test/sounds/one",
            "https://user@media.guild.example/sounds/one",
            "https://media.guild.example/sounds/one#replacement",
        ] {
            assert!(
                validate(rejected, "guild.example", "https://media.guild.example",).is_err(),
                "{rejected}"
            );
        }
        let local_authority = Domain::parse("alpha.localhost")?;
        let local_origin = url::Url::parse("https://alpha.localhost")?;
        let local = validate_soundboard_media_url(
            "https://media.alpha.localhost:18443/sounds/one",
            "alpha.localhost",
            "https://media.alpha.localhost:18443",
            &local_authority,
            &local_origin,
        );
        assert!(matches!(
            local,
            Ok(target)
                if target.network_policy == PublicDownloadPolicy::LoopbackDevelopmentOnly
        ));
        assert!(
            validate(
                "https://media.alpha.localhost:18443/sounds/one",
                "alpha.localhost",
                "https://media.alpha.localhost:18443",
            )
            .is_err()
        );
        assert!(
            validate(
                "https://127.0.0.1/sounds/one",
                "guild.example",
                "https://127.0.0.1",
            )
            .is_err()
        );
        Ok(())
    }

    #[test]
    fn soundboard_digest_accepts_only_canonical_lowercase_sha256() {
        assert!(valid_sha256(
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        ));
        assert!(!valid_sha256("abc"));
        assert!(!valid_sha256(
            "BA7816BF8F01CFEA414140DE5DAE2223B00361A396177A9CB410FF61F20015AD"
        ));
    }

    #[test]
    fn native_server_errors_keep_support_details_but_show_clear_wording() {
        let native = NativeError::from(ApiClientError::Server {
            status: StatusCode::INTERNAL_SERVER_ERROR,
            error: Box::new(ApiError {
                code: "INTERNAL_SERVER_ERROR".to_owned(),
                message: "Internal Server Error".to_owned(),
                trace_id: Some("7f21d8d0-example-trace".to_owned()),
                permissions: None,
                retry_after_ms: None,
                max_bytes: None,
                timeout_until: None,
                timeout_indefinite: None,
                reason: None,
                errors: Vec::new(),
            }),
        });

        assert_eq!(native.code, "INTERNAL_SERVER_ERROR");
        assert_eq!(native.status, 500);
        assert!(native.message.contains("Try again"));
        assert!(native.message.contains("7f21d8d0"));
        assert!(!native.message.contains("Internal Server Error"));
        assert_eq!(native.detail["trace_id"], "7f21d8d0-example-trace");
    }

    #[test]
    fn invalid_prepared_password_has_safe_actionable_native_error() {
        let native = NativeError::from(AuthError::InvalidPasswordProtocol);

        assert_eq!(native.code, "INVALID_PASSWORD_PROTOCOL");
        assert_eq!(native.status, 0);
        assert!(native.message.contains("Update Kaede"));
        assert!(!native.message.contains("canonical KDF"));
        assert_eq!(native.detail, serde_json::Value::Null);
    }

    #[test]
    fn video_send_budget_error_has_safe_recovery_message() {
        let error = NativeError::from(kaede_voice::VoiceError::VideoSendBudget);
        assert_eq!(error.code, "VIDEO_SEND_BUDGET");
        assert_eq!(error.message, "Video could not start. Try sharing again.");
        assert_eq!(error.detail, serde_json::Value::Null);
    }

    #[test]
    fn native_operation_errors_do_not_expose_internal_causes() {
        let error = NativeError::operation(
            "PREFERENCES_INVALID",
            "Kaede could not read your desktop preferences. Reset desktop settings and try again.",
            "expected value at line 4 column 18 in /private/config.json",
        );

        assert!(error.message.contains("Reset desktop settings"));
        assert!(!error.message.contains("line 4"));
        assert_eq!(error.detail, serde_json::Value::Null);
        assert_eq!(error.code, "PREFERENCES_INVALID");
        assert_eq!(error.status, 0);
    }
}

#[cfg(test)]
mod navigation_tests {
    use super::allowed_navigation;
    #[test]
    fn navigation_stays_on_the_bundled_origin() -> Result<(), url::ParseError> {
        let origin = url::Url::parse("tauri://localhost")?;
        assert!(allowed_navigation(
            &url::Url::parse("tauri://localhost/login")?,
            &origin
        ));
        for target in [
            "https://example.org",
            "http://localhost",
            "tauri://localhost.evil",
            "tauri://localhost:42",
            "javascript:alert(1)",
        ] {
            assert!(!allowed_navigation(&url::Url::parse(target)?, &origin));
        }
        Ok(())
    }
}
