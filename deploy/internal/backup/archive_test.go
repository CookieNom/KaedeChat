package backup

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
)

func TestRecoverySet(t *testing.T) {
	dir := t.TempDir()
	snapshot, err := config.New("community", "test.example.org")
	if err != nil {
		t.Fatal(err)
	}
	key := filepath.Join(dir, "offline")
	recipient, err := Keygen(key)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = Keygen(key); err == nil {
		t.Fatal("overwrote offline identity")
	}
	cfg, err := snapshot.Config.YAML()
	if err != nil {
		t.Fatal(err)
	}
	creds, err := json.Marshal(credentials{Secrets: snapshot.Secrets})
	if err != nil {
		t.Fatal(err)
	}
	inputs := map[string]producer{
		"kaede.yaml":       bytesSource(cfg),
		"credentials.json": bytesSource(creds),
		"postgres.dump":    bytesSource(fixtureDump(t)),
		"dragonfly.tar":    bytesSource(fixtureBroker(t)),
		"objects.bin":      bytesSource(fixtureObjects()),
	}
	archive := filepath.Join(dir, "recovery.age")
	m := Manifest{Domain: snapshot.Config.Domain, Created: time.Now().UTC(), Deployment: config.Deployment{Profile: "community", Version: "local", Digest: "release", Revision: "revision"}}
	receipt, err := publish(archive, recipient, m, inputs)
	if err != nil {
		t.Fatal(err)
	}
	raw, err := os.ReadFile(archive)
	if err != nil {
		t.Fatal(err)
	}
	for _, v := range []string{"private data", "test.example.org", snapshot.Secrets[snapshot.Config.Credentials["KAEDE_SECRET_KEY"]]} {
		if bytes.Contains(raw, []byte(v)) {
			t.Fatal("backup exposed plaintext")
		}
	}
	if err = os.MkdirAll(filepath.Join(dir, ".kaede", "state"), 0700); err != nil {
		t.Fatal(err)
	}
	status := Status{Started: time.Now()}
	if err = status.finish(archive, &receipt, Offsite{Directory: t.TempDir(), ReceiptKey: strings.Repeat("0", 64)}, nil); err == nil {
		t.Fatal("same filesystem counted as independent")
	}
	if health := Health(archive); health.LastArchiveBytes == 0 || health.State != "copy_failed" || health.Copied || health.SHA256 != receipt.SHA256 {
		t.Fatal(health)
	}
	report, err := Verify(archive, key)
	if err != nil || report.SHA256 != receipt.SHA256 || report.Manifest.Files["objects.bin"].Bytes <= block {
		t.Fatal("invalid recovery", err)
	}
	t.Run("withdrawn before host loss", func(t *testing.T) {
		denied := strings.Repeat("a", 64)
		source := m
		source.Deployment.Version = "1.0.0"
		source.Channel = &release.ChannelState{Version: "1.1.0", Digest: strings.Repeat("b", 64), Revoked: map[string]bool{denied: true}}
		rec, err := publish(filepath.Join(dir, "withdrawn.age"), recipient, source, inputs)
		if err != nil {
			t.Fatal(err)
		}
		opt := compose.Options{ConfigPath: filepath.Join(dir, "destination", "kaede.yaml")}
		target := &release.Manifest{Version: source.Deployment.Version, Images: map[string]string{"backend": "registry/api@sha256:" + denied}}
		_, err = Restore(t.Context(), rec.Path, key, rec.SHA256, target.Version, opt, nil, RestorePolicy{Signed: target})
		if err == nil || !strings.Contains(err.Error(), "withdrawn") {
			t.Fatal("expected archived withdrawal", err)
		}
		if _, err := os.Stat(filepath.Dir(opt.ConfigPath)); !os.IsNotExist(err) {
			t.Fatal("withdrawn restore created a destination")
		}
	})
	t.Run("independent filesystem", func(t *testing.T) {
		root := os.Getenv("KAEDECTL_TEST_OFFSITE_ROOT")
		if root == "" {
			t.Skip("set KAEDECTL_TEST_OFFSITE_ROOT to a disposable second filesystem")
		}
		copies, err := os.MkdirTemp(root, "kaede-offsite-*")
		if err != nil {
			t.Fatal(err)
		}
		defer os.RemoveAll(copies)
		target := Offsite{Directory: copies}
		_, id, err := target.check(archive)
		if err != nil {
			t.Fatal(err)
		}
		target.Identity = id
		// A timer with a missing or changed signing key must leave the
		// local capture available without publishing an unsigned archive.
		pinned := target
		pinned.ReceiptKey = strings.Repeat("0", 64)
		for _, scenario := range []string{"missing", "mismatched"} {
			if scenario == "mismatched" {
				if _, err := ReceiptPublicKey(archive); err != nil {
					t.Fatal(err)
				}
			}
			if err := status.finish(archive, &receipt, pinned, nil); err == nil || !strings.Contains(err.Error(), "signing key") {
				t.Fatalf("%s signing key did not fail the copy: %v", scenario, err)
			}
			if health := Health(archive); health.State != "copy_failed" || health.Copied || health.SHA256 != receipt.SHA256 {
				t.Fatal(health)
			}
			if entries, err := os.ReadDir(copies); err != nil || len(entries) != 0 {
				t.Fatalf("%s signing key left offsite files: %v, %v", scenario, entries, err)
			}
		}
		if err = status.finish(archive, &receipt, target, nil); err != nil {
			t.Fatal(err)
		}
		if err = target.copy(receipt, archive); err == nil {
			t.Fatal("overwrote independent copy")
		}
		copied := filepath.Join(copies, "recovery.age")
		report, err := VerifySigned(copied, key, receipt.ReceiptKey)
		if err != nil || report.SHA256 != receipt.SHA256 || !report.SenderVerified {
			t.Fatal("independent recovery failed", err)
		}
		if _, err = VerifySigned(copied, key, strings.Repeat("0", 64)); err == nil {
			t.Fatal("accepted wrong signing key")
		}
		// Someone with only the public age recipient can replace the archive
		// with another well-formed encrypted set, but cannot sign its digest.
		second, err := publish(filepath.Join(copies, "other.age"), recipient, m, inputs)
		if err != nil {
			t.Fatal(err)
		}
		if err = os.Rename(second.Path, copied); err != nil {
			t.Fatal(err)
		}
		if _, err = VerifySigned(copied, key, receipt.ReceiptKey); err == nil {
			t.Fatal("accepted substituted valid archive")
		}
		target.ReceiptKey = receipt.ReceiptKey
		t.Run("rotate only signed local copies", func(t *testing.T) {
			rotation := target
			rotation.KeepLocal = 1
			day := time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC)
			item := receipt
			item.Path = filepath.Join(dir, ArchiveName(day, true))
			first := item.Path
			if err := os.WriteFile(first, raw, 0600); err != nil {
				t.Fatal(err)
			}
			if err := status.finish(archive, &item, rotation, nil); err != nil {
				t.Fatal(err)
			}
			remote := filepath.Join(copies, filepath.Base(first))
			if err := os.WriteFile(remote, []byte("damaged"), 0600); err != nil {
				t.Fatal(err)
			}
			item.Path = filepath.Join(dir, ArchiveName(day.Add(24*time.Hour), true))
			if err := os.WriteFile(item.Path, raw, 0600); err != nil {
				t.Fatal(err)
			}
			if err := status.finish(archive, &item, rotation, nil); err == nil || Health(archive).State != "retention_failed" {
				t.Fatal("damaged offsite copy allowed rotation")
			}
			if _, err := os.Stat(first); err != nil {
				t.Fatal("lost local backup")
			}
			if err := os.WriteFile(remote, raw, 0600); err != nil {
				t.Fatal(err)
			}
			if err := rotation.rotateLocal(item.Path); err != nil {
				t.Fatal(err)
			}
			if _, err := os.Stat(first); !os.IsNotExist(err) {
				t.Fatal("old local copy retained")
			}
			for _, file := range []string{archive, item.Path, remote, remote + ".sig"} {
				if _, err := os.Stat(file); err != nil {
					t.Fatal(err)
				}
			}
		})
		target.Directory = filepath.Join(copies, "replacement")
		if err = os.Mkdir(target.Directory, 0700); err != nil {
			t.Fatal(err)
		}
		if err = target.copy(receipt, archive); err == nil {
			t.Fatal("accepted replacement directory")
		}
	})
	other := filepath.Join(dir, "different")
	if _, err = Keygen(other); err != nil {
		t.Fatal(err)
	}
	if _, err = Verify(archive, other); err == nil {
		t.Fatal("accepted wrong identity")
	}
	path := filepath.Join(dir, "kaede.yaml")
	if err = snapshot.Save(path); err != nil {
		t.Fatal(err)
	}
	d := config.Deployment{Revision: snapshot.Revision, Profile: "community", Version: "1.0.0", Phase: "isolated-verified", ArchiveSHA256: receipt.SHA256, RecoverySHA256: receipt.SHA256}
	if err = d.Record(path); err != nil {
		t.Fatal(err)
	}
	if _, e := VerifyCutover(path, archive, key, receipt.SHA256, d.Version, snapshot, false); e == nil || !strings.Contains(e.Error(), "--accept-data-loss") {
		t.Fatal("ordinary or pre-marker archive did not require loss acknowledgement", e)
	}
	if got, e := VerifyCutover(path, archive, key, receipt.SHA256, d.Version, snapshot, true); e != nil || got.StayStopped || got.Deployment != d || !strings.Contains(got.Capture, m.Created.Format(time.RFC3339)) {
		t.Fatal("verified cutover unavailable", e)
	}
	if _, e := VerifyCutover(path, archive, other, receipt.SHA256, d.Version, snapshot, true); e == nil {
		t.Fatal("skipped archive revalidation")
	}
	if _, e := VerifyCutover(path, archive, key, "wrong", d.Version, snapshot, true); e == nil {
		t.Fatal("ignored trusted receipt")
	}
	m.StayStopped = true
	final, err := publish(filepath.Join(dir, "move.age"), recipient, m, inputs)
	if err != nil {
		t.Fatal(err)
	}
	d.ArchiveSHA256 = final.SHA256
	if err = d.Record(path); err != nil {
		t.Fatal(err)
	}
	if got, e := VerifyCutover(path, final.Path, key, final.SHA256, d.Version, snapshot, false); e != nil || !got.StayStopped {
		t.Fatal("final capture was not recognized at cutover", e)
	}
	d.ArchiveSHA256 = receipt.SHA256
	d.Phase = "isolated-restore"
	if err = d.Record(path); err != nil {
		t.Fatal(err)
	}
	if _, e := VerifyCutover(path, archive, key, receipt.SHA256, d.Version, snapshot, true); e == nil {
		t.Fatal("accepted incomplete restore")
	}
	for _, damaged := range [][]byte{raw[:len(raw)-1], append(bytes.Clone(raw), 1), bytes.Clone(raw)} {
		if len(damaged) == len(raw) {
			damaged[len(raw)/2] ^= 1
		}
		if err = os.WriteFile(archive, damaged, 0600); err != nil {
			t.Fatal(err)
		}
		if _, err = Verify(archive, key); err == nil {
			t.Fatal("accepted modified recovery set")
		}
	}
	inputs["postgres.dump"] = bytesSource([]byte("TRUNCATED"))
	short := filepath.Join(dir, "short.age")
	if _, err = publish(short, recipient, m, inputs); err == nil {
		t.Fatal("published a truncated database dump")
	}
	if _, err = os.Stat(short); !os.IsNotExist(err) {
		t.Fatal("exposed short dump")
	}
	inputs["postgres.dump"] = bytesSource(fixtureDump(t))
	inputs["objects.bin"] = func(w io.Writer) error { _, _ = w.Write([]byte("partial")); return io.ErrUnexpectedEOF }
	incomplete := filepath.Join(dir, "incomplete.age")
	if _, err = publish(incomplete, recipient, m, inputs); err == nil {
		t.Fatal("published incomplete capture")
	}
	if _, err = os.Stat(incomplete); !os.IsNotExist(err) {
		t.Fatal("partial file exposed")
	}
}

