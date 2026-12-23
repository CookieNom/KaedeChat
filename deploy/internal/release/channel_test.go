package release

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestStableServerReleaseSelection(t *testing.T) {
	v, err := newest([]string{"1.10.0", "v50.0.0", "server-v2.9.0", "server-v02.22.1", "server-v2.10.3", "server-v3.4.5-pre", "server-v2.10.2"})
	if v != "2.10.3" || err != nil {
		t.Fatal(v, err)
	}
	if _, err = newest([]string{"server-v1.0.0-rc1"}); err == nil {
		t.Fatal("prerelease accepted")
	}
}

func TestChannelPersistsFloorAndRevocations(t *testing.T) {
	root := t.TempDir()
	if err := os.MkdirAll(filepath.Join(root, ".kaede", "state"), 0700); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(root, "kaede.yaml")
	check := func(m Manifest) error { return Observe(path, "1.0.0", &m) }
	digest := hash([]byte("schema"))
	denied := hash([]byte("withdrawn"))
	image := "registry/app@sha256:" + digest
	m := Manifest{Format: 1, Version: "1.10.0", MinimumInstaller: "1.0.0", MinimumUpgrade: "1.0.0", Source: strings.Repeat("a", 40),
		Digest: hash([]byte("first")), Revoked: map[string]bool{denied: true}, MigrationSHA256: digest, SettingsSHA256: digest,
		Images: map[string]string{"backend": image, "frontend": image}, Artifacts: map[string]string{"kaede.schema.json": digest}}
	if err := check(m); err != nil {
		t.Fatal(err)
	}
	m.Revoked = map[string]bool{}
	m.Digest = hash([]byte("other"))
	if check(m) == nil {
		t.Fatal("same-version replacement accepted")
	}
	m.Version = "1.9.9"
	if check(m) == nil {
		t.Fatal("replayed older channel accepted")
	}
	m.Version = "1.11.0"
	m.Images["backend"] = "registry/app@sha256:" + denied
	if check(m) == nil {
		t.Fatal("revocation erased by a newer channel")
	}
	m.Images["backend"] = image
	if err := check(m); err != nil {
		t.Fatal(err)
	}
	prior := m
	prior.Version = "1.9.0"
	prior.Digest = hash([]byte("prior"))
	prior.Revoked = map[string]bool{}
	installed := m
	installed.Version = "1.10.0"
	installed.Revoked = map[string]bool{}
	policy := Policy{Installer: "1.0.0"}
	if err := ObserveTransition(path, &installed, &prior, true, policy); err != nil {
		t.Fatal(err)
	}
	if check(installed) == nil {
		t.Fatal("rollback lowered the channel floor")
	}
	prior.Artifacts = map[string]string{"kaede.schema.json": digest, "helper": denied}
	if ObserveTransition(path, &installed, &prior, true, policy) == nil {
		t.Fatal("manual rollback bypassed saved withdrawal")
	}

}

func TestTimerRestrictsDurationsAndEscapesPaths(t *testing.T) {
	s, timer, err := units("instance", []string{"/some dir/$env/%n"}, "6h", time.Minute)
	if err != nil || !strings.Contains(s, `"/some dir/$$env/%%n"`) || !strings.Contains(timer, "OnUnitInactiveSec=21600s") || !strings.Contains(timer, "RandomizedDelaySec=60s") {
		t.Fatal(s, timer, err)
	}
	if _, _, err = units("instance", []string{"/path\nExecStart=bad"}, "1d", 0); err == nil {
		t.Fatal("multiline argument accepted")
	}
	if _, _, err = units("instance", nil, "6h", 7*time.Hour); err == nil {
		t.Fatal("excessive jitter accepted")
	}
}
