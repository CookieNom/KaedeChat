use std::{
    backtrace::Backtrace,
    collections::{BTreeMap, VecDeque},
    fmt::Write as _,
    fs::{self, OpenOptions},
    io::Write as _,
    path::{Path, PathBuf},
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use parking_lot::Mutex;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use tracing::{
    Event, Subscriber,
    field::{Field, Visit},
};
use tracing_subscriber::{Layer, layer::Context, registry::LookupSpan};
use uuid::Uuid;

const MAX_LOG_FILE_BYTES: u64 = 2 * 1024 * 1024;
const MAX_CRASH_FILES: usize = 25;
const MAX_BREADCRUMBS: usize = 60;
const MAX_FRONTEND_BATCH: usize = 64;
const MAX_STRING_LEN: usize = 2048;
const MAX_JSON_DEPTH: usize = 6;
const MAX_JSON_ITEMS: usize = 64;

const SENSITIVE_KEYS: &[&str] = &[
    "token",
    "secret",
    "password",
    "passphrase",
    "authorization",
    "cookie",
    "credential",
    "private_key",
    "e2ee_key",
    "media_key",
    "refresh_token",
    "access_token",
    "session_key",
    "api_key",
];

#[derive(Clone, Debug, Serialize)]
pub struct DiagnosticsStatus {
    pub enabled: bool,
    pub storage_dir: String,
    pub total_bytes: u64,
    pub log_files: usize,
    pub crash_count: usize,
    pub session_id: String,
    pub unclean_exit_detected: bool,
}

#[derive(Clone, Debug, Serialize)]
pub struct DiagnosticsExportResult {
    pub saved: bool,
    pub filename: Option<String>,
    pub bytes: Option<u64>,
}

#[derive(Clone, Debug, Deserialize)]
pub struct FrontendTelemetryEvent {
    pub ts_ms: Option<u64>,
    pub category: String,
    pub name: String,
    pub level: Option<String>,
    pub data: Option<Value>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct TelemetryRecord {
    pub ts_ms: u64,
    pub uptime_ms: u64,
    pub session_id: String,
    pub source: String,
    pub category: String,
    pub name: String,
    pub level: String,
    pub data: Value,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
struct ActiveSessionMarker {
    session_id: String,
    started_at_ms: u64,
    app_version: String,
    os: String,
    arch: String,
}

#[derive(Default, Serialize)]
struct WindowGeometry {
    width: u32,
    height: u32,
    resizes: u64,
    scale_changes: u64,
    min_scale: Option<f64>,
    max_scale: Option<f64>,
}

pub struct DiagnosticsManager {
    enabled: AtomicBool,
    unclean_exit_detected: AtomicBool,
    root_dir: PathBuf,
    app_version: String,
    session_id: String,
    started_at: Instant,
    io_lock: Mutex<()>,
    breadcrumbs: Mutex<VecDeque<TelemetryRecord>>,
    window_geometry: Mutex<BTreeMap<String, WindowGeometry>>,
}

impl DiagnosticsManager {
    #[must_use]
    pub fn new(root_dir: PathBuf, app_version: impl Into<String>, enabled: bool) -> Arc<Self> {
        Arc::new(Self {
            enabled: AtomicBool::new(enabled),
            unclean_exit_detected: AtomicBool::new(false),
            root_dir,
            app_version: app_version.into(),
            session_id: Uuid::new_v4().to_string(),
            started_at: Instant::now(),
            io_lock: Mutex::new(()),
            breadcrumbs: Mutex::new(VecDeque::with_capacity(MAX_BREADCRUMBS)),
            window_geometry: Mutex::new(BTreeMap::new()),
        })
    }

    #[must_use]
    pub fn is_enabled(&self) -> bool {
        self.enabled.load(Ordering::Relaxed)
    }

    #[must_use]
    pub fn root_dir(&self) -> &Path {
        &self.root_dir
    }

    pub fn initialize_session(&self) {
        if !self.is_enabled() {
            return;
        }
        let guard = self.io_lock.lock();
        if self.ensure_dirs_locked().is_err() {
            return;
        }
        let marker_path = self.session_marker_path();
        if let Ok(bytes) = fs::read(&marker_path)
            && let Ok(previous) = serde_json::from_slice::<ActiveSessionMarker>(&bytes)
            && previous.session_id != self.session_id
        {
            self.unclean_exit_detected.store(true, Ordering::Relaxed);
            let now = unix_ms();
            let report = json!({
                "kind": "unclean_exit",
                "detected_at_ms": now,
                "previous_session": previous,
                "current_session_id": self.session_id,
                "note": "The previous Kaede Desktop session did not exit cleanly while local diagnostics were enabled. This can indicate a native/C++ WebRTC crash, WebView/GPU process crash, power loss, or forced termination.",
            });
            let filename = format!("unclean-exit-{now}.json");
            let _ = self.write_crash_file_locked(&filename, &report);
        }
        let _ = self.write_session_marker_locked();
        drop(guard);

        self.record_native(
            "system",
            "session.start",
            "info",
            &json!({
                "app_version": self.app_version,
                "os": std::env::consts::OS,
                "arch": std::env::consts::ARCH,
                "unclean_exit_detected": self.unclean_exit_detected.load(Ordering::Relaxed),
            }),
        );
    }

    pub fn set_enabled(&self, enabled: bool) {
        let previous = self.enabled.swap(enabled, Ordering::SeqCst);
        if enabled {
            let guard = self.io_lock.lock();
            if self.ensure_dirs_locked().is_ok() {
                let _ = self.write_session_marker_locked();
            }
            drop(guard);
            if !previous {
                self.record_native(
                    "system",
                    "diagnostics.enabled",
                    "info",
                    &json!({
                        "app_version": self.app_version,
                        "os": std::env::consts::OS,
                        "arch": std::env::consts::ARCH,
                    }),
                );
            }
        } else if previous {
            let _guard = self.io_lock.lock();
            self.window_geometry.lock().clear();
            let _ = fs::remove_file(self.session_marker_path());
        }
    }

    pub fn mark_clean_exit(&self) {
        if self.is_enabled() {
            self.record_native(
                "system",
                "session.clean_exit",
                "info",
                &json!({ "uptime_ms": self.uptime_ms() }),
            );
        }
        let _guard = self.io_lock.lock();
        let _ = fs::remove_file(self.session_marker_path());
    }

    #[cfg(any(target_os = "windows", test))]
    pub fn restore_session_after_failed_update(&self) {
        let _guard = self.io_lock.lock();
        if self.is_enabled() && !self.session_marker_path().exists() {
            let _ = self.write_session_marker_locked();
        }
    }

    pub fn record_native(&self, category: &str, name: &str, level: &str, data: &Value) {
        if !self.is_enabled() {
            return;
        }
        let _guard = self.io_lock.lock();
        self.record_native_locked(category, name, level, data);
    }

    fn record_native_locked(&self, category: &str, name: &str, level: &str, data: &Value) {
        if !self.is_enabled() {
            return;
        }
        let record = TelemetryRecord {
            ts_ms: unix_ms(),
            uptime_ms: self.uptime_ms(),
            session_id: self.session_id.clone(),
            source: "native".to_owned(),
            category: sanitize_token(category, 32),
            name: sanitize_token(name, 96),
            level: sanitize_level(level),
            data: sanitize_json(data, 0),
        };
        self.write_telemetry_record_locked(&record);
    }

    pub fn record_window_geometry(
        self: &Arc<Self>,
        window: &str,
        width: u32,
        height: u32,
        scale: Option<f64>,
    ) {
        if !self.is_enabled() {
            return;
        }
        let mut pending = self.window_geometry.lock();
        if !self.is_enabled() {
            return;
        }
        let start_worker = pending.is_empty();
        let sample = pending.entry(window.to_owned()).or_default();
        sample.width = width;
        sample.height = height;
        if let Some(scale) = scale {
            sample.scale_changes += 1;
            sample.min_scale = Some(sample.min_scale.map_or(scale, |old| old.min(scale)));
            sample.max_scale = Some(sample.max_scale.map_or(scale, |old| old.max(scale)));
        } else {
            sample.resizes += 1;
        }
        drop(pending);
        if start_worker {
            let manager = Arc::clone(self);
            tauri::async_runtime::spawn_blocking(move || {
                // Coalesce size and DPI messages without doing file I/O on the window thread.
                std::thread::sleep(Duration::from_millis(250));
                let _guard = manager.io_lock.lock();
                manager.flush_window_geometry_locked();
            });
        }
    }

    fn flush_window_geometry_locked(&self) {
        let batch = std::mem::take(&mut *self.window_geometry.lock());
        for (window, sample) in batch {
            self.record_native_locked(
                "window",
                "geometry",
                "info",
                &json!({"window": window, "sample": sample}),
            );
        }
    }

    pub fn record_frontend_batch(&self, events: Vec<FrontendTelemetryEvent>) -> usize {
        let _guard = self.io_lock.lock();
        if !self.is_enabled() {
            return 0;
        }
        let mut recorded = 0usize;
        for event in events.into_iter().take(MAX_FRONTEND_BATCH) {
            let category = sanitize_token(&event.category, 32);
            let name = sanitize_token(&event.name, 96);
            if category.is_empty() || name.is_empty() {
                continue;
            }
            let level = sanitize_level(event.level.as_deref().unwrap_or("info"));
            let data = event
                .data
                .as_ref()
                .map_or_else(|| json!({}), |value| sanitize_json(value, 0));
            let ts_ms = event.ts_ms.unwrap_or_else(unix_ms);
            let record = TelemetryRecord {
                ts_ms,
                uptime_ms: self.uptime_ms(),
                session_id: self.session_id.clone(),
                source: "frontend".to_owned(),
                category: category.clone(),
                name: name.clone(),
                level: level.clone(),
                data: data.clone(),
            };
            self.write_telemetry_record_locked(&record);
            if category == "crash" || level == "fatal" {
                let breadcrumbs = self.snapshot_breadcrumbs();
                let report = json!({
                    "kind": "frontend_crash",
                    "ts_ms": ts_ms,
                    "uptime_ms": self.uptime_ms(),
                    "session_id": self.session_id,
                    "app_version": self.app_version,
                    "os": std::env::consts::OS,
                    "arch": std::env::consts::ARCH,
                    "name": name,
                    "level": level,
                    "data": data,
                    "recent_breadcrumbs": breadcrumbs,
                });
                if self.ensure_dirs_locked().is_ok() {
                    let filename = format!("frontend-{ts_ms}-{recorded}.json");
                    let _ = self.write_crash_file_locked(&filename, &report);
                }
            }
            recorded += 1;
        }
        recorded
    }

    pub fn record_tracing_line(&self, line: &str) {
        if !self.is_enabled() {
            return;
        }
        let sanitized = sanitize_string(line, MAX_STRING_LEN);
        let _guard = self.io_lock.lock();
        if self.ensure_dirs_locked().is_err() {
            return;
        }
        let path = self.logs_dir().join("native-tracing.log");
        let rotated = self.logs_dir().join("native-tracing.1.log");
        let _ = append_with_rotation(&path, &rotated, sanitized.as_bytes());
    }

    pub fn record_panic(&self, info: &std::panic::PanicHookInfo<'_>) {
        if !self.is_enabled() {
            return;
        }
        let now = unix_ms();
        let message = info
            .payload()
            .downcast_ref::<&str>()
            .map(|value| (*value).to_owned())
            .or_else(|| info.payload().downcast_ref::<String>().cloned())
            .unwrap_or_else(|| "non-string panic payload".to_owned());
        let location = info
            .location()
            .map(|loc| format!("{}:{}:{}", loc.file(), loc.line(), loc.column()));
        let thread = std::thread::current();
        let thread_name = thread.name().unwrap_or("unnamed").to_owned();
        let backtrace = Backtrace::force_capture().to_string();
        let breadcrumbs = self.snapshot_breadcrumbs();
        let report = json!({
            "kind": "native_panic",
            "ts_ms": now,
            "uptime_ms": self.uptime_ms(),
            "session_id": self.session_id,
            "app_version": self.app_version,
            "os": std::env::consts::OS,
            "arch": std::env::consts::ARCH,
            "thread": thread_name,
            "location": location,
            "message": sanitize_string(&message, MAX_STRING_LEN),
            "backtrace": sanitize_string(&backtrace, 32 * 1024),
            "recent_breadcrumbs": breadcrumbs,
        });
        let _guard = self.io_lock.lock();
        if self.ensure_dirs_locked().is_ok() {
            let filename = format!("panic-{now}.json");
            let _ = self.write_crash_file_locked(&filename, &report);
        }
    }

    #[must_use]
    pub fn status(&self) -> DiagnosticsStatus {
        let _guard = self.io_lock.lock();
        let log_files_list = collect_files(&self.logs_dir());
        let crash_files_list = collect_files(&self.crashes_dir());
        let total_bytes = log_files_list
            .iter()
            .chain(crash_files_list.iter())
            .filter_map(|path| fs::metadata(path).ok().map(|meta| meta.len()))
            .sum();
        DiagnosticsStatus {
            enabled: self.is_enabled(),
            storage_dir: self.root_dir.display().to_string(),
            total_bytes,
            log_files: log_files_list.len(),
            crash_count: crash_files_list.len(),
            session_id: self.session_id.clone(),
            unclean_exit_detected: self.unclean_exit_detected.load(Ordering::Relaxed),
        }
    }

    /// Removes all locally recorded diagnostic logs and crash reports.
    ///
    /// # Errors
    ///
    /// Returns an I/O error if any existing diagnostic file cannot be removed.
    pub fn clear(&self) -> Result<(), std::io::Error> {
        let _guard = self.io_lock.lock();
        self.window_geometry.lock().clear();
        for dir in [self.logs_dir(), self.crashes_dir()] {
            if dir.exists() {
                for path in collect_files(&dir) {
                    fs::remove_file(path)?;
                }
            }
        }
        self.breadcrumbs.lock().clear();
        self.unclean_exit_detected.store(false, Ordering::Relaxed);
        if self.is_enabled() && self.ensure_dirs_locked().is_ok() {
            let _ = self.write_session_marker_locked();
        }
        Ok(())
    }

    /// Packages local diagnostic logs, crash reports, system info, and a triage
    /// summary into a standard ZIP archive ready to share with the developer.
    #[must_use]
    pub fn build_diagnostic_zip(&self, system_info: &Value) -> (String, Vec<u8>) {
        let _guard = self.io_lock.lock();
        self.flush_window_geometry_locked();
        let now_ms = unix_ms();
        let timestamp = format_utc_filename_timestamp(now_ms / 1000);
        let filename = format!("kaede-diagnostics-{timestamp}.zip");

        let log_files = collect_files(&self.logs_dir());
        let crash_files = collect_files(&self.crashes_dir());
        let summary = self.build_summary_locked(now_ms, &log_files, &crash_files);

        let mut zip = ZipBuilder::new();
        let readme = format!(
            "Kaede Chat Local Diagnostic Package\r\n\
             ===================================\r\n\
             Generated (UTC): {timestamp}\r\n\
             App Version: {version}\r\n\
             OS / Arch: {os} / {arch}\r\n\
             Session ID: {session}\r\n\r\n\
             Contents:\r\n\
             - system-info.json : OS, app version, sanitized desktop preferences, GPU/WebView info, devices, and voice state\r\n\
             - summary.json     : Quick triage counts for crashes, voice connect timings, streaming drops, and render glitches\r\n\
             - crashes/         : Native Rust panic reports, unclean-exit crash markers, and fatal frontend errors\r\n\
             - logs/            : Rolling native Rust tracing logs and structured telemetry JSONL\r\n\r\n\
             Privacy Note:\r\n\
             Diagnostic logs are stored locally only when enabled in Settings. Tokens, passwords, and message contents\r\n\
             are not intentionally recorded, and known secret fields are redacted. Please review before sharing.\r\n",
            version = self.app_version,
            os = std::env::consts::OS,
            arch = std::env::consts::ARCH,
            session = self.session_id,
        );
        zip.add_entry("README.txt", readme.as_bytes());

        let sanitized_system_info = sanitize_json(system_info, 0);
        let system_bytes = serde_json::to_vec_pretty(&sanitized_system_info).unwrap_or_default();
        zip.add_entry("system-info.json", &system_bytes);

        let summary_bytes = serde_json::to_vec_pretty(&summary).unwrap_or_default();
        zip.add_entry("summary.json", &summary_bytes);

        for path in &crash_files {
            if let Some(name) = path.file_name().and_then(|value| value.to_str())
                && let Ok(bytes) = fs::read(path)
            {
                zip.add_entry(&format!("crashes/{name}"), &bytes);
            }
        }
        for path in &log_files {
            if let Some(name) = path.file_name().and_then(|value| value.to_str())
                && let Ok(bytes) = fs::read(path)
            {
                zip.add_entry(&format!("logs/{name}"), &bytes);
            }
        }

        (filename, zip.finish())
    }

    fn write_telemetry_record_locked(&self, record: &TelemetryRecord) {
        {
            let mut crumbs = self.breadcrumbs.lock();
            if crumbs.len() >= MAX_BREADCRUMBS {
                crumbs.pop_front();
            }
            crumbs.push_back(record.clone());
        }
        let Ok(mut line) = serde_json::to_string(record) else {
            return;
        };
        line.push('\n');
        if self.ensure_dirs_locked().is_err() {
            return;
        }
        let path = self.logs_dir().join("telemetry.jsonl");
        let rotated = self.logs_dir().join("telemetry.1.jsonl");
        let _ = append_with_rotation(&path, &rotated, line.as_bytes());
    }

    fn snapshot_breadcrumbs(&self) -> Vec<TelemetryRecord> {
        self.breadcrumbs.lock().iter().cloned().collect()
    }

    #[allow(clippy::too_many_lines)] // Single-pass triage digest keeps all summary counters together.
    fn build_summary_locked(
        &self,
        now_ms: u64,
        log_files: &[PathBuf],
        crash_files: &[PathBuf],
    ) -> Value {
        let mut panics = 0usize;
        let mut unclean_exits = 0usize;
        let mut frontend_crashes = 0usize;
        let mut latest_crash: Option<String> = None;

        for path in crash_files {
            if let Some(name) = path.file_name().and_then(|value| value.to_str()) {
                if name.starts_with("panic-") {
                    panics += 1;
                } else if name.starts_with("unclean-exit-") {
                    unclean_exits += 1;
                } else if name.starts_with("frontend-") {
                    frontend_crashes += 1;
                }
                latest_crash = Some(name.to_owned());
            }
        }

        let mut voice_connect_attempts = 0usize;
        let mut voice_connect_successes = 0usize;
        let mut voice_connect_failures = 0usize;
        let mut voice_connect_durations: Vec<u64> = Vec::new();
        let mut voice_reconnects = 0usize;
        let mut voice_disconnects = 0usize;

        let mut video_degraded_events = 0usize;
        let mut screen_share_starts = 0usize;
        let mut screen_share_errors = 0usize;
        let mut camera_errors = 0usize;
        let mut media_quality_changes = 0usize;

        let mut long_frames = 0usize;
        let mut freeze_frames = 0usize;
        let mut long_tasks = 0usize;
        let mut layout_shift_spikes = 0usize;
        let mut webgl_context_losses = 0usize;
        let mut webview_failures = BTreeMap::<String, BTreeMap<String, usize>>::new();
        let mut visual_storms = 0usize;

        let mut window_scale_changes = 0u64;
        let mut window_theme_changes = 0usize;
        let mut window_resizes = 0u64;
        let mut gateway_disconnects = 0usize;
        let mut gateway_errors = 0usize;
        let mut total_events = 0usize;

        for path in log_files {
            let is_jsonl = path
                .extension()
                .and_then(|ext| ext.to_str())
                .is_some_and(|ext| ext == "jsonl");
            if !is_jsonl {
                continue;
            }
            let Ok(content) = fs::read_to_string(path) else {
                continue;
            };
            for line in content.lines() {
                let Ok(record) = serde_json::from_str::<TelemetryRecord>(line) else {
                    continue;
                };
                total_events += 1;
                match (record.category.as_str(), record.name.as_str()) {
                    ("voice", "connect.start" | "native.join_start") => voice_connect_attempts += 1,
                    ("voice", "connect.connected" | "native.join_complete") => {
                        voice_connect_successes += 1;
                        if let Some(ms) = record
                            .data
                            .get("duration_ms")
                            .and_then(Value::as_u64)
                            .or_else(|| record.data.get("total_ms").and_then(Value::as_u64))
                        {
                            voice_connect_durations.push(ms);
                        }
                    }
                    ("voice", "connect.failed" | "native.join_failed") => {
                        voice_connect_failures += 1;
                    }
                    ("voice", "state.reconnecting" | "native.state_reconnecting") => {
                        voice_reconnects += 1;
                    }
                    ("voice", "disconnected" | "native.leave") => voice_disconnects += 1,
                    ("streaming", "video.degraded") => video_degraded_events += 1,
                    ("streaming", "screen_share.start" | "native.screen_share_start") => {
                        screen_share_starts += 1;
                    }
                    ("streaming", "screen_share.error" | "native.screen_share_error") => {
                        screen_share_errors += 1;
                    }
                    ("streaming", "camera.error" | "native.camera_error") => camera_errors += 1,
                    ("streaming", "media_quality.set") => media_quality_changes += 1,
                    ("render", "frame.jank") => long_frames += 1,
                    ("render", "frame.freeze") => freeze_frames += 1,
                    ("render", "long_task") => long_tasks += 1,
                    ("render", "layout_shift") => layout_shift_spikes += 1,
                    ("render", "webgl.context_lost") => webgl_context_losses += 1,
                    ("render", "webview.process_failed") => {
                        // Shared process exits can report once in each window.
                        let window = record.data["window"].as_str().unwrap_or("unknown");
                        let kind = record.data["kind"].as_str().unwrap_or("other");
                        let reports = webview_failures.entry(window.to_owned()).or_default();
                        *reports.entry(kind.to_owned()).or_default() += 1;
                    }
                    ("render", "visual.storm") => visual_storms += 1,
                    ("window", "scale_factor_changed") => window_scale_changes += 1,
                    ("window", "theme_changed") => window_theme_changes += 1,
                    ("window", "resized" | "resize_burst") => window_resizes += 1,
                    ("window", "geometry") => {
                        let sample = &record.data["sample"];
                        window_resizes =
                            window_resizes.saturating_add(sample["resizes"].as_u64().unwrap_or(0));
                        window_scale_changes = window_scale_changes
                            .saturating_add(sample["scale_changes"].as_u64().unwrap_or(0));
                    }
                    ("gateway", "disconnected") => gateway_disconnects += 1,
                    ("gateway", "error") => gateway_errors += 1,
                    _ => {}
                }
            }
        }

        voice_connect_durations.sort_unstable();
        let voice_duration_stats = if voice_connect_durations.is_empty() {
            json!(null)
        } else {
            let min = voice_connect_durations[0];
            let max = voice_connect_durations[voice_connect_durations.len() - 1];
            let median = voice_connect_durations[voice_connect_durations.len() / 2];
            json!({
                "samples": voice_connect_durations.len(),
                "min_ms": min,
                "median_ms": median,
                "max_ms": max,
            })
        };

        json!({
            "generated_at_unix_ms": now_ms,
            "app_version": self.app_version,
            "os": std::env::consts::OS,
            "arch": std::env::consts::ARCH,
            "session_id": self.session_id,
            "total_telemetry_events": total_events,
            "crashes": {
                "total": crash_files.len(),
                "native_panics": panics,
                "unclean_exits": unclean_exits,
                "frontend_crashes": frontend_crashes,
                "latest_crash_file": latest_crash,
            },
            "voice": {
                "connect_attempts": voice_connect_attempts,
                "connect_successes": voice_connect_successes,
                "connect_failures": voice_connect_failures,
                "connect_duration": voice_duration_stats,
                "reconnects": voice_reconnects,
                "disconnects": voice_disconnects,
            },
            "streaming": {
                "video_degraded_events": video_degraded_events,
                "screen_share_starts": screen_share_starts,
                "screen_share_errors": screen_share_errors,
                "camera_errors": camera_errors,
                "media_quality_changes": media_quality_changes,
            },
            "rendering": {
                "long_frame_reports": long_frames,
                "freeze_frame_reports": freeze_frames,
                "long_tasks": long_tasks,
                "layout_shift_spikes": layout_shift_spikes,
                "webgl_context_losses": webgl_context_losses,
                "webview_failure_reports_by_window": webview_failures,
                "visual_storms": visual_storms,
            },
            "window": {
                "scale_factor_changes": window_scale_changes,
                "theme_changes": window_theme_changes,
                "resize_events": window_resizes,
            },
            "gateway": {
                "disconnects": gateway_disconnects,
                "errors": gateway_errors,
            },
        })
    }

    fn logs_dir(&self) -> PathBuf {
        self.root_dir.join("logs")
    }

    fn crashes_dir(&self) -> PathBuf {
        self.root_dir.join("crashes")
    }

    fn session_marker_path(&self) -> PathBuf {
        self.root_dir.join("session-active.json")
    }

    fn uptime_ms(&self) -> u64 {
        u64::try_from(self.started_at.elapsed().as_millis()).unwrap_or(u64::MAX)
    }

    fn ensure_dirs_locked(&self) -> Result<(), std::io::Error> {
        for dir in [&self.root_dir, &self.logs_dir(), &self.crashes_dir()] {
            fs::create_dir_all(dir)?;
            set_private_dir_permissions(dir);
        }
        Ok(())
    }

    fn write_session_marker_locked(&self) -> Result<(), std::io::Error> {
        let marker = ActiveSessionMarker {
            session_id: self.session_id.clone(),
            started_at_ms: unix_ms(),
            app_version: self.app_version.clone(),
            os: std::env::consts::OS.to_owned(),
            arch: std::env::consts::ARCH.to_owned(),
        };
        let bytes = serde_json::to_vec_pretty(&marker).unwrap_or_default();
        write_private_file(&self.session_marker_path(), &bytes)
    }

    fn write_crash_file_locked(
        &self,
        filename: &str,
        report: &Value,
    ) -> Result<(), std::io::Error> {
        let path = self.crashes_dir().join(filename);
        let bytes = serde_json::to_vec_pretty(report).unwrap_or_default();
        write_private_file(&path, &bytes)?;
        prune_oldest_files(&self.crashes_dir(), MAX_CRASH_FILES);
        Ok(())
    }
}

pub fn install_panic_hook(manager: Arc<DiagnosticsManager>) {
    let previous = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| {
        manager.record_panic(info);
        previous(info);
    }));
}

pub struct DiagnosticsTracingLayer {
    manager: Arc<DiagnosticsManager>,
}

impl DiagnosticsTracingLayer {
    #[must_use]
    pub const fn new(manager: Arc<DiagnosticsManager>) -> Self {
        Self { manager }
    }
}

struct TracingFieldVisitor {
    message: String,
    fields: String,
}

impl TracingFieldVisitor {
    const fn new() -> Self {
        Self {
            message: String::new(),
            fields: String::new(),
        }
    }
}

impl Visit for TracingFieldVisitor {
    fn record_debug(&mut self, field: &Field, value: &dyn std::fmt::Debug) {
        if field.name() == "message" {
            let _ = write!(self.message, "{value:?}");
        } else {
            if !self.fields.is_empty() {
                self.fields.push(' ');
            }
            let _ = write!(self.fields, "{}={value:?}", field.name());
        }
    }

    fn record_str(&mut self, field: &Field, value: &str) {
        if field.name() == "message" {
            self.message.push_str(value);
        } else {
            if !self.fields.is_empty() {
                self.fields.push(' ');
            }
            let _ = write!(self.fields, "{}={value}", field.name());
        }
    }
}

impl<S> Layer<S> for DiagnosticsTracingLayer
where
    S: Subscriber + for<'a> LookupSpan<'a>,
{
    fn on_event(&self, event: &Event<'_>, _ctx: Context<'_, S>) {
        if !self.manager.is_enabled() {
            return;
        }
        let meta = event.metadata();
        let mut visitor = TracingFieldVisitor::new();
        event.record(&mut visitor);
        let mut line = format!(
            "[{}] [{:<5}] [{}] {}",
            unix_ms(),
            meta.level(),
            meta.target(),
            visitor.message
        );
        if !visitor.fields.is_empty() {
            line.push(' ');
            line.push_str(&visitor.fields);
        }
        line.push('\n');
        self.manager.record_tracing_line(&line);
    }
}

fn unix_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .ok()
        .and_then(|duration| u64::try_from(duration.as_millis()).ok())
        .unwrap_or(0)
}

