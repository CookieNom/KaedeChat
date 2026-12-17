//! Disposable cache roots live in a separate OS vault entry. Only a
//! generation-specific key crosses the `WebView` bridge.
#[cfg(not(target_os = "linux"))]
use base64::{Engine as _, engine::general_purpose::STANDARD};
use ring::{
    hmac,
    rand::{SecureRandom, SystemRandom},
};
use sha2::{Digest, Sha256};
use zeroize::Zeroizing;

const SERVICE: &str = "chat.kaede.desktop.cache.v2";
static LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

/// Returns no key if the credential store is locked or unavailable.
/// Do not replace an inaccessible hardware key with a profile key.
pub async fn seed(account: String, generation: [u8; 16]) -> Option<Vec<u8>> {
    tokio::task::spawn_blocking(move || {
        let _guard = LOCK.lock().ok()?;
        let owner = format!("{:x}", Sha256::digest(account.as_bytes()));
        let root = load_root(&owner)?;
        Some(derive(&root, &owner, &generation))
    })
    .await
    .ok()
    .flatten()
}

/// Remove only the forgotten account's disposable root. Never unlock a locked vault.
pub async fn forget(account: String) {
    let _ = tokio::task::spawn_blocking(move || {
        let _guard = LOCK.lock().ok()?;
        let owner = format!("{:x}", Sha256::digest(account.as_bytes()));
        #[cfg(target_os = "linux")]
        {
            let _ = linux_root(&owner, true);
        }
        #[cfg(not(target_os = "linux"))]
        keyring::Entry::new(SERVICE, &owner)
            .ok()?
            .delete_credential()
            .ok()?;
        Some(())
    })
    .await;
}

fn random_root() -> Option<Zeroizing<Vec<u8>>> {
    let mut data = Zeroizing::new(vec![0; 32]);
    SystemRandom::new().fill(&mut data).ok()?;
    Some(data)
}

#[cfg(target_os = "linux")]
fn load_root(owner: &str) -> Option<Zeroizing<Vec<u8>>> {
    linux_root(owner, false)
}

#[cfg(target_os = "linux")]
fn linux_root(owner: &str, remove: bool) -> Option<Zeroizing<Vec<u8>>> {
    use dbus_secret_service::{EncryptionType, SecretService};
    use std::collections::HashMap;
    // The generic keyring backend requests an unlock when it sees a locked
    // item. Background cache access must never prompt the user.
    let service = SecretService::connect_with_max_prompt_timeout(EncryptionType::Dh, 0).ok()?;
    let collection = service.get_default_collection().ok()?;
    if collection.is_locked().ok()? {
        return None;
    }
    let attrs = HashMap::from([("service", SERVICE), ("user", owner)]);
    let items = collection.search_items(attrs.clone()).ok()?;
    if remove {
        for item in items {
            if matches!(item.is_locked(), Ok(false)) {
                let _ = item.delete();
            }
        }
        return None;
    }
    match items.as_slice() {
        [item] if !item.is_locked().ok()? => {
            let root = Zeroizing::new(item.get_secret().ok()?);
            (root.len() == 32).then_some(root)
        }
        [] => {
            let root = random_root()?;
            collection
                .create_item(
                    "Kaede Chat cache",
                    attrs,
                    &root,
                    false,
                    "application/octet-stream",
                )
                .ok()?;
            Some(root)
        }
        _ => None,
    }
}

#[cfg(not(target_os = "linux"))]
fn load_root(owner: &str) -> Option<Zeroizing<Vec<u8>>> {
    let entry = keyring::Entry::new(SERVICE, owner).ok()?;
    let mut require_hardware = false;
    match entry.get_password() {
        Ok(value) => {
            let value = Zeroizing::new(value);
            let (kind, encoded) = value.split_once(':')?;
            let data = Zeroizing::new(STANDARD.decode(encoded).ok()?);
            match kind {
                "os" if data.len() == 32 => return Some(data),
                "hw" => {
                    if let Some(root) = hardware(false, &data).ok()?.filter(|v| v.len() == 32) {
                        return Some(root);
                    }
                    // After a TPM reset or loss of the wrapping key, rebuild
                    // only if hardware can protect and reopen a new root.
                    require_hardware = true;
                }
                _ => return None,
            }
        }
        Err(keyring::Error::NoEntry) => {}
        Err(_) => return None,
    }
    let data = random_root()?;
    let wrapped = hardware(true, &data).ok()?.filter(|blob| {
        hardware(false, blob)
            .ok()
            .flatten()
            .is_some_and(|plain| plain.as_slice() == data.as_slice())
    });
    if require_hardware && wrapped.is_none() {
        return None;
    }
    let (kind, payload) = wrapped.as_ref().map_or(("os", &data), |w| ("hw", w));
    let mut value = Zeroizing::new(format!("{kind}:"));
    STANDARD.encode_string(payload.as_slice(), &mut value);
    entry.set_password(&value).ok()?;
    Some(data)
}

fn derive(root: &[u8], owner: &str, generation: &[u8; 16]) -> Vec<u8> {
    let mut mac = hmac::Context::with_key(&hmac::Key::new(hmac::HMAC_SHA256, root));
    mac.update(SERVICE.as_bytes());
    mac.update(owner.as_bytes());
    mac.update(generation);
    mac.sign().as_ref().to_vec()
}

#[cfg(not(any(windows, target_os = "macos", target_os = "linux")))]
fn hardware(_: bool, _: &[u8]) -> Result<Option<Zeroizing<Vec<u8>>>, ()> {
    Ok(None)
}

#[cfg(any(windows, target_os = "macos"))]
#[allow(unsafe_code)]
fn hardware(wrap: bool, input: &[u8]) -> Result<Option<Zeroizing<Vec<u8>>>, ()> {
    unsafe extern "C" {
        fn kaede_cache_wrap(
            wrap: i32,
            input: *const u8,
            len: u32,
            out: *mut u8,
            capacity: u32,
        ) -> u32;
    }
    let mut output = Zeroizing::new(vec![0; 512]);
    // SAFETY: both slices remain live for this synchronous call. The native
    // implementations check the output capacity before copying anything.
    let len = unsafe {
        kaede_cache_wrap(
            i32::from(wrap),
            input.as_ptr(),
            input.len().try_into().map_err(|_| ())?,
            output.as_mut_ptr(),
            512,
        )
    } as usize;
    if len > output.len() {
        return Err(());
    }
    if len == 0 {
        return Ok(None);
    }
    output.truncate(len);
    Ok(Some(output))
}

#[cfg(test)]
mod tests {
    use super::derive;

    #[test]
    fn changing_account_generation_or_vault_secret_separates_cache_keys() {
        let first = derive(&[1; 32], "alice", &[2; 16]);
        assert_eq!(first.len(), 32);
        assert_ne!(first, derive(&[1; 32], "bob", &[2; 16]));
        assert_ne!(first, derive(&[1; 32], "alice", &[3; 16]));
        assert_ne!(first, derive(&[4; 32], "alice", &[2; 16]));
    }
}
