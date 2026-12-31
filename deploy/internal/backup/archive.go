// Package backup writes versioned, encrypted, whole-instance recovery sets.
package backup

import (
	"archive/tar"
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"time"

	"filippo.io/age"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
)

const block = 1 << 20

var components = []string{"kaede.yaml", "credentials.json", "postgres.dump", "dragonfly.tar", "objects.bin"}
var invalid = errors.New("incomplete, corrupt or incompatible recovery set")

type checksum struct {
	Bytes  int64  `json:"bytes"`
	SHA256 string `json:"sha256"`
}
type Manifest struct {
	Channel              *release.ChannelState `json:"channel,omitempty"`
	SetupMigrationSHA256 string                `json:"setup_migration_sha256,omitempty"`
	PublicTLS            bool                  `json:"public_tls,omitempty"`
	EdgePort             int                   `json:"edge_port,omitempty"`
	StayStopped          bool                  `json:"stay_stopped,omitempty"`
	Format               int                   `json:"format"`
	Created              time.Time             `json:"created"`
	Domain               string                `json:"domain"`
	Deployment           config.Deployment     `json:"deployment"`
	Files                map[string]checksum   `json:"files"`
}
type Receipt struct {
	ReceiptKey      string   `json:"receipt_key,omitempty"`
	SenderVerified  bool     `json:"sender_verified"`
	RestartWarnings []string `json:"restart_warnings,omitempty"`
	Path            string   `json:"path"`
	SHA256          string   `json:"sha256"`
	Manifest        Manifest `json:"manifest"`
}

// On Unix, syncing the file alone does not persist its new directory entry.
// Windows does not support File.Sync on a directory handle.
func syncParent(path string) error {
	if runtime.GOOS == "windows" {
		return nil
	}
	dir, err := os.Open(filepath.Dir(path))
	if err != nil {
		return err
	}
	return errors.Join(dir.Sync(), dir.Close())
}

func Keygen(path string) (string, error) {
	key, err := age.GenerateX25519Identity()
	if err != nil {
		return "", err
	}
	out, err := config.CreatePrivate(path)
	if err != nil {
		return "", err
	}
	if _, err = fmt.Fprintln(out, key.String()); err == nil {
		err = out.Sync()
	}
	closeErr := out.Close()
	if err != nil || closeErr != nil {
		return "", errors.New("cannot save recovery identity")
	}
	if err = syncParent(path); err != nil {
		return "", err
	}
	return key.Recipient().String(), nil
}

func entry(t *tar.Writer, name string, data []byte) error {
	if len(data) > block {
		return invalid
	}
	if err := t.WriteHeader(&tar.Header{Name: name, Mode: 0600, Size: int64(len(data)), Typeflag: tar.TypeReg}); err != nil {
		return err
	}
	_, err := t.Write(data)
	return err
}

// Bounded chunks let us encrypt pg_dump and bucket streams directly without
// writing plaintext staging archives or seeking through an encrypted stream.
type producer func(io.Writer) error

func writeSet(out io.Writer, recipient string, m *Manifest, sources map[string]producer) error {
	key, err := age.ParseX25519Recipient(recipient)
	if err != nil {
		return errors.New("select an age public recipient")
	}
	encrypted, err := age.Encrypt(out, key)
	if err != nil {
		return err
	}
	t := tar.NewWriter(encrypted)
	m.Format = 1
	m.Files = map[string]checksum{}
	buffer := make([]byte, block)
	for _, name := range components {
		if sources[name] == nil {
			return invalid
		}
		r, w := io.Pipe()
		result := make(chan error, 1)
		go func(write producer) { result <- checkedComponent(name, w, write); _ = w.Close() }(sources[name])
		h := sha256.New()
		var size int64
		for i := 0; ; i++ {
			n, e := io.ReadFull(r, buffer)
			if n > 0 {
				if err := entry(t, fmt.Sprintf("%s/%08d", name, i), buffer[:n]); err != nil {
					_ = r.CloseWithError(err)
					<-result
					return err
				}
				size += int64(n)
				h.Write(buffer[:n])
			}
			if e != nil {
				_ = r.Close()
				if e != io.EOF && e != io.ErrUnexpectedEOF {
					return e
				}
				break
			}
		}
		if err := <-result; err != nil {
			return err
		}
		if size == 0 {
			return invalid
		}
		m.Files[name] = checksum{size, hex.EncodeToString(h.Sum(nil))}
	}
	raw, err := json.Marshal(m)
	if err != nil {
		return err
	}
	if err = entry(t, "manifest.json", raw); err != nil {
		return err
	}
	if err = t.Close(); err != nil {
		return err
	}
	return encrypted.Close()
}

func publish(path, recipient string, manifest Manifest, sources map[string]producer) (Receipt, error) {
	var result Receipt
	file, err := os.CreateTemp(filepath.Dir(path), ".kaede-encrypted-*")
	if err != nil {
		return result, err
	}
	defer os.Remove(file.Name())
	defer file.Close()
	h := sha256.New()
	if err = writeSet(io.MultiWriter(file, h), recipient, &manifest, sources); err != nil {
		return result, err
	}
	if err = file.Sync(); err != nil {
		return result, err
	}
	if _, err = file.Seek(0, 0); err != nil {
		return result, err
	}
	check := sha256.New()
	if _, err = io.Copy(check, file); err != nil || !bytes.Equal(check.Sum(nil), h.Sum(nil)) {
		return result, errors.New("archive read-back failed")
	}
	if err = file.Close(); err != nil {
		return result, err
	}
	// An interrupted write must never replace a previously verified archive.
	if err = os.Link(file.Name(), path); err != nil {
		return result, err
	}
	if err = syncParent(path); err != nil {
		return result, err
	}
	return Receipt{Path: path, SHA256: hex.EncodeToString(h.Sum(nil)), Manifest: manifest}, nil
}

