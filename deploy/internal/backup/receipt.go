package backup

import (
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"os"
	"path/filepath"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

// The signing seed stays on the management host, outside the encrypted archive.
// Record the public key independently of the offsite storage administrator.
func receiptSigner(path string, initialize bool) (ed25519.PrivateKey, error) {
	file := filepath.Join(filepath.Dir(statusPath(path)), "receipt.seed")
	if _, err := os.Lstat(file); initialize && os.IsNotExist(err) {
		_, key, err := ed25519.GenerateKey(rand.Reader)
		if err != nil {
			return nil, err
		}
		out, err := config.CreatePrivate(file)
		if err != nil {
			return nil, err
		}
		if _, err = out.Write(key.Seed()); err == nil {
			err = out.Sync()
		}
		if err = errors.Join(err, out.Close()); err != nil {
			return nil, err
		}
		if err = syncParent(file); err != nil {
			return nil, err
		}
	}
	seed, err := config.ReadPrivate(file)
	if err != nil || len(seed) != ed25519.SeedSize {
		return nil, errors.New("offsite receipt signing key missing or invalid")
	}
	return ed25519.NewKeyFromSeed(seed), nil
}

func ReceiptPublicKey(path string) (string, error) {
	key, err := receiptSigner(path, true)
	if err != nil {
		return "", err
	}
	return hex.EncodeToString(key.Public().(ed25519.PublicKey)), nil
}

func receiptMessage(path, digest string) []byte {
	return []byte("kaede-recovery-v1\x00" + filepath.Base(path) + "\x00" + digest)
}

func pinnedSigner(configPath, pin string) (ed25519.PrivateKey, error) {
	key, err := receiptSigner(configPath, false)
	if err != nil {
		return nil, err
	}
	if pin != hex.EncodeToString(key.Public().(ed25519.PublicKey)) {
		return nil, errors.New("offsite receipt signing key differs from the pinned key")
	}
	return key, nil
}

func signCopy(path, digest, pin string, key ed25519.PrivateKey) error {
	signature := ed25519.Sign(key, receiptMessage(path, digest))
	out, err := os.OpenFile(path+".sig", os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	if _, err = out.Write(signature); err == nil {
		err = out.Sync()
	}
	if err = errors.Join(err, out.Close()); err != nil {
		return err
	}
	// Persist both the archive link and its adjacent signature before
	// reporting an independent copy or retiring older local archives.
	if err = syncParent(path); err != nil {
		return err
	}
	return verifySignature(path, digest, pin)
}

func verifySignature(path, digest, pin string) error {
	public, err := hex.DecodeString(pin)
	if err != nil || len(public) != ed25519.PublicKeySize {
		return errors.New("invalid pinned receipt key")
	}
	info, err := os.Lstat(path + ".sig")
	if err != nil || !info.Mode().IsRegular() || info.Size() != ed25519.SignatureSize {
		return errors.New("missing or invalid offsite signature")
	}
	f, err := os.Open(path + ".sig")
	if err != nil {
		return err
	}
	defer f.Close()
	signature, err := io.ReadAll(io.LimitReader(f, ed25519.SignatureSize+1))
	if err != nil || !ed25519.Verify(public, receiptMessage(path, digest), signature) {
		return errors.New("offsite receipt signature does not match this archive and pinned key")
	}
	return nil
}

func VerifySigned(path, identity, pin string) (Receipt, error) {
	file, err := os.Open(path)
	if err != nil {
		return Receipt{}, err
	}
	hash := sha256.New()
	_, err = io.Copy(hash, file)
	if err = errors.Join(err, file.Close()); err != nil {
		return Receipt{}, err
	}
	digest := hex.EncodeToString(hash.Sum(nil))
	if err = verifySignature(path, digest, pin); err != nil {
		return Receipt{}, err
	}
	receipt, err := Verify(path, identity)
	if err != nil {
		return Receipt{}, err
	}
	if receipt.SHA256 != digest {
		return Receipt{}, errors.New("archive changed during verification")
	}
	receipt.ReceiptKey = pin
	receipt.SenderVerified = true
	return receipt, nil
}
