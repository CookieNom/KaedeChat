// Each software decoder owns a child process, never a path supplied by the WebView.
use std::{
    collections::BTreeMap,
    io,
    path::PathBuf,
    process::Stdio,
    sync::{Arc, Mutex as RegistryLock},
    time::{Duration, Instant},
};
use tauri::{
    State,
    ipc::{Request, Response},
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    process::{Child, Command},
    sync::Mutex,
    time::timeout,
};

struct Session {
    owner: String,
    child: Arc<Mutex<Child>>,
    last_packet: Instant,
}

#[derive(Default)]
pub(super) struct Decoders(RegistryLock<BTreeMap<u32, Session>>);

impl Decoders {
    pub(super) fn detach(&self, label: &str) {
        if let Ok(mut sessions) = self.0.lock() {
            sessions.retain(|_, session| session.owner != label);
        }
    }

    fn route(
        &self,
        owner: &str,
        id: u32,
        op: u8,
        payload: &[u8],
    ) -> Result<Option<Arc<Mutex<Child>>>, &'static str> {
        let mut sessions = self.0.lock().map_err(|_| "Decoder unavailable")?;
        if op == 0 && sessions.len() >= 8 {
            sessions.retain(|_, session| {
                session.last_packet.elapsed() < Duration::from_mins(30)
                    || Arc::strong_count(&session.child) > 1
            });
        }
        if sessions
            .get(&id)
            .is_some_and(|session| session.owner != owner)
        {
            return Err("Decoder unavailable");
        }
        match op {
            0 if !payload.is_empty() && sessions.len() < 8 && !sessions.contains_key(&id) => {
                let mut command = Command::new(executable().map_err(|_| "Decoder unavailable")?);
                #[cfg(windows)]
                command.creation_flags(0x0800_0000);
                let child = command
                    .stdin(Stdio::piped())
                    .stdout(Stdio::piped())
                    .stderr(Stdio::null())
                    .kill_on_drop(true)
                    .spawn()
                    .map_err(|_| "Decoder unavailable")?;
                sessions.insert(
                    id,
                    Session {
                        owner: owner.to_owned(),
                        child: Arc::new(Mutex::new(child)),
                        last_packet: Instant::now(),
                    },
                );
            }
            1 if payload.len() > 8 => {}
            2 if payload.is_empty() => {}
            4 if payload == [0] => {}
            3 => {
                sessions.remove(&id);
                return Ok(None);
            }
            _ => return Err("Invalid decoder operation"),
        }

        let session = sessions.get_mut(&id).ok_or("Decoder closed")?;
        session.last_packet = Instant::now();
        Ok(Some(Arc::clone(&session.child)))
    }
}

fn executable() -> io::Result<PathBuf> {
    Ok(std::env::current_exe()?.with_file_name(if cfg!(windows) {
        "kaede-hevc.exe"
    } else {
        "kaede-hevc"
    }))
}

#[tauri::command]
pub(super) fn native_hevc_available() -> bool {
    executable().is_ok_and(|path| path.is_file())
}

async fn exchange(child: &mut Child, payload: &[u8]) -> io::Result<Vec<u8>> {
    let stdin = child.stdin.as_mut().ok_or(io::ErrorKind::BrokenPipe)?;
    let stdout = child.stdout.as_mut().ok_or(io::ErrorKind::BrokenPipe)?;
    let len = u32::try_from(payload.len()).map_err(|_| io::ErrorKind::InvalidInput)?;
    stdin.write_u32_le(len).await?;
    stdin.write_all(payload).await?;
    stdin.flush().await?;
    let size = stdout.read_u32_le().await? as usize;
    if size > 16 + 1280 * 1280 * 3 / 2 {
        return Err(io::ErrorKind::InvalidData.into());
    }
    let mut frame = vec![0; size];
    stdout.read_exact(&mut frame).await?;
    Ok(frame)
}

// Binary IPC: one operation byte, a little-endian session id, then the
// decoder configuration (0), timestamp + access unit (1), drain (2), close (3) or poll (4).
#[tauri::command]
pub(super) async fn native_hevc_packet(
    webview: tauri::Webview,
    request: Request<'_>,
    decoders: State<'_, Decoders>,
) -> Result<Response, &'static str> {
    let bytes = super::invoke_body_bytes(request.body()).ok_or("Invalid video packet")?;
    let [op, a, b, c, d, payload @ ..] = bytes.as_ref() else {
        return Err("Missing video header");
    };
    let id = u32::from_le_bytes([*a, *b, *c, *d]);
    if payload.len() > 16 << 20 {
        return Err("Video packet too large");
    }
    let Some(session) = decoders.route(webview.label(), id, *op, payload)? else {
        return Ok(Response::new(Vec::new()));
    };
    let mut child = session.lock().await;
    if let Ok(Ok(frame)) = timeout(Duration::from_secs(5), exchange(&mut child, payload)).await {
        Ok(Response::new(frame))
    } else {
        let mut sessions = decoders.0.lock().map_err(|_| "Decoder unavailable")?;
        if sessions
            .get(&id)
            .is_some_and(|current| Arc::ptr_eq(&current.child, &session))
        {
            sessions.remove(&id);
        }
        Err("Video decoding failed")
    }
}