type credentials struct{ Secrets, Quarantine map[string]string }
type opened struct {
	Receipt
	snapshot *config.Snapshot
}

func readSet(path, identity, dest string) (opened, error) {
	var out opened
	info, err := os.Lstat(identity)
	if err != nil || !info.Mode().IsRegular() || info.Size() > 4096 {
		return out, errors.New("use a private age identity file with mode 0600")
	}
	raw, err := config.ReadPrivate(identity)
	if err != nil {
		return out, err
	}
	keys, err := age.ParseIdentities(bytes.NewReader(raw))
	if err != nil {
		return out, errors.New("invalid age identity")
	}
	file, err := os.Open(path)
	if err != nil {
		return out, err
	}
	defer file.Close()
	h := sha256.New()
	plain, err := age.Decrypt(io.TeeReader(file, h), keys...)
	if err != nil {
		return out, errors.New("cannot decrypt recovery set")
	}
	tr := tar.NewReader(plain)
	var yaml, secrets bytes.Buffer
	hdr, err := tr.Next()
	checks := map[string]checksum{}
	for _, name := range components {
		var dst io.Writer = io.Discard
		switch name {
		case "kaede.yaml":
			dst = &yaml
		case "credentials.json":
			dst = &secrets
		default:
			if dest != "" {
				f, e := os.OpenFile(filepath.Join(dest, name), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
				if e != nil {
					return out, e
				}
				defer f.Close()
				dst = f
			}
		}
		digest := sha256.New()
		var n int64
		readErr := checkedComponent(name, io.MultiWriter(dst, digest), func(output io.Writer) error {
			for i := 0; err == nil && hdr.Name == fmt.Sprintf("%s/%08d", name, i); i++ {
				if hdr.Typeflag != tar.TypeReg || hdr.Size <= 0 || hdr.Size > block || ((name == "kaede.yaml" || name == "credentials.json") && n+hdr.Size > 32<<20) {
					return invalid
				}
				amount, e := io.Copy(output, tr)
				if e != nil || amount != hdr.Size {
					return invalid
				}
				n += amount
				hdr, err = tr.Next()
			}
			return nil
		})
		if readErr != nil {
			return out, readErr
		}
		if n == 0 {
			return out, invalid
		}
		checks[name] = checksum{n, hex.EncodeToString(digest.Sum(nil))}
	}
	if err != nil || hdr.Name != "manifest.json" || hdr.Typeflag != tar.TypeReg || hdr.Size > block {
		return out, invalid
	}
	data, err := io.ReadAll(tr)
	if err != nil || json.Unmarshal(data, &out.Manifest) != nil {
		return out, invalid
	}
	// Drain past the tar terminator so age authenticates its final record.
	if _, err = tr.Next(); err != io.EOF {
		return out, invalid
	}
	if n, e := io.Copy(io.Discard, plain); e != nil || n != 0 {
		return out, invalid
	}
	m := out.Manifest
	if err := m.Channel.Validate(); err != nil {
		return out, err
	}
	if m.Format != 1 || m.Created.IsZero() || m.Deployment.Version == "" || m.Deployment.Revision == "" || m.Deployment.Digest == "" || len(m.Files) != len(checks) {
		return out, invalid
	}
	for name, checksum := range checks {
		if m.Files[name] != checksum {
			return out, invalid
		}
	}
	cfg, err := config.Parse(yaml.Bytes())
	var creds credentials
	if err != nil || cfg.Domain != m.Domain || cfg.Profile != m.Deployment.Profile || json.Unmarshal(secrets.Bytes(), &creds) != nil {
		return out, invalid
	}
	out.snapshot = &config.Snapshot{Config: cfg, Secrets: creds.Secrets, Quarantine: creds.Quarantine}
	if err = validate(out.snapshot); err != nil {
		return out, err
	}
	out.Path = path
	out.SHA256 = hex.EncodeToString(h.Sum(nil))
	return out, nil
}

func validate(s *config.Snapshot) error {
	values, err := s.Environment()
	if err != nil {
		return errors.New("incomplete recovery configuration")
	}
	for _, key := range strings.Fields("KAEDE_SECRET_KEY KAEDE_GATEWAY_SECRET_KEY KAEDE_SAFETY_EVIDENCE_KEY KAEDE_DRAGONFLY_URL KAEDE_DATABASE_URL KAEDE_MEDIA_S3_ACCESS_KEY KAEDE_MEDIA_S3_SECRET_KEY POSTGRES_PASSWORD DRAGONFLY_PASSWORD") {
		if values[key] == "" {
			return fmt.Errorf("missing recovery credential %s", key)
		}
	}
	return s.ValidateFeatures()
}

func Verify(path, identity string) (Receipt, error) {
	set, err := readSet(path, identity, "")
	if err != nil {
		return Receipt{}, err
	}
	return set.Receipt, nil
}

// CheckIdentity is used only for moves or handoffs that require offline
// verification. Scheduled capture never needs the decryption key.
func CheckIdentity(path, recipient, identity string) error {
	if recipient == "" {
		s, e := config.Open(path)
		if e != nil {
			return e
		}
		recipient = s.Config.BackupRecipient
	}
	raw, e := config.ReadPrivate(identity)
	if e != nil {
		return e
	}
	keys, e := age.ParseIdentities(bytes.NewReader(raw))
	if e != nil {
		return errors.New("invalid offline age identity")
	}
	for _, key := range keys {
		if x, ok := key.(*age.X25519Identity); ok && x.Recipient().String() == recipient {
			return nil
		}
	}
	return errors.New("offline identity does not match backup recipient")
}
