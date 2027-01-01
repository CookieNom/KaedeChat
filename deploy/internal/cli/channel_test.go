//go:build unix

package cli

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
)

func TestCachedDeploymentWithdrawal(t *testing.T) {
	root := t.TempDir()
	path := filepath.Join(root, "kaede.yaml")
	s, err := config.New("community", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	if err = s.Save(path); err != nil {
		t.Fatal(err)
	}
	// Isolate the channel decision from signatures and prevent any live Docker calls.
	t.Setenv("PATH", root)
	write := func(name string, data []byte) {
		t.Helper()
		if err := os.WriteFile(filepath.Join(root, name), data, 0700); err != nil {
			t.Fatal(err)
		}
	}
	write("cosign", []byte("#!/bin/sh\nexit 0\n"))
	schema, err := config.Schema()
	if err != nil {
		t.Fatal(err)
	}
	digest := fmt.Sprintf("%x", sha256.Sum256(schema))
	pin := strings.Repeat("1", 64)
	m := release.Manifest{Format: 1, Source: strings.Repeat("a", 40), Version: "1.0.0", MinimumInstaller: "0.0.0", MinimumUpgrade: "0.0.0",
		MigrationSHA256: digest, SettingsSHA256: digest, Artifacts: map[string]string{"kaede.schema.json": digest, "migrations.json": digest},
		Images: map[string]string{"backend": "registry/api@sha256:" + pin, "frontend": "registry/web@sha256:" + digest, "clamav": "registry/clamav@sha256:" + digest}}
	raw, err := json.Marshal(m)
	if err != nil {
		t.Fatal(err)
	}
	write("release.json", raw)
	write("channel.json", []byte(fmt.Sprintf(`{"format":1,"version":"1.0.0","source":"%s","manifest_sha256":"%x","revoked":[]}`, m.Source, sha256.Sum256(raw))))
	for _, name := range []string{"release.json", "channel.json"} {
		write(name+".sigstore.json", []byte("{}"))
	}
	if err := (config.Deployment{Revision: s.Revision, Version: m.Version, Profile: "community", Project: "test"}).Record(path); err != nil {
		t.Fatal(err)
	}
	latest := m
	latest.Version = "1.1.0"
	latest.Digest = strings.Repeat("2", 64)
	latest.Images = map[string]string{"backend": "registry/api@sha256:" + digest, "frontend": m.Images["frontend"], "clamav": m.Images["clamav"]}
	latest.Revoked = map[string]bool{pin: true}
	if err := release.Observe(path, m.Version, &latest); err != nil {
		t.Fatal(err)
	}
	for _, command := range []string{"plan", "deploy"} {
		var output strings.Builder
		args := []string{command, "--config", path, "--server-version", m.Version, "--release", filepath.Join(root, "release.json"), "--yes"}
		if Run(args, &output, &output) == 0 || !strings.Contains(output.String(), "withdrawn") {
			t.Errorf("%s missed saved withdrawal: %s", command, output.String())
		}
	}
}