fn sanitize_token(input: &str, max_len: usize) -> String {
    let cleaned: String = input
        .chars()
        .filter(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-'))
        .take(max_len)
        .collect();
    cleaned
}

fn sanitize_level(input: &str) -> String {
    match input.to_ascii_lowercase().as_str() {
        "debug" => "debug".to_owned(),
        "warn" | "warning" => "warn".to_owned(),
        "error" => "error".to_owned(),
        "fatal" => "fatal".to_owned(),
        _ => "info".to_owned(),
    }
}

fn sanitize_string(input: &str, max_len: usize) -> String {
    let mut output = String::with_capacity(input.len().min(max_len));
    let mut rest = input;
    while !rest.is_empty() && output.len() < max_len {
        if let Some(pos) = find_bearer_prefix(rest) {
            output.push_str(&rest[..pos]);
            output.push_str("Bearer [REDACTED]");
            let after_bearer = &rest[pos + 7..];
            let token_end = after_bearer
                .find(|ch: char| ch.is_whitespace() || matches!(ch, '"' | '\'' | ',' | ';'))
                .unwrap_or(after_bearer.len());
            rest = &after_bearer[token_end..];
        } else {
            output.push_str(rest);
            break;
        }
    }
    if output.len() > max_len {
        let mut end = max_len;
        while end > 0 && !output.is_char_boundary(end) {
            end -= 1;
        }
        output.truncate(end);
        output.push_str("...[truncated]");
    }
    output
}

fn find_bearer_prefix(value: &str) -> Option<usize> {
    let bytes = value.as_bytes();
    if bytes.len() < 7 {
        return None;
    }
    for index in 0..=bytes.len() - 7 {
        if bytes[index..index + 7].eq_ignore_ascii_case(b"bearer ") {
            return Some(index);
        }
    }
    None
}

fn is_sensitive_key(key: &str) -> bool {
    let lower = key.to_ascii_lowercase();
    SENSITIVE_KEYS.iter().any(|needle| lower.contains(needle))
}

fn sanitize_json(value: &Value, depth: usize) -> Value {
    if depth >= MAX_JSON_DEPTH {
        return Value::String("[max-depth]".to_owned());
    }
    match value {
        Value::Null | Value::Bool(_) | Value::Number(_) => value.clone(),
        Value::String(text) => Value::String(sanitize_string(text, MAX_STRING_LEN)),
        Value::Array(items) => Value::Array(
            items
                .iter()
                .take(MAX_JSON_ITEMS)
                .map(|item| sanitize_json(item, depth + 1))
                .collect(),
        ),
        Value::Object(map) => {
            let mut sanitized = Map::new();
            for (key, item) in map.iter().take(MAX_JSON_ITEMS) {
                if is_sensitive_key(key) {
                    sanitized.insert(key.clone(), Value::String("[REDACTED]".to_owned()));
                } else {
                    sanitized.insert(key.clone(), sanitize_json(item, depth + 1));
                }
            }
            Value::Object(sanitized)
        }
    }
}

fn append_with_rotation(path: &Path, rotated: &Path, bytes: &[u8]) -> Result<(), std::io::Error> {
    let incoming = u64::try_from(bytes.len()).unwrap_or(u64::MAX);
    if let Ok(meta) = fs::metadata(path)
        && meta.len().saturating_add(incoming) > MAX_LOG_FILE_BYTES
    {
        let _ = fs::remove_file(rotated);
        let _ = fs::rename(path, rotated);
    }
    let mut file = OpenOptions::new().create(true).append(true).open(path)?;
    set_private_file_permissions(path);
    file.write_all(bytes)
}

fn write_private_file(path: &Path, bytes: &[u8]) -> Result<(), std::io::Error> {
    fs::write(path, bytes)?;
    set_private_file_permissions(path);
    Ok(())
}

#[cfg(unix)]
fn set_private_dir_permissions(path: &Path) {
    use std::os::unix::fs::PermissionsExt;
    let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o700));
}

