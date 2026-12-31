//go:build unix

package cli

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func TestUnattendedEdit(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "kaede.yaml")
	credential := filepath.Join(dir, "integration")
	marker := []byte("private_GIF_key")
	run := func(want int, args ...string) {
		t.Helper()
		var out, stderr bytes.Buffer
		got := Run(append([]string{"--config", path, "--output", "json", "--non-interactive"}, args...), &out, &stderr)
		if bytes.Contains(out.Bytes(), marker) || bytes.Contains(stderr.Bytes(), marker) {
			t.Fatal("credential leaked")
		}
		if got != want || stderr.Len() != 0 || !json.Valid(out.Bytes()) {
			t.Fatalf("%v returned %d, stdout %q, stderr %q", args, got, out.String(), stderr.String())
		}
	}
	run(0, "init", "--domain", "chat.example.org", "--dry-run")
	if entries, err := os.ReadDir(dir); err != nil || len(entries) != 0 {
		t.Fatal("preview wrote installation files")
	}
	run(0, "init", "--domain", "chat.example.org", "--yes")
	run(2, "configure", "integrations")
	run(2, "config", "set", "settings.KAEDE_KLIPY_ENABLED", "true", "--yes")
	if err := os.WriteFile(credential, marker, 0600); err != nil {
		t.Fatal(err)
	}
	supply := []string{"config", "credential", "KAEDE_KLIPY_API_KEY", "--file", credential, "--yes"}
	if err := os.Chmod(credential, 0644); err != nil {
		t.Fatal(err)
	}
	run(2, supply...)
	if err := os.Chmod(credential, 0600); err != nil {
		t.Fatal(err)
	}
	run(2, "config", "credential", "KAEDE_SECRET_KEY", "--file", credential, "--yes")
	// The API parses supplied keys even before the operator enables the feature.
	before, err := config.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(credential, append(marker, '\n'), 0600); err != nil {
		t.Fatal(err)
	}
	run(2, supply...)
	run(2, "config", "credential", "TURNSTILE_SECRET", "--file", credential, "--yes")
	run(2, "config", "set", "settings.KAEDE_TURNSTILE_SITE_KEY", "short", "--yes")
	after, err := config.Open(path)
	if err != nil || after.Revision != before.Revision {
		t.Fatal("invalid integration input changed the saved revision", err)
	}
	if err := os.WriteFile(credential, marker, 0600); err != nil {
		t.Fatal(err)
	}
	run(0, supply...)
	run(0, "config", "set", "settings.KAEDE_KLIPY_ENABLED", "true", "--yes")
	run(0, "config", "show")
	run(0, "config", "set", "settings.KAEDE_KLIPY_ENABLED", "false", "--dry-run")
	s, err := config.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	if s.Config.Settings["KAEDE_KLIPY_ENABLED"] != "true" || s.Secrets[s.Config.Credentials["KAEDE_KLIPY_API_KEY"]] != string(marker) {
		t.Fatal("unexpected persisted integration")
	}
	run(0, "config", "set", "settings.KAEDE_MEDIA_S3_ENDPOINT", "https://objects.example.org", "--yes")
	run(2, "config", "set", "settings.KAEDE_MEDIA_STORAGE_BACKEND", "s3", "--yes")
	marker = []byte("private_external_secret")
	if err = os.WriteFile(credential, []byte("KAEDE_MEDIA_S3_ACCESS_KEY=external-access-key\nKAEDE_MEDIA_S3_SECRET_KEY="+string(marker)), 0600); err != nil {
		t.Fatal(err)
	}
	run(0, "config", "credential", "media-s3", "--file", credential, "--yes")
	run(0, "config", "validate")
	s, err = config.Open(path)
	if err != nil || s.Config.Settings["KAEDE_MEDIA_STORAGE_BACKEND"] != "s3" || s.Config.Settings["KAEDE_MEDIA_S3_CREATE_BUCKETS"] != "false" || s.Secrets[s.Config.Credentials["KAEDE_MEDIA_S3_SECRET_KEY"]] != string(marker) {
		t.Fatal("external storage settings and keys were not saved together", err)
	}
}
