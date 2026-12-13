use std::{
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::Instant,
};

use serde_json::json;
use tauri::{Manager, WebviewWindow, window::Color};
use webview2_com::{
    Microsoft::Web::WebView2::Win32::{
        COREWEBVIEW2_PROCESS_FAILED_KIND, COREWEBVIEW2_PROCESS_FAILED_KIND_BROWSER_PROCESS_EXITED,
        COREWEBVIEW2_PROCESS_FAILED_KIND_FRAME_RENDER_PROCESS_EXITED,
        COREWEBVIEW2_PROCESS_FAILED_KIND_GPU_PROCESS_EXITED,
        COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_EXITED,
        COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_UNRESPONSIVE,
        COREWEBVIEW2_PROCESS_FAILED_REASON, ICoreWebView2ProcessFailedEventArgs2,
        ICoreWebView2Settings4,
    },
    ProcessFailedEventHandler,
};
use windows::core::Interface;
use winreg::{RegKey, enums::HKEY_CURRENT_USER};

use super::webview_recovery::{FailureEpisode, recent};

pub(super) fn initial_background_color() -> Color {
    let apps_use_light_theme = RegKey::predef(HKEY_CURRENT_USER)
        .open_subkey(r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
        .and_then(|key| key.get_value::<u32, _>("AppsUseLightTheme"));
    if matches!(apps_use_light_theme, Ok(0)) {
        Color(24, 23, 21, 255)
    } else {
        Color(243, 239, 232, 255)
    }
}

struct Failure {
    at: Instant,
    kind: COREWEBVIEW2_PROCESS_FAILED_KIND,
    reason: Option<i32>,
    exit_code: Option<i32>,
    reload_requested: bool,
}

// All COM calls run on the WebView2 UI thread. Only plain event data leaves the callback.
#[allow(unsafe_code)]
fn subscribe(
    platform: &tauri::webview::PlatformWebview,
    events: tokio::sync::mpsc::UnboundedSender<Failure>,
) -> windows::core::Result<()> {
    let mut last_renderer_exit = None;
    let handler = ProcessFailedEventHandler::create(Box::new(move |webview, args| {
        let Some(args) = args else { return Ok(()) };
        let mut kind = COREWEBVIEW2_PROCESS_FAILED_KIND::default();
        unsafe { args.ProcessFailedKind(&raw mut kind)? };
        let details = args.cast::<ICoreWebView2ProcessFailedEventArgs2>().ok();
        let reason = details.as_ref().and_then(|details| {
            let mut reason = COREWEBVIEW2_PROCESS_FAILED_REASON::default();
            unsafe { details.Reason(&raw mut reason).ok()? };
            Some(reason.0)
        });
        let exit_code = details.as_ref().and_then(|details| {
            let mut code = 0;
            unsafe { details.ExitCode(&raw mut code).ok()? };
            Some(code)
        });
        let at = Instant::now();
        let reload_requested = kind == COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_EXITED
            && !recent(at, last_renderer_exit.replace(at))
            && webview.is_some_and(|webview| unsafe { webview.Reload().is_ok() });
        let _ = events.send(Failure {
            at,
            kind,
            reason,
            exit_code,
            reload_requested,
        });
        Ok(())
    }));
    // The controller owns its handler until destruction, including across page reloads.
    let mut token = 0;
    unsafe {
        platform
            .controller()
            .CoreWebView2()?
            .add_ProcessFailed(&handler, &raw mut token)
    }
}

#[allow(unsafe_code)]
fn in_foreground(window: &WebviewWindow) -> bool {
    // Keyboard focus can belong to a WebView child while the top-level chat window is active.
    window.hwnd().is_ok_and(|handle| {
        handle == unsafe { windows::Win32::UI::WindowsAndMessaging::GetForegroundWindow() }
    })
}

#[allow(unsafe_code)]
fn disable_form_history(platform: &tauri::webview::PlatformWebview) -> windows::core::Result<()> {
    unsafe {
        platform
            .controller()
            .CoreWebView2()?
            .Settings()?
            .cast::<ICoreWebView2Settings4>()?
            .SetIsGeneralAutofillEnabled(false)
    }
}

pub(super) fn monitor(window: &WebviewWindow) {
    let (events, mut failures) = tokio::sync::mpsc::unbounded_channel();
    if let Err(error) = window.with_webview(move |platform| {
        if let Err(error) = disable_form_history(&platform) {
            tracing::warn!(%error, "could not disable WebView2 form history");
        }
        if let Err(error) = subscribe(&platform, events) {
            tracing::warn!(%error, "could not monitor WebView2 process failures");
        }
    }) {
        tracing::warn!(%error, "could not access WebView2 for process monitoring");
        return;
    }

    let window = window.clone();
    tauri::async_runtime::spawn(async move {
        // WebView2 repeats hang reports about every 15 seconds.
        let mut hangs = FailureEpisode::new(2);
        let mut gpu_exits = FailureEpisode::new(3);
        let prompt_open = Arc::new(AtomicBool::new(false));
        while let Some(failure) = failures.recv().await {
            let (kind, needs_recovery) = match failure.kind {
                COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_EXITED => {
                    ("renderer_exited", !failure.reload_requested)
                }
                COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_UNRESPONSIVE => (
                    "renderer_unresponsive",
                    window.label() == "main"
                        && hangs.should_offer(failure.at, in_foreground(&window)),
                ),
                COREWEBVIEW2_PROCESS_FAILED_KIND_BROWSER_PROCESS_EXITED => ("browser_exited", true),
                // WebView2 recreates its GPU process. Offer a restart only when exits recur.
                COREWEBVIEW2_PROCESS_FAILED_KIND_GPU_PROCESS_EXITED => (
                    "gpu_exited",
                    window.label() == "main"
                        && gpu_exits.should_offer(failure.at, in_foreground(&window)),
                ),
                COREWEBVIEW2_PROCESS_FAILED_KIND_FRAME_RENDER_PROCESS_EXITED => {
                    ("subframe_exited", false)
                }
                _ => ("other", false),
            };
            window
                .state::<super::NativeState>()
                .diagnostics
                .record_native(
                    "render",
                    "webview.process_failed",
                    "warn",
                    &json!({
                        "window": window.label(),
                        "kind": kind,
                        "kind_code": failure.kind.0,
                        "reason": failure.reason,
                        "exit_code": failure.exit_code,
                        "reload_requested": failure.reload_requested,
                    }),
                );
            if !needs_recovery {
                continue;
            }
            if window.label() != "main" {
                // Return video to the main window without leaving voice.
                let _ = window.close();
                continue;
            }
            if prompt_open.swap(true, Ordering::Relaxed) {
                continue;
            }
            let prompt_open = Arc::clone(&prompt_open);
            let window = window.clone();
            tauri::async_runtime::spawn(async move {
                let restart = rfd::AsyncMessageDialog::new()
                    .set_parent(&window)
                    .set_title("Kaede Chat")
                    .set_description("Kaede detected a problem with the chat window. Restart Kaede Chat? Restarting ends any call and may discard unsent edits.")
                    .set_buttons(rfd::MessageButtons::YesNo)
                    .show()
                    .await;
                if restart == rfd::MessageDialogResult::Yes {
                    window.app_handle().request_restart();
                }
                prompt_open.store(false, Ordering::Relaxed);
            });
        }
    });
}