#[cfg(not(unix))]
fn set_private_dir_permissions(_path: &Path) {}

#[cfg(unix)]
fn set_private_file_permissions(path: &Path) {
    use std::os::unix::fs::PermissionsExt;
    let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o600));
}

#[cfg(not(unix))]
fn set_private_file_permissions(_path: &Path) {}

fn collect_files(dir: &Path) -> Vec<PathBuf> {
    let Ok(entries) = fs::read_dir(dir) else {
        return Vec::new();
    };
    let mut files: Vec<PathBuf> = entries
        .filter_map(Result::ok)
        .map(|entry| entry.path())
        .filter(|path| path.is_file())
        .collect();
    files.sort();
    files
}

fn prune_oldest_files(dir: &Path, keep: usize) {
    let files = collect_files(dir);
    if files.len() <= keep {
        return;
    }
    for path in files.iter().take(files.len() - keep) {
        let _ = fs::remove_file(path);
    }
}

fn format_utc_filename_timestamp(unix_seconds: u64) -> String {
    let (year, month, day, hour, minute, second) = civil_from_unix_seconds(unix_seconds);
    format!("{year:04}{month:02}{day:02}-{hour:02}{minute:02}{second:02}Z")
}

/// Howard Hinnant's civil-from-days algorithm for UTC timestamps without external crates.
fn civil_from_unix_seconds(unix_seconds: u64) -> (i64, u32, u32, u32, u32, u32) {
    let days = i64::try_from(unix_seconds / 86_400).unwrap_or(0);
    let secs_of_day = u32::try_from(unix_seconds % 86_400).unwrap_or(0);
    let hour = secs_of_day / 3600;
    let minute = (secs_of_day % 3600) / 60;
    let second = secs_of_day % 60;

    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = u64::try_from(z - era * 146_097).unwrap_or(0);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = i64::try_from(yoe).unwrap_or(0) + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = y + i64::from(m <= 2);
    let month = u32::try_from(m).unwrap_or(1);
    let day = u32::try_from(d).unwrap_or(1);
    (year, month, day, hour, minute, second)
}

