package release

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestReleaseMetadata(t *testing.T) {
	prev := []byte("installed manifest")
	digest := hash([]byte("schema"))
	image := "ghcr.io/cookienom/kaedechat/backend@sha256:" + hash([]byte("image"))
	policy := Policy{Installer: "1.10.0"}
	m := Manifest{Format: 1, Version: "1.12.0", Source: strings.Repeat("f", 40), MinimumInstaller: "1.9.0", MinimumUpgrade: "1.2.3",
		Images: map[string]string{"backend": image, "frontend": image, "clamav": image}, SettingsSHA256: digest, MigrationSHA256: hash(prev),
		Paths: []MigrationPath{{hash(prev), hash(prev), []string{}}}, Artifacts: map[string]string{"kaede.schema.json": digest}}
	data, err := json.Marshal(m)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = decodeManifest(data, m.Version, policy); err != nil {
		t.Fatal(err)
	}
	t.Run("isolated setup migration", func(t *testing.T) {
		candidate := m
		candidate.QueueProtocol = 1
		path := MigrationPath{hash([]byte("setup")), m.MigrationSHA256, []string{"abc123"}}
		candidate.SetupRestorePaths = map[string]MigrationPath{m.Source: path}
		if err := candidate.Check(policy); err != nil {
			t.Fatal(err)
		}
		for _, bad := range []MigrationPath{
			{path.Baseline, digest, path.Revisions},
			{path.Baseline, path.Target, nil},
			{path.Baseline, path.Target, []string{"abc123", "abc123"}},
		} {
			candidate.SetupRestorePaths[m.Source] = bad
			if candidate.Check(policy) == nil {
				t.Fatal("accepted invalid setup path", bad)
			}
		}
	})
	t.Run("renderer binding", func(t *testing.T) {
		original := rendererSHA256
		defer func() { rendererSHA256 = original }()
		rendererSHA256 = hash([]byte("installed renderer"))
		candidate := m
		if candidate.Check(policy) == nil {
			t.Fatal("accepted missing renderer binding")
		}
		candidate.RendererSHA256 = hash([]byte("different renderer"))
		if candidate.Check(policy) == nil {
			t.Fatal("accepted incompatible renderer")
		}
		if err := candidate.Check(Policy{metadataOnly: true}); err != nil {
			t.Fatal("prior admission pins should be readable across renderer changes", err)
		}
		if err := candidate.Check(Policy{installedOnly: true, Installer: "1.0.0"}); err != nil {
			t.Fatal("blocked installed source", err)
		}
		candidate.RendererSHA256 = rendererSHA256
		if err := candidate.Check(policy); err != nil {
			t.Fatal(err)
		}
	})
	if _, err = decodeManifest(data, "1.11.0", policy); err == nil {
		t.Fatal("wrong release accepted")
	}
	if m.Check(Policy{Installer: "1.8.9"}) == nil {
		t.Fatal("old installer accepted")
	}
	if m.Check(Policy{Installer: policy.Installer, Revoked: map[string]bool{hash([]byte("image")): true}}) == nil {
		t.Fatal("revoked image accepted")
	}
	if m.VerifyAsset("kaede.schema.json", []byte("changed")) == nil {
		t.Fatal("changed asset accepted")
	}
	report := []byte(`{"version":1,"baseline_sha256":"` + hash(prev) + `","target_sha256":"` + hash(prev) + `","revisions":[],"mode":"online","reason":""}`)
	if err := m.UpgradePath("1.10.0", prev, report); err != nil {
		t.Fatal(err)
	}
	for _, bad := range []string{"1.2.2", "1.12.0", "1.13.0", "not-version"} {
		if m.UpgradePath(bad, prev, report) == nil {
			t.Fatal("accepted invalid upgrade path")
		}
	}
	delete(m.Images, "clamav")
	if m.Check(policy) == nil {
		t.Fatal("accepted missing scanner image")
	}
	m.Images["clamav"] = image
	m.Images["backend"] = "registry.example/backend:latest"
	if m.Check(policy) == nil {
		t.Fatal("accepted mutable image")
	}
}

