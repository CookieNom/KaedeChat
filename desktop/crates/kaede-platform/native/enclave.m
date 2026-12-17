#import <Foundation/Foundation.h>
#import <Security/Security.h>

// No user-presence flag. An inaccessible key is never recreated on unlock failure.
static SecKeyRef wrappingKey(BOOL create) CF_RETURNS_RETAINED {
    NSData *tag = [@"chat.kaede.desktop.cache.wrap.v2" dataUsingEncoding:NSUTF8StringEncoding];
    NSDictionary *query = @{
        (__bridge id)kSecClass: (__bridge id)kSecClassKey,
        (__bridge id)kSecAttrApplicationTag: tag,
        (__bridge id)kSecAttrKeyClass: (__bridge id)kSecAttrKeyClassPrivate,
        (__bridge id)kSecAttrTokenID: (__bridge id)kSecAttrTokenIDSecureEnclave,
        (__bridge id)kSecUseDataProtectionKeychain: @YES,
        (__bridge id)kSecReturnRef: @YES
    };
    CFTypeRef existing = NULL;
    OSStatus status = SecItemCopyMatching((__bridge CFDictionaryRef)query, &existing);
    if (status == errSecSuccess) return (SecKeyRef)existing;
    if (!create || status != errSecItemNotFound) return NULL;
    SecAccessControlRef access = SecAccessControlCreateWithFlags(
        NULL, kSecAttrAccessibleWhenUnlockedThisDeviceOnly, kSecAccessControlPrivateKeyUsage, NULL);
    if (!access) return NULL;
    NSDictionary *attributes = @{
        (__bridge id)kSecAttrKeyType: (__bridge id)kSecAttrKeyTypeECSECPrimeRandom,
        (__bridge id)kSecAttrKeySizeInBits: @256,
        (__bridge id)kSecAttrTokenID: (__bridge id)kSecAttrTokenIDSecureEnclave,
        (__bridge id)kSecPrivateKeyAttrs: @{
            (__bridge id)kSecAttrIsPermanent: @YES,
            (__bridge id)kSecAttrApplicationTag: tag,
            (__bridge id)kSecAttrAccessControl: (__bridge id)access
        }
    };
    SecKeyRef key = SecKeyCreateRandomKey((__bridge CFDictionaryRef)attributes, NULL);
    CFRelease(access);
    return key;
}

uint32_t kaede_cache_wrap(int wrap, const uint8_t *input, uint32_t size,
                          uint8_t *out, uint32_t capacity) {
    @autoreleasepool {
        SecKeyRef key = wrappingKey(wrap);
        if (!key) return 0;
        if (wrap) {
            SecKeyRef publicKey = SecKeyCopyPublicKey(key);
            CFRelease(key);
            if (!publicKey) return 0;
            key = publicKey;
        }
        SecKeyAlgorithm algorithm = kSecKeyAlgorithmECIESEncryptionCofactorX963SHA256AESGCM;
        CFDataRef bytes = CFDataCreate(NULL, input, size);
        if (!bytes) { CFRelease(key); return 0; }
        CFDataRef result = wrap ? SecKeyCreateEncryptedData(key, algorithm, bytes, NULL)
                                : SecKeyCreateDecryptedData(key, algorithm, bytes, NULL);
        CFRelease(bytes);
        CFRelease(key);
        if (!result) return 0;
        CFIndex count = CFDataGetLength(result);
        if (count > capacity) count = 0;
        if (count > 0) memcpy(out, CFDataGetBytePtr(result), count);
        CFRelease(result);
        return (uint32_t)count;
    }
}
