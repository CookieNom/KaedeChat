// The private wrapping key stays with the current user's TPM provider.
// Never show enrolment or PIN dialogs during cache access.
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <ncrypt.h>
#include <bcrypt.h>

#include <wchar.h>
#include <string.h>

// A reset can leave a persisted public key whose private half is gone. Never
// delete that shared name. A one-byte slot prefix selects the replacement;
// unprefixed 2048-bit ciphertext continues to use the original key.
static int lost_key(SECURITY_STATUS status) {
    return status == NTE_BAD_KEYSET || status == NTE_BAD_KEY ||
           status == NTE_BAD_DATA || status == TPM_E_INVALID_KEYHANDLE ||
           status == TPM_20_E_INTEGRITY;
}

static SECURITY_STATUS open_key(NCRYPT_PROV_HANDLE provider, DWORD slot, int create,
                                NCRYPT_KEY_HANDLE *key) {
    WCHAR name[64] = L"chat.kaede.desktop.cache.wrap.v2";
    if (slot && swprintf_s(name, 64, L"chat.kaede.desktop.cache.wrap.v2.%lu", slot) < 0)
        return NTE_INVALID_PARAMETER;
    SECURITY_STATUS status = NCryptOpenKey(provider, key, name, 0, NCRYPT_SILENT_FLAG);
    if (!create || status != NTE_BAD_KEYSET) return status;

    DWORD bits = 2048;
    status = NCryptCreatePersistedKey(provider, key, NCRYPT_RSA_ALGORITHM, name, 0, 0);
    if (!status)
        status = NCryptSetProperty(*key, NCRYPT_LENGTH_PROPERTY, (PBYTE)&bits, sizeof(bits), 0);
    if (!status) status = NCryptFinalizeKey(*key, NCRYPT_SILENT_FLAG);
    return status;
}

DWORD kaede_cache_wrap(int wrap, const BYTE *input, DWORD size, BYTE *out, DWORD capacity) {
    NCRYPT_PROV_HANDLE provider = 0;
    BCRYPT_OAEP_PADDING_INFO padding = { BCRYPT_SHA256_ALGORITHM, NULL, 0 };
    const DWORD flags = NCRYPT_PAD_OAEP_FLAG | NCRYPT_SILENT_FLAG;
    DWORD result = 0, first = 0;
    if (!wrap && size == 257) { first = *input++; size--; }
    if ((!wrap && (size != 256 || first >= 32)) || (wrap && (size != 32 || capacity < 257)))
        return MAXDWORD;
    if (NCryptOpenStorageProvider(&provider, MS_PLATFORM_CRYPTO_PROVIDER, 0))
        return wrap ? 0 : MAXDWORD;

    for (DWORD slot = first; slot < 32; ++slot) {
        NCRYPT_KEY_HANDLE key = 0;
        DWORD written = 0;
        SECURITY_STATUS status = open_key(provider, slot, wrap, &key);
        if (!status && wrap) {
            BYTE check[256];
            DWORD count = 0;
            status = NCryptEncrypt(key, (PBYTE)input, size, &padding, out + 1, capacity - 1, &written, flags);
            if (!status)
                status = NCryptDecrypt(key, out + 1, written, &padding, check, sizeof(check), &count, flags);
            if (!status && (count != size || memcmp(check, input, size))) status = NTE_BAD_DATA;
            SecureZeroMemory(check, sizeof(check));
            out[0] = (BYTE)slot;
        } else if (!status) {
            status = NCryptDecrypt(key, (PBYTE)input, size, &padding, out, capacity, &written, flags);
        }
        if (key) NCryptFreeObject(key);
        if (!status) {
            result = written + (wrap ? 1 : 0);
            break;
        }
        if (!lost_key(status)) {
            // A busy, locked or unavailable TPM must not trigger rotation.
            if (!wrap) result = MAXDWORD;
            break;
        }
        if (!wrap) break;
    }
    NCryptFreeObject(provider);
    return result;
}