/// Minimal, safe, zero-dependency ZIP archive builder (Store method 0 + IEEE CRC-32).
struct ZipEntry {
    name: Vec<u8>,
    crc32: u32,
    size: u32,
    offset: u32,
}

struct ZipBuilder {
    buffer: Vec<u8>,
    entries: Vec<ZipEntry>,
}

impl ZipBuilder {
    const fn new() -> Self {
        Self {
            buffer: Vec::new(),
            entries: Vec::new(),
        }
    }

    fn add_entry(&mut self, name: &str, data: &[u8]) {
        let Ok(offset) = u32::try_from(self.buffer.len()) else {
            return;
        };
        let Ok(size) = u32::try_from(data.len()) else {
            return;
        };
        let name_bytes = name.as_bytes().to_vec();
        let Ok(name_len) = u16::try_from(name_bytes.len()) else {
            return;
        };
        let crc = ieee_crc32(data);
        // UTF-8 filename flag (bit 11)
        let flags: u16 = 0x0800;

        // Local file header
        self.buffer
            .extend_from_slice(&0x0403_4b50_u32.to_le_bytes());
        self.buffer.extend_from_slice(&20_u16.to_le_bytes()); // version needed
        self.buffer.extend_from_slice(&flags.to_le_bytes());
        self.buffer.extend_from_slice(&0_u16.to_le_bytes()); // compression = store
        self.buffer.extend_from_slice(&0_u16.to_le_bytes()); // mod time
        self.buffer.extend_from_slice(&0x0021_u16.to_le_bytes()); // mod date (1980-01-01)
        self.buffer.extend_from_slice(&crc.to_le_bytes());
        self.buffer.extend_from_slice(&size.to_le_bytes()); // compressed size
        self.buffer.extend_from_slice(&size.to_le_bytes()); // uncompressed size
        self.buffer.extend_from_slice(&name_len.to_le_bytes());
        self.buffer.extend_from_slice(&0_u16.to_le_bytes()); // extra len
        self.buffer.extend_from_slice(&name_bytes);
        self.buffer.extend_from_slice(data);

        self.entries.push(ZipEntry {
            name: name_bytes,
            crc32: crc,
            size,
            offset,
        });
    }

