//go:build !windows

package distribution

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
)

func testBundle(t *testing.T, garage string) (string, string, string, Options) {
	t.Helper()
	dir := t.TempDir()
	t.Setenv("HOME", dir)
	t.Setenv("DOCKER_CONFIG", dir)
	bundle := filepath.Join(dir, "release")
	trust := filepath.Join(dir, "root.json")
	mirrors := filepath.Join(dir, "mirrors.json")
	write(t, trust, []byte("{}"))
	write(t, mirrors, []byte(`{"clamav":"registry.invalid/clamav","frontend":"registry.invalid/frontend","backend":"registry.invalid/backend"}`))
	pin, layer := fixture(t, filepath.Join(bundle, "images", "backend"))
	fixture(t, filepath.Join(bundle, "images", "frontend"))
	fixture(t, filepath.Join(bundle, "images", "clamav"))
	hash := func(b []byte) string { return fmt.Sprintf("%x", sha256.Sum256(b)) }
	body := []byte("{}")
	digest := hash(body)
	version := "1.0.0"
	m := release.Manifest{Format: 1, Version: version, Source: strings.Repeat("a", 40), MinimumInstaller: version, MinimumUpgrade: version,
		MigrationSHA256: digest, SettingsSHA256: digest, Artifacts: map[string]string{"kaede.schema.json": digest, "migrations.json": digest, "pulumi-cli": digest},
		Images: map[string]string{"backend": "ghcr.io/app/backend@" + pin, "frontend": "ghcr.io/app/frontend@" + pin, "clamav": "ghcr.io/app/clamav@" + pin}}
	if garage != "" {
		oras, err := exec.LookPath("oras")
		if err != nil {
			t.Fatal(err)
		}
		if err = os.Symlink(oras, filepath.Join(dir, "oras")); err != nil {
			t.Fatal(err)
		}
		m.Images["garage"] = os.Getenv("KAEDE_TEST_OCI_REF")
		_, digest := canonical(m.Images["garage"])
		cmd := exec.Command(oras, "cp", "--from-oci-layout", "--to-oci-layout", garage+"@"+digest, filepath.Join(bundle, "images", "garage")+":kaede")
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("copy Garage: %v %s", err, out)
		}
	}
	raw, _ := json.Marshal(m)
	channel, _ := json.Marshal(map[string]any{"format": 1, "source": m.Source, "version": version, "manifest_sha256": hash(raw), "revoked": []string{}})
	for name, data := range map[string][]byte{"release.json": raw, "channel.json": channel, "migrations.json": body, "kaede.schema.json": body, "SHA256SUMS": body} {
		write(t, filepath.Join(bundle, name), data)
		write(t, filepath.Join(bundle, name+".sigstore.json"), []byte("signed"))
	}
	t.Setenv("PATH", dir)
	t.Setenv("ROOT", trust)
	t.Setenv("MARK", filepath.Join(dir, "write-attempt"))
	for name, script := range map[string]string{
		"cosign": `test "$1" = verify-blob && test "$2" = --bundle && test "$4" = --certificate-identity && test "$5" = "https://github.com/CookieNom/KaedeChat/.github/workflows/server-release.yml@refs/tags/server-v1.0.0" && test "$6" = --certificate-oidc-issuer && test "$8" = --trusted-root && test "$9" = "$ROOT" && test "$(/bin/cat "$3")" = signed`,
		"oras":   `echo write >"$MARK"; exit 1`,
	} {
		if name == "oras" && garage != "" {
			continue
		}
		if err := os.WriteFile(filepath.Join(dir, name), []byte("#!/bin/sh\n"+script+"\n"), 0700); err != nil {
			t.Fatal(err)
		}
	}
	opts := Options{Policy: release.Policy{Installer: version, TrustedRoot: trust}}
	return bundle, mirrors, layer, opts
}

