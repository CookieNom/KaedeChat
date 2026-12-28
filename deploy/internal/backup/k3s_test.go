package backup

import (
	"bytes"
	"crypto/sha256"
	"fmt"
	"os"
	"path/filepath"
	"testing"

	"filippo.io/age"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func TestK3sRecoveryPair(t *testing.T) {
	dir := t.TempDir()
	identity := filepath.Join(dir, "key")
	recipient, err := Keygen(identity)
	if err != nil {
		t.Fatal(err)
	}
	key, err := age.ParseX25519Recipient(recipient)
	if err != nil {
		t.Fatal(err)
	}
	token := []byte("K10-test-only-server-token")
	original := bytes.Repeat([]byte("private datastore"), 5000)
	source := filepath.Join(dir, "source")
	if err = os.WriteFile(source, original, 0600); err != nil {
		t.Fatal(err)
	}
	for kind, file := range map[string]string{"etcd": "snapshot", "sqlite": "state.db"} {
		t.Run(kind, func(t *testing.T) {
			var data bytes.Buffer
			if err := sealServer(&data, key, token, source, kind); err != nil {
				t.Fatal(err)
			}
			if bytes.Contains(data.Bytes(), token) || bytes.Contains(data.Bytes(), original[:128]) {
				t.Fatal("plaintext recovery data")
			}
			path := filepath.Join(dir, kind+".age")
			dest := filepath.Join(dir, kind)
			if err := os.WriteFile(path, data.Bytes(), 0600); err != nil {
				t.Fatal(err)
			}
			digest := fmt.Sprintf("%x", sha256.Sum256(data.Bytes()))
			if _, err := UnpackK3s(path, identity, fmt.Sprintf("%064d", 0), dest); err == nil {
				t.Fatal("trusted receipt ignored")
			}
			if got, err := UnpackK3s(path, identity, digest, dest); err != nil || got != kind {
				t.Fatal(got, err)
			}
			if _, err := UnpackK3s(path, identity, digest, dest); err == nil {
				t.Fatal("reused existing directory")
			}
			for name, want := range map[string][]byte{"token": token, file: original} {
				if got, err := config.ReadPrivate(filepath.Join(dest, name)); err != nil || !bytes.Equal(got, want) {
					t.Fatal("private recovery file mismatch", name, err)
				}
			}
			broken := data.Bytes()[:data.Len()-1]
			if err := os.WriteFile(path, broken, 0600); err != nil {
				t.Fatal(err)
			}
			if _, err := UnpackK3s(path, identity, fmt.Sprintf("%x", sha256.Sum256(broken)), dest+"-partial"); err == nil {
				t.Fatal("accepted truncated snapshot")
			}
			if _, err := os.Stat(dest + "-partial"); !os.IsNotExist(err) {
				t.Fatal("partial recovery files left behind")
			}
		})
	}
}