    fn finish(mut self) -> Vec<u8> {
        let central_offset = u32::try_from(self.buffer.len()).unwrap_or(0);
        let flags: u16 = 0x0800;

        for entry in &self.entries {
            let name_len = u16::try_from(entry.name.len()).unwrap_or(0);
            self.buffer
                .extend_from_slice(&0x0201_4b50_u32.to_le_bytes());
            self.buffer.extend_from_slice(&20_u16.to_le_bytes()); // version made by
            self.buffer.extend_from_slice(&20_u16.to_le_bytes()); // version needed
            self.buffer.extend_from_slice(&flags.to_le_bytes());
            self.buffer.extend_from_slice(&0_u16.to_le_bytes()); // store
            self.buffer.extend_from_slice(&0_u16.to_le_bytes()); // mod time
            self.buffer.extend_from_slice(&0x0021_u16.to_le_bytes()); // mod date
            self.buffer.extend_from_slice(&entry.crc32.to_le_bytes());
            self.buffer.extend_from_slice(&entry.size.to_le_bytes());
            self.buffer.extend_from_slice(&entry.size.to_le_bytes());
            self.buffer.extend_from_slice(&name_len.to_le_bytes());
            self.buffer.extend_from_slice(&0_u16.to_le_bytes()); // extra len
            self.buffer.extend_from_slice(&0_u16.to_le_bytes()); // comment len
            self.buffer.extend_from_slice(&0_u16.to_le_bytes()); // disk start
            self.buffer.extend_from_slice(&0_u16.to_le_bytes()); // internal attrs
            self.buffer.extend_from_slice(&0_u32.to_le_bytes()); // external attrs
            self.buffer.extend_from_slice(&entry.offset.to_le_bytes());
            self.buffer.extend_from_slice(&entry.name);
        }

        let central_end = u32::try_from(self.buffer.len()).unwrap_or(central_offset);
        let central_size = central_end.saturating_sub(central_offset);
        let entry_count = u16::try_from(self.entries.len()).unwrap_or(u16::MAX);

        // End of central directory record
        self.buffer
            .extend_from_slice(&0x0605_4b50_u32.to_le_bytes());
        self.buffer.extend_from_slice(&0_u16.to_le_bytes()); // disk number
        self.buffer.extend_from_slice(&0_u16.to_le_bytes()); // central dir disk
        self.buffer.extend_from_slice(&entry_count.to_le_bytes());
        self.buffer.extend_from_slice(&entry_count.to_le_bytes());
        self.buffer.extend_from_slice(&central_size.to_le_bytes());
        self.buffer.extend_from_slice(&central_offset.to_le_bytes());
        self.buffer.extend_from_slice(&0_u16.to_le_bytes()); // comment len
        self.buffer
    }
}

