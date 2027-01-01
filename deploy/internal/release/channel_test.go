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
		Images: map[string]string{"backend": image, "frontend": image, "clamav": image}, Artifacts: map[string]string{"kaede.schema.json": digest}}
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
	if err := CheckDeployment(path, prior.Version, &prior, true); err != nil {
		t.Fatalf("trusted rollback cannot be reconfigured: %v", err)
	}
	if CheckDeployment(path, "", &prior, false) == nil || CheckDeployment(path, installed.Version, &prior, true) == nil {
		t.Fatal("accepted older release without an installed rollback")
	}
	if check(installed) == nil {
		t.Fatal("rollback lowered the channel floor")
	}
	prior.Artifacts = map[string]string{"kaede.schema.json": digest, "helper": denied}
	if ObserveTransition(path, &installed, &prior, true, policy) == nil {
		t.Fatal("manual rollback bypassed saved withdrawal")
	}

}

func TestLeaveWithdrawnRelease(t *testing.T) {
	root := t.TempDir()
	if err := os.MkdirAll(filepath.Join(root, ".kaede", "state"), 0700); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(root, "kaede.yaml")
	policy := Policy{Installer: "1.0.0"}
	schema := hash([]byte("schema"))
	makeRelease := func(version string) Manifest {
		return Manifest{Format: 1, Version: version, Source: strings.Repeat("a", 40), MinimumInstaller: "1.0.0", MinimumUpgrade: "1.0.0", QueueProtocol: 1,
			Digest: hash([]byte(version)), ChannelDigest: hash([]byte("channel" + version)), Revoked: map[string]bool{},
			MigrationSHA256: schema, SettingsSHA256: schema, Artifacts: map[string]string{"kaede.schema.json": schema},
			Images: map[string]string{"backend": "registry/api@sha256:" + hash([]byte("api"+version)), "frontend": "registry/web@sha256:" + schema, "clamav": "registry/clamav@sha256:" + schema},
			Paths:  []MigrationPath{{schema, schema, []string{}}}}
	}
	t.Run("newer notice during interrupted switch", func(t *testing.T) {
		path := filepath.Join(t.TempDir(), "kaede.yaml")
		if err := os.MkdirAll(filepath.Join(filepath.Dir(path), ".kaede", "state"), 0700); err != nil {
			t.Fatal(err)
		}
		old, target, latest := makeRelease("1.0.0"), makeRelease("1.1.0"), makeRelease("1.2.0")
		old.installedOnly = true
		if err := ObserveTransition(path, &old, &target, false, policy); err != nil {
			t.Fatal(err)
		}
		resume := policy
		resume.ResumeSHA256 = TransitionPin(&old, &target, false)
		if err := Observe(path, old.Version, &latest); err != nil {
			t.Fatal(err)
		}
		if err := ObserveTransition(path, &old, &target, false, resume); err != nil {
			t.Fatal("newer notice blocked the original switch", err)
		}
		if ObserveTransition(path, &old, &target, false, policy) == nil {
			t.Fatal("resume lowered the release floor")
		}
		replacement := target
		replacement.ChannelDigest = hash([]byte("other channel"))
		if ObserveTransition(path, &old, &replacement, false, resume) == nil ||
			ObserveTransition(path, &old, &target, true, resume) == nil {
			t.Fatal("resumed a different signed transition")
		}
		latest.Revoked[hash([]byte("api1.1.0"))] = true
		if err := Observe(path, old.Version, &latest); err != nil {
			t.Fatal(err)
		}
		if ObserveTransition(path, &old, &target, false, resume) == nil {
			t.Fatal("resume ignored a newly withdrawn image")
		}
	})
	source, next, prior := makeRelease("1.1.0"), makeRelease("1.2.0"), makeRelease("1.0.0")
	next.Revoked[source.Digest] = true
	next.Revoked[hash([]byte("api1.1.0"))] = true
	source.installedOnly = true
	source.RendererSHA256 = hash([]byte("different installer"))
	if err := PreviewTransition(path, &source, &next, false, policy); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(filepath.Join(root, ".kaede", "state", "channel.json")); !os.IsNotExist(err) {
		t.Fatal("preview persisted the channel")
	}
	if err := ObserveTransition(path, &source, &next, false, policy); err != nil {
		t.Fatal(err)
	}
	if err := Transition(&source, &next, false); err != nil {
		t.Fatal(err)
	}
	// The saved channel floor survives an attempted upgrade and an emergency
	// rollback to a different, still trusted version.
	if err := ObserveTransition(path, &source, &prior, true, policy); err != nil {
		t.Fatal(err)
	}
	if err := Transition(&source, &prior, true); err != nil {
		t.Fatal(err)
	}
	if !source.Withdrawn(source.Revoked) {
		t.Fatal("lost saved withdrawals")
	}
	preview := makeRelease("1.3.0")
	if err := CheckDeployment(path, "", &preview, false); err != nil {
		t.Fatal(err)
	}
	if err := Observe(path, prior.Version, &next); err != nil {
		t.Fatalf("deployment preview advanced the channel floor: %v", err)
	}
	bad := makeRelease("1.1.0")
	if ObserveTransition(path, &next, &bad, true, policy) == nil || Transition(&next, &bad, true) == nil {
		t.Fatal("rollback to withdrawn version accepted")
	}
	bad = makeRelease("1.3.0")
	bad.Images["backend"] = source.Images["backend"]
	if ObserveTransition(path, &prior, &bad, false, policy) == nil || Transition(&source, &bad, false) == nil {
		t.Fatal("withdrawn image accepted under a new tag")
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
