//go:build !windows

package distribution

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/release"
)

func TestVerifyBeforeImport(t *testing.T) {
	dir := t.TempDir()
	bundle := filepath.Join(dir, "release")
	trust := filepath.Join(dir, "root.json")
	mirrors := filepath.Join(dir, "mirrors.json")
	write(t, trust, []byte("{}"))
	write(t, mirrors, []byte(`{"frontend":"registry.invalid/frontend","backend":"registry.invalid/backend"}`))
	pin, layer := fixture(t, filepath.Join(bundle, "images", "backend"))
	fixture(t, filepath.Join(bundle, "images", "frontend"))
	hash := func(b []byte) string { return fmt.Sprintf("%x", sha256.Sum256(b)) }
	body := []byte("{}")
	digest := hash(body)
	version := "1.0.0"
	m := release.Manifest{Format: 1, Version: version, Source: strings.Repeat("a", 40), MinimumInstaller: version, MinimumUpgrade: version,
		MigrationSHA256: digest, SettingsSHA256: digest, Artifacts: map[string]string{"kaede.schema.json": digest, "migrations.json": digest, "pulumi-cli": digest},
		Images: map[string]string{"backend": "ghcr.io/app/backend@" + pin, "frontend": "ghcr.io/app/frontend@" + pin}}
	raw, _ := json.Marshal(m)
	channel, _ := json.Marshal(map[string]any{"format": 1, "source": m.Source, "version": version, "manifest_sha256": hash(raw), "revoked": []string{}})
	for name, data := range map[string][]byte{"release.json": raw, "channel.json": channel, "migrations.json": body, "kaede.schema.json": body, "SHA256SUMS": body} {
		write(t, filepath.Join(bundle, name), data)
		write(t, filepath.Join(bundle, name+".sigstore.json"), []byte("signed"))
	}
	// Restrict PATH to these test doubles so the test can never publish.
	t.Setenv("PATH", dir)
	t.Setenv("ROOT", trust)
	t.Setenv("MARK", filepath.Join(dir, "write-attempt"))
	for name, script := range map[string]string{
		"cosign": `test "$1" = verify-blob && test "$2" = --bundle && test "$4" = --certificate-identity && test "$5" = "https://github.com/CookieNom/KaedeChat/.github/workflows/server-release.yml@refs/tags/server-v1.0.0" && test "$6" = --certificate-oidc-issuer && test "$8" = --trusted-root && test "$9" = "$ROOT" && test "$(/bin/cat "$3")" = signed`,
		"oras":   `echo write >"$MARK"; exit 1`,
	} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte("#!/bin/sh\n"+script+"\n"), 0700); err != nil {
			t.Fatal(err)
		}
	}
	opts := Options{Policy: release.Policy{Installer: version, TrustedRoot: trust}}
	run := func(verify bool) error {
		opts.VerifyOnly = verify
		_, err := Import(context.Background(), bundle, version, mirrors, opts)
		return err
	}
	if err := run(true); err != nil {
		t.Fatal(err)
	}
	opts.IncludeInfra = true
	if err := run(true); err == nil || !strings.Contains(err.Error(), "pulumi-cli") {
		t.Fatal("missing requested infrastructure accepted", err)
	}
	opts.IncludeInfra = false
	write(t, filepath.Join(bundle, "images", "frontend", blob(layer)), []byte("changed"))
	if err := run(false); err == nil || !strings.Contains(err.Error(), layer) {
		t.Fatal("corrupt image accepted", err)
	}
	write(t, filepath.Join(bundle, "migrations.json"), []byte("changed"))
	if err := run(false); err == nil || !strings.Contains(err.Error(), "checksum") {
		t.Fatal("corrupt release asset accepted", err)
	}
	write(t, filepath.Join(bundle, "release.json.sigstore.json"), []byte("untrusted"))
	if err := run(false); err == nil || !strings.Contains(err.Error(), "signature") {
		t.Fatal("bad signature accepted", err)
	}
	if _, err := os.Lstat(os.Getenv("MARK")); !os.IsNotExist(err) {
		t.Fatal("registry changed during validation")
	}
}