fn ieee_crc32(data: &[u8]) -> u32 {
    let mut crc = 0xFFFF_FFFF_u32;
    for &byte in data {
        crc ^= u32::from(byte);
        for _ in 0..8 {
            let mask = (crc & 1).wrapping_neg();
            crc = (crc >> 1) ^ (0xEDB8_8320 & mask);
        }
    }
    !crc
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_dir(label: &str) -> PathBuf {
        std::env::temp_dir().join(format!("kaede-diag-{label}-{}", Uuid::new_v4()))
    }

    #[test]
    fn disabled_manager_writes_nothing_to_disk() {
        let dir = temp_dir("disabled");
        let manager = DiagnosticsManager::new(dir.clone(), "0.1.42", false);
        manager.initialize_session();
        manager.record_native("voice", "connect.start", "info", &json!({"channel": "1"}));
        manager.record_tracing_line("[info] hello\n");
        assert!(!dir.exists());
    }

    #[test]
    fn enabled_manager_sanitizes_and_builds_valid_zip() {
        let dir = temp_dir("enabled");
        let manager = DiagnosticsManager::new(dir.clone(), "0.1.42", true);
        manager.initialize_session();
        manager.record_native(
            "voice",
            "connect.connected",
            "info",
            &json!({
                "duration_ms": 420,
                "access_token": "super-secret",
                "header": "Bearer abc123xyz done"
            }),
        );
        let status = manager.status();
        assert!(status.enabled);
        assert!(status.total_bytes > 0);
        assert!(status.log_files >= 1);

        let (filename, bytes) = manager.build_diagnostic_zip(&json!({"os": "linux"}));
        assert!(filename.starts_with("kaede-diagnostics-"));
        assert!(
            Path::new(&filename)
                .extension()
                .is_some_and(|ext| ext.eq_ignore_ascii_case("zip"))
        );
        assert_eq!(&bytes[..4], b"PK\x03\x04");
        let as_text = String::from_utf8_lossy(&bytes);
        assert!(as_text.contains("README.txt"));
        assert!(as_text.contains("system-info.json"));
        assert!(as_text.contains("summary.json"));
        assert!(!as_text.contains("super-secret"));
        assert!(!as_text.contains("abc123xyz"));
        assert!(as_text.contains("[REDACTED]"));

        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn export_counts_pending_window_events_and_legacy_records() {
        let dir = temp_dir("geometry");
        let manager = DiagnosticsManager::new(dir.clone(), "0.1.42", true);
        manager.record_native("window", "resized", "info", &json!({}));
        manager.record_window_geometry("main", 1200, 800, None);
        manager.record_window_geometry("main", 1500, 1000, Some(1.25));
        manager.record_window_geometry("main", 1200, 800, Some(1.0));
        manager.record_native(
            "render",
            "webview.process_failed",
            "warn",
            &json!({"kind": "gpu_exited", "window": "main"}),
        );
        manager.record_native(
            "render",
            "webview.process_failed",
            "warn",
            &json!({"kind": "gpu_exited", "window": "voice-video"}),
        );

        let (_, bytes) = manager.build_diagnostic_zip(&json!({}));
        let package = String::from_utf8_lossy(&bytes);
        assert!(package.contains("\"resize_events\": 2"));
        assert!(package.contains("\"scale_factor_changes\": 2"));
        assert_eq!(package.matches("\"gpu_exited\": 1").count(), 2);
        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn crc32_matches_standard_check_value() {
        assert_eq!(ieee_crc32(b"123456789"), 0xCBF4_3926);
    }

    #[test]
    fn unclean_exit_creates_crash_report_on_next_start() {
        let dir = temp_dir("unclean");
        let first = DiagnosticsManager::new(dir.clone(), "0.1.42", true);
        first.initialize_session();
        // The Windows installer can fail after its pre-exit hook has run.
        first.mark_clean_exit();
        assert!(!first.session_marker_path().exists());
        first.restore_session_after_failed_update();

        let second = DiagnosticsManager::new(dir.clone(), "0.1.42", true);
        second.initialize_session();
        let status = second.status();
        assert!(status.unclean_exit_detected);
        assert_eq!(status.crash_count, 1);
        second.set_enabled(false);
        second.restore_session_after_failed_update();
        assert!(!second.session_marker_path().exists());

        let _ = fs::remove_dir_all(dir);
    }
}