func TestBackupSpaceBeforeStopping(t *testing.T) {
	dir := t.TempDir()
	check := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	check(os.Chmod(dir, 0700))
	path := filepath.Join(dir, "kaede.yaml")
	s, err := config.New("community", "space.example.org")
	check(err)
	recipient, err := Keygen(filepath.Join(dir, "offline"))
	check(err)
	check(s.Config.Set("backup.minimum_free", "8000000TiB"))
	check(s.Save(path))
	check((config.Deployment{Profile: "community", Version: "local", Revision: s.Revision}).Record(path))
	check((Status{State: "complete", LastArchiveBytes: 12345, Started: time.Now()}).record(path))
	t.Setenv("PATH", dir)
	destination := filepath.Join(dir, "set.age")
	_, err = Create(context.Background(), path, destination, recipient, Offsite{}, false, nil)
	if err == nil || !strings.Contains(err.Error(), "free bytes") {
		t.Fatal("missed insufficient space before Compose", err)
	}
	if status := Health(path); status.LastArchiveBytes != 12345 || status.State != "failed" || len(status.ActiveBeforeStop) != 0 {
		t.Fatal("failed preflight erased archive estimate or touched writers", status)
	}
	if _, err = os.Stat(destination); !os.IsNotExist(err) {
		t.Fatal("published incomplete archive")
	}
}