func TestChannelBinding(t *testing.T) {
	digest := hash([]byte("artifact"))
	image := "ghcr.io/example/postgresql:16.15@sha256:" + hash([]byte("runtime"))
	policy := Policy{Installer: "1.0.0"}
	m := Manifest{Format: 1, Source: strings.Repeat("a", 40), Version: "1.0.0", MinimumUpgrade: "1.0.0", MinimumInstaller: "1.0.0", SettingsSHA256: digest, MigrationSHA256: digest, Images: map[string]string{"backend": image, "frontend": image, "clamav": image}, Artifacts: map[string]string{"kaede.schema.json": digest, "migrations.json": digest}}
	raw, _ := json.Marshal(m)
	channel := map[string]any{"format": 1, "version": m.Version, "source": m.Source, "manifest_sha256": hash(raw), "revoked": []string{}}
	check := func() error {
		b, _ := json.Marshal(channel)
		_, err := checkChannel(b, raw, m.Version, policy)
		return err
	}
	if err := check(); err != nil {
		t.Fatal(err)
	}
	encoded, _ := json.Marshal(channel)
	for _, revoked := range []string{hash(raw), hash(encoded), hash([]byte("runtime")), digest} {
		p := policy
		p.Revoked = map[string]bool{revoked: true}
		if _, err := checkChannel(encoded, raw, m.Version, p); err == nil {
			t.Fatal("withdrawn target accepted")
		}
		p.metadataOnly = true
		if _, err := checkChannel(encoded, raw, m.Version, p); err == nil {
			t.Fatal("withdrawn admission source accepted")
		}
		p.metadataOnly = false
		p.installedOnly = true
		source, err := checkChannel(encoded, raw, m.Version, p)
		if err != nil || !source.Withdrawn(source.Revoked) || !source.installedOnly {
			t.Fatal("missing authenticated source withdrawal", err)
		}
		if source.VerifyAsset("kaede.schema.json", []byte("artifact")) == nil {
			t.Fatal("comparison metadata authorized a payload")
		}
		if _, err := checkChannel(encoded, append(raw, ' '), m.Version, p); err == nil {
			t.Fatal("withdrawn source accepted tampered bytes")
		}
	}
	for k, v := range map[string]any{"source": strings.Repeat("b", 40), "version": "0.9.0", "manifest_sha256": hash(nil), "revoked": []string{digest}} {
		old := channel[k]
		channel[k] = v
		if check() == nil {
			t.Fatalf("accepted altered %s", k)
		}
		channel[k] = old
	}
}

func TestUpgradeAndRollbackBarriers(t *testing.T) {
	prev := Manifest{Version: "1.0.1", QueueProtocol: 1, Images: map[string]string{"backend": "old", "postgres": "stable"}, MigrationSHA256: hash(nil)}
	next := Manifest{Version: "1.0.2", QueueProtocol: 1, MinimumUpgrade: "1.0.0", Images: map[string]string{"backend": "new", "postgres": "stable"}, MigrationSHA256: hash([]byte("additive"))}
	if Transition(&prev, &next, false) == nil {
		t.Fatal("accepted missing path")
	}
	prev.Images["clamav"] = "old-scanner"
	next.Images["clamav"] = "new-scanner"
	next.Paths = []MigrationPath{{prev.MigrationSHA256, next.MigrationSHA256, []string{"new"}}}
	if Transition(&prev, &next, false) != nil || Transition(&next, &prev, true) != nil || Transition(&next, &prev, false) == nil {
		t.Fatal("wrong release direction")
	}
	next.QueueProtocol++
	if Transition(&next, &prev, true) == nil {
		t.Fatal("unsafe queue rollback")
	}
	next.QueueProtocol--
	next.Images["capacity"] = "new-reporter"
	if Transition(&prev, &next, false) == nil || TransitionWithReporterChange(&prev, &next, false) != nil || TransitionWithReporterChange(&next, &prev, true) != nil {
		t.Fatal("capacity image change did not require explicit maintenance")
	}
	next.Images["postgres"] = "different"
	if TransitionWithReporterChange(&prev, &next, false) == nil {
		t.Fatal("reporter maintenance allowed database image replacement")
	}
	if Transition(&prev, &next, false) == nil {
		t.Fatal("stateful upgrade")
	}
}