func TestVerifyBeforeImport(t *testing.T) {
	bundle, mirrors, layer, opts := testBundle(t, "")
	run := func(verify bool) error {
		opts.VerifyOnly = verify
		_, err := Import(context.Background(), bundle, opts.Policy.Installer, mirrors, opts)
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

func TestDockerImportDestination(t *testing.T) {
	for _, key := range []string{"DOCKER_HOST", "DOCKER_CONTEXT"} {
		t.Run(key, func(t *testing.T) {
			t.Setenv("DOCKER_HOST", "")
			t.Setenv("DOCKER_CONTEXT", "default")
			t.Setenv(key, "other")
			_, err := Import(t.Context(), t.TempDir(), "1.0.0", "", Options{Docker: true, Policy: release.Policy{TrustedRoot: "root.json"}})
			if err == nil || !strings.Contains(err.Error(), "default Docker context") {
				t.Fatal("unexpected import destination", err)
			}
		})
	}
}

// Run only with the disposable, network-isolated engine in offline-images.sh.
func TestDockerOfflineLoad(t *testing.T) {
	dir := os.Getenv("KAEDE_TEST_OCI_LAYOUT")
	if dir == "" {
		t.Skip("requires isolated Docker with the containerd image store")
	}
	root, err := compose.DockerCommand(t.Context(), "info", "--format", "{{.DockerRootDir}}").Output()
	if err != nil || strings.TrimSpace(string(root)) != filepath.Join(filepath.Dir(dir), "data") {
		t.Fatal("expected a dedicated offline Docker engine")
	}
	ref := os.Getenv("KAEDE_TEST_OCI_REF")
	repo, digest := canonical(ref)
	l, err := verifyLayout(dir, digest, nil)
	if err != nil {
		t.Fatal(err)
	}
	if err := l.load(t.Context(), repo+":kaede-"+digest[7:], repo+"@"+digest); err != nil {
		t.Fatal(err)
	}
	// Compose receives the original tag@digest, not the importer's temporary tag.
	p := compose.Project{Name: "kaede-offline", File: filepath.Join(t.TempDir(), "compose.yaml")}
	write(t, p.File, []byte("services:\n  garage:\n    network_mode: none\n    image: "+ref+"\n"))
	if out, err := p.Command(t.Context(), "create", "--pull", "never").CombinedOutput(); err != nil {
		t.Fatalf("offline Compose create: %v %s", err, out)
	}
}

func TestOfflineMirror(t *testing.T) {
	port := os.Getenv("KAEDE_TEST_REGISTRY_PORT")
	if port == "" {
		t.Skip("requires disposable loopback registry")
	}
	n, err := strconv.ParseUint(port, 10, 16)
	if err != nil || n == 0 || os.Getenv("KAEDE_TEST_OCI_LAYOUT") == "" {
		t.Fatal("invalid mirror fixture")
	}
	bundle, mirrors, _, opts := testBundle(t, os.Getenv("KAEDE_TEST_OCI_LAYOUT"))
	host := "localhost:" + port + "/kaede/"
	mapping, _ := json.Marshal(map[string]string{"backend": host + "backend", "frontend": host + "frontend", "clamav": host + "clamav", "garage": host + "garage"})
	write(t, mirrors, mapping)
	version := opts.Policy.Installer
	m, err := Import(t.Context(), bundle, version, mirrors, opts)
	if err != nil {
		t.Fatal(err)
	}
	_, suffix, _ := strings.Cut(os.Getenv("KAEDE_TEST_OCI_REF"), ":")
	if m.Images["garage"] != host+"garage:"+suffix {
		t.Fatal("lost upstream version or digest")
	}
	// Export resolves the mirrored images by digest, including both platforms.
	dest := filepath.Join(t.TempDir(), "export")
	if _, err := Export(t.Context(), filepath.Join(bundle, "release.json"), dest, version, mirrors, opts); err != nil {
		t.Fatal(err)
	}
	opts.VerifyOnly = true
	if _, err := Import(t.Context(), dest, version, "", opts); err != nil {
		t.Fatal(err)
	}
}
