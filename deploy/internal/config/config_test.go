package config

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"filippo.io/age"
	"github.com/CookieNom/KaedeChat/deploy/internal/catalog"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const sample = `version: 1
domain: chat.example
profile: community
federation:
  replicas:
    per_guild: 2GiB
    per_origin: 5GiB
    total: 10GiB
  remote_media:
    total: 5GiB
    retention_days: 7
  history:
    bulk_import: false # manual access only
`

func TestSchema(t *testing.T) {
	c, err := Parse([]byte(sample))
	if err != nil {
		t.Fatal(err)
	}
	if c.Settings["KAEDE_FEDERATION_REPLICA_MAX_BYTES_TOTAL"] != "10737418240" {
		t.Fatal("size conversion failed")
	}
	for _, pair := range [][2]string{{"10GiB", "1GiB"}, {"10GiB", "1234"}, {"7", "07"}, {"7", "'7'"}, {"false", "on"}, {"false", "True"}, {"false", "!!bool false"}, {"community", "&profile community"}, {"chat.example", "*profile"}, {"per_guild", "per_room"}, {"10GiB", "18446744073709551615TiB"}} {
		if _, err = Parse([]byte(strings.Replace(sample, pair[0], pair[1], 1))); err == nil {
			t.Errorf("accepted invalid %s", pair[1])
		}
	}
	for _, extra := range []string{"domain: chat.example", "---\nversion: 1", "settings:\n  KAEDE_SECRET_KEY: PRIVATE", "settings:\n  KAEDE_MEDIA_S3_ENDPOINT: https://user:PRIVATE@host", "settings:\n  1: bad", "credentials:\n  KAEDE_SECRET_KEY: ../PRIVATE", "settings:\n  <<: {KAEDE_DOMAIN: example}"} {
		if _, err = Parse([]byte(sample + extra)); err == nil || strings.Contains(err.Error(), "PRIVATE") {
			t.Errorf("unexpected error %v", err)
		}
	}
	if err = c.Set("federation.replicas.total", "12GiB"); err != nil {
		t.Fatal(err)
	}
	data, err := c.YAML()
	if err != nil || string(data) != strings.Replace(sample, "10GiB", "12GiB", 1) {
		t.Fatal("unrelated change to edited YAML")
	}
}
func TestAlertmanagerTarget(t *testing.T) {
	c, err := Parse([]byte(sample))
	if err != nil {
		t.Fatal(err)
	}
	const key = "settings.PROMETHEUS_ALERTMANAGER"
	if c.Prometheus("base") != "base" || c.Set(key, "alerts.example.org:443") == nil {
		t.Fatal("delivery enabled without monitoring")
	}
	if err = c.Set("settings.KAEDE_OBSERVABILITY_ENABLED", "true"); err != nil {
		t.Fatal(err)
	}
	for _, target := range []string{"https://alerts.example.org:443", "user@host:443", "alerts.example.org:443/token", "alerts.example.org:0", "alerts.example.org:65536", "127.0.0.1:443"} {
		if c.Set(key, target) == nil {
			t.Fatal("invalid target accepted", target)
		}
	}
	if err = c.Set(key, "alerts.example.org:443"); err != nil {
		t.Fatal(err)
	}
	rendered := c.Prometheus("base")
	if !strings.Contains(rendered, "alerts.example.org:443") || !strings.Contains(rendered, c.Domain) || !strings.Contains(rendered, "scheme: https") {
		t.Fatal(rendered)
	}
}

func legacyFixture(t *testing.T) []byte {
	t.Helper()
	data, err := os.ReadFile("../../.env.schema")
	if err != nil {
		t.Fatal(err)
	}
	return append(data, []byte("\nEXTRA='$HOME=a # PRIVATE'\nTURNSTILE_SECRET='  PRIVATE  '\n")...)
}

func TestLegacyIsolation(t *testing.T) {
	data := legacyFixture(t)
	s, err := ImportLegacy(data, "production")
	if err != nil {
		t.Fatal(err)
	}
	public, _ := s.Config.YAML()
	if bytes.Contains(public, []byte("PRIVATE")) || s.Quarantine["EXTRA"] != "$HOME=a # PRIVATE" || s.Secrets["turnstile_secret"] != "  PRIVATE  " {
		t.Fatal("literal handling or isolation failed")
	}
	if _, err = ImportLegacy(append(data, []byte("EXTRA=duplicate")...), "production"); err == nil {
		t.Fatal("duplicate accepted")
	}
	for role, key := range map[string]string{"gateway": "gateway_key", "api": "application_key", "preflight": "application_key"} {
		env, mounts, err := catalog.RoleEnvironment(role, s.Config.Settings, s.Config.Credentials)
		if err != nil {
			t.Fatal(err)
		}
		if env["KAEDE_SECRET_KEY_FILE"] != "/run/secrets/"+key {
			t.Fatal(role)
		}
		if role != "preflight" && mounts["application_key"] != "" && mounts["gateway_key"] != "" {
			t.Fatal("secret leak")
		}
		if role == "preflight" && (env["POSTGRES_PASSWORD_FILE"] == "" || env["DRAGONFLY_PASSWORD_FILE"] == "" || env["KAEDE_GATEWAY_SECRET_KEY_FILE"] == "") {
			t.Fatal("preflight missing credentials")
		}
	}
}

func TestLegacyFederationPolicy(t *testing.T) {
	data := legacyFixture(t)
	for _, assignment := range []string{
		"KAEDE_FEDERATION_HISTORY_IMPORT_ENABLED=true # PRIVATE",
		"KAEDE_FEDERATION_REPLICA_MAX_ROWS_TOTAL=500000000 # PRIVATE",
	} {
		_, err := ImportLegacy(append(data, []byte(assignment)...), "production")
		if err == nil || strings.Contains(err.Error(), "PRIVATE") {
			t.Fatalf("expected a redacted error for a non-literal %s", strings.SplitN(assignment, "=", 2)[0])
		}
	}
	const imports = "KAEDE_FEDERATION_HISTORY_IMPORT_ENABLED"
	const rows = "KAEDE_FEDERATION_REPLICA_MAX_ROWS_TOTAL"
	t.Setenv(imports, "false")
	t.Setenv(rows, "10000")
	s, err := ImportLegacy(append(data, []byte(imports+"=YES\n"+rows+"='500000000'\n")...), "community")
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "kaede.yaml")
	if err = s.Save(path); err != nil {
		t.Fatal(err)
	}
	s, err = Open(path)
	if err != nil {
		t.Fatal(err)
	}
	if s.Secrets["turnstile_secret"] != "  PRIVATE  " || s.Quarantine["EXTRA"] != "$HOME=a # PRIVATE" {
		t.Fatal("legacy values changed during save")
	}
	for _, role := range []string{"api", "worker"} {
		env, _, err := catalog.RoleEnvironment(role, s.Config.Settings, s.Config.Credentials)
		if err != nil {
			t.Fatal(err)
		}
		_, capped := env["KAEDE_FEDERATION_REPLICA_MAX_BYTES_TOTAL"]
		_, leaked := env["EXTRA"]
		if env[imports] != "true" || env[rows] != "500000000" || capped || leaked {
			t.Fatalf("%s did not preserve imported federation policy and isolation", role)
		}
	}
}

func TestSnapshot(t *testing.T) {
	path := filepath.Join(t.TempDir(), "kaede.yaml")
	s, err := New("community", "chat.example")
	if err != nil {
		t.Fatal(err)
	}
	if err = s.Save(path); err != nil {
		t.Fatal(err)
	}
	for _, ref := range []string{"application_key", "gateway_key"} {
		raw, err := base64.RawURLEncoding.DecodeString(s.Secrets[ref])
		if err != nil || len(raw) != 32 {
			t.Fatal("invalid generated application key")
		}
	}
	if s.Secrets["application_key"] == s.Secrets["gateway_key"] {
		t.Fatal("shared application and gateway keys")
	}
	first := s.Revision
	if err = s.Save(path); err != nil || first != s.Revision {
		t.Fatal("no-op changed revision", err)
	}
	other, _ := New("community", "chat.example")
	if other.Save(path) == nil {
		t.Fatal("overwrote existing install")
	}
	current, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	if err = current.SetSecret("TURNSTILE_SECRET", "\n PRIVATE \n"); err != nil {
		t.Fatal(err)
	}
	if err = current.Save(path); err != nil {
		t.Fatal(err)
	}
	if s.Save(path) == nil {
		t.Fatal("accepted stale editor")
	}
	current, err = Open(path)
	if err != nil || current.Secrets["turnstile_secret"] != "\n PRIVATE \n" || current.Secrets["application_key"] != s.Secrets["application_key"] {
		t.Fatal("credential change not isolated", err)
	}
	installed := Deployment{Profile: "community", Version: "local", Revision: first}
	if err = installed.Record(path); err != nil {
		t.Fatal(err)
	}
	checkBackup := func(saved *Snapshot) error {
		if saved.Revision != first || saved.Secrets["turnstile_secret"] != "" || saved.Secrets["application_key"] != s.Secrets["application_key"] {
			t.Fatal("captured pending credentials")
		}
		return nil
	}
	if err = WithDeployedSnapshot(path, checkBackup); err != nil {
		t.Fatal(err)
	}
	savedDraft, e := os.ReadFile(path)
	if e != nil {
		t.Fatal(e)
	}
	if err = os.WriteFile(path, []byte("partial: ["), 0600); err != nil {
		t.Fatal(err)
	}
	if err = WithDeployedSnapshot(path, checkBackup); err != nil || WithSnapshot(path, checkBackup) == nil {
		t.Fatal("backup should ignore an unfinished draft without allowing deployment", err)
	}
	if err = os.WriteFile(path, savedDraft, 0600); err != nil {
		t.Fatal(err)
	}
	installed.Phase = "application"
	if err = installed.Record(path); err != nil {
		t.Fatal(err)
	}
	if err = WithDeployedSnapshot(path, checkBackup); err != ErrRecovery {
		t.Fatal("crossed a rollout checkpoint", err)
	}
	secret := filepath.Join(filepath.Dir(path), ".kaede", "revisions", current.Revision, "secrets", "gateway_key")
	if err = os.Link(secret, path+".link"); err != nil {
		t.Fatal(err)
	}
	if _, err = Open(path); err == nil {
		t.Fatal("accepted linked secret")
	}
	if err = os.Remove(secret); err != nil {
		t.Fatal(err)
	}
	if _, err = Open(path); err == nil {
		t.Fatal("accepted missing secret")
	}
}

func TestRecoverStagedCredentials(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "kaede.yaml")
	state := filepath.Join(dir, ".kaede", "state")
	s, err := New("community", "chat.example")
	if err != nil {
		t.Fatal(err)
	}
	if err = s.Save(path); err != nil {
		t.Fatal(err)
	}
	old := s.Revision
	installed := Deployment{Profile: "community", Version: "local", Revision: old}
	if err = installed.Record(path); err != nil {
		t.Fatal(err)
	}
	if err = s.SetSecret("TURNSTILE_SECRET", "new secret"); err != nil {
		t.Fatal(err)
	}
	if err = s.Save(path); err != nil {
		t.Fatal(err)
	}
	// Simulate interruption after the working copy was published.
	if err = atomic(filepath.Join(state, "current"), []byte(old)); err != nil {
		t.Fatal(err)
	}
	if err = atomic(filepath.Join(state, "pending"), []byte(s.Revision)); err != nil {
		t.Fatal(err)
	}
	checkPending := func() {
		t.Helper()
		for name, want := range map[string]string{"current": old, "pending": s.Revision} {
			if got, err := private(filepath.Join(state, name)); err != nil || string(got) != want {
				t.Errorf("interrupted edit changed %s before validation: %v", name, err)
			}
		}
	}
	if err = WithDeployedSnapshot(path, func(saved *Snapshot) error {
		if saved.Revision != old || saved.Secrets["turnstile_secret"] != "" {
			t.Fatal("backup included the pending credential")
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	checkPending()
	secret := filepath.Join(dir, ".kaede", "revisions", s.Revision, "secrets", "turnstile_secret")
	if err = os.Rename(secret, secret+".missing"); err != nil {
		t.Fatal(err)
	}
	if _, err = Open(path); err == nil {
		t.Fatal("published an incomplete credential set")
	}
	checkPending()
	if err = os.Rename(secret+".missing", secret); err != nil {
		t.Fatal(err)
	}
	restored, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	if restored.Revision != s.Revision || restored.Secrets["turnstile_secret"] != "new secret" {
		t.Fatal("inconsistent revision")
	}
}

func TestBackupRecipient(t *testing.T) {
	id, err := age.GenerateX25519Identity()
	if err != nil {
		t.Fatal(err)
	}
	c, err := Parse([]byte(sample))
	if err != nil {
		t.Fatal(err)
	}
	if err = c.Set("backup.minimum_free", "5GiB"); err != nil || c.BackupMinimumFree != 5<<30 {
		t.Fatal("invalid backup space requirement", err)
	}
	if err = c.Set("backup.recipient", id.String()); err == nil || strings.Contains(err.Error(), id.String()) {
		t.Fatal("accepted or exposed private backup identity")
	}
	if err = c.Set("backup.recipient", id.Recipient().String()); err != nil || c.BackupRecipient != id.Recipient().String() {
		t.Fatal("unable to save public backup recipient")
	}
}

func TestRetargetRestore(t *testing.T) {
	s, err := New("community", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	if err = s.Config.Set("network.public_tls", "true"); err != nil {
		t.Fatal(err)
	}
	if err = s.Retarget("production", "cluster-id", "kaede"); err != nil {
		t.Fatal(err)
	}
	if s.Config.PublicTLS || s.Config.ClusterUID != "cluster-id" || s.Config.Domain != "chat.example.org" {
		t.Fatal("retarget did not preserve domain and replace the network")
	}
	before, err := s.Copy()
	if err != nil {
		t.Fatal(err)
	}
	if err = s.RefreshBundledCredentials(); err != nil {
		t.Fatal(err)
	}
	for _, k := range strings.Fields("POSTGRES_PASSWORD DRAGONFLY_PASSWORD GARAGE_RPC_SECRET GARAGE_ADMIN_TOKEN KAEDE_MEDIA_S3_ACCESS_KEY KAEDE_MEDIA_S3_SECRET_KEY") {
		if credential(s, k) == "" || credential(s, k) == credential(before, k) {
			t.Fatal("did not replace", k)
		}
	}
	if credential(s, "KAEDE_DATABASE_URL") != "postgresql+asyncpg://kaede:"+credential(s, "POSTGRES_PASSWORD")+"@postgres:5432/kaede" || credential(s, "KAEDE_DRAGONFLY_URL") != "redis://:"+credential(s, "DRAGONFLY_PASSWORD")+"@dragonfly:6379/0" {
		t.Fatal("stale service URLs")
	}
	for _, k := range strings.Fields("KAEDE_SECRET_KEY KAEDE_SAFETY_EVIDENCE_KEY KAEDE_GATEWAY_SECRET_KEY") {
		if credential(s, k) != credential(before, k) {
			t.Fatal("changed durable credential", k)
		}
	}
	if err = s.Retarget("community", "", ""); err != nil {
		t.Fatal(err)
	}
	if s.Config.ClusterUID != "" || s.Config.Settings["KAEDE_NAMESPACE"] != "" {
		t.Fatal("cluster pin survived restore to compose")
	}
	s.Revision = "saved"
	if s.RefreshBundledCredentials() == nil {
		t.Fatal("rotated installed service credentials")
	}
	if err = s.Retarget("production", "other", "kaede"); err == nil {
		t.Fatal("retargeted saved installation")
	}
}

func TestInstallationRetry(t *testing.T) {
	target := Deployment{Profile: "production", Version: "1.2.3", Digest: "inventory", Revision: "revision", Project: "cluster"}
	for _, phase := range []string{"kubernetes", "application", "isolated-restore", "isolated-verified", "cutover", "unknown"} {
		pending := target
		pending.Phase = phase
		if (pending.CheckInstall(target) == nil) != (phase == "kubernetes") {
			t.Fatalf("wrong retry policy for %s", phase)
		}
	}
	changed := target
	changed.Version = "1.2.4"
	if target.CheckInstall(changed) == nil {
		t.Fatal("version change via ordinary install")
	}
	target.Profile = "community"
	pending := target
	pending.Phase = "storage-init"
	if err := pending.CheckInstall(target); err != nil {
		t.Fatal(err)
	}
}

func TestCommunityBudgetsOnlyOnNewInstall(t *testing.T) {
	s, err := New("community", "chat.example")
	if err != nil {
		t.Fatal(err)
	}
	want, err := Parse([]byte(sample))
	if err != nil {
		t.Fatal(err)
	}
	for key, value := range want.Settings {
		if strings.HasPrefix(key, "KAEDE_FEDERATION_") || strings.HasPrefix(key, "KAEDE_MEDIA_REMOTE_CACHE_") {
			if s.Config.Settings[key] != value {
				t.Errorf("unexpected default for %s", key)
			}
		}
	}
	legacy, err := ImportLegacy([]byte("KAEDE_DOMAIN=chat.example\nKAEDE_FEDERATION_REPLICA_MAX_BYTES_PER_GUILD=8589934592\n"), "community")
	if err != nil {
		t.Fatal(err)
	}
	if legacy.Config.Settings["KAEDE_FEDERATION_REPLICA_MAX_BYTES_PER_GUILD"] != "8589934592" || legacy.Config.Settings["KAEDE_FEDERATION_REPLICA_MAX_BYTES_TOTAL"] != "" || legacy.Config.Settings["KAEDE_MEDIA_REMOTE_CACHE_BYTES"] != "" {
		t.Fatal("legacy budgets were changed")
	}
}

func TestScannerPlacementDefaults(t *testing.T) {
	s, err := New("production", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	next, err := s.Copy()
	if err != nil {
		t.Fatal(err)
	}
	if err = next.SetScanner("photodna", "embedded", 1); err != nil {
		t.Fatal(err)
	}
	if err = next.SetScanner("clamav", "", 1); err != nil {
		t.Fatal(err)
	}
	if err = CompatibleSettings(s, next); err != nil {
		t.Fatal("explicit scanner defaults required maintenance", err)
	}
	if err = next.SetScanner("clamav", "", 2); err != nil {
		t.Fatal(err)
	}
	if CompatibleSettings(s, next) == nil {
		t.Fatal("accepted a replica change")
	}
	next.Config.Scanners["clamav"] = Scanner{Replicas: 1}
	next.Config.Scanners["photodna"] = Scanner{Mode: "dedicated", Replicas: 1}
	if CompatibleSettings(s, next) == nil {
		t.Fatal("accepted a dedicated scanner as an embedded default")
	}
}

func TestCombinedWorkerResources(t *testing.T) {
	const valid = `version: 1
domain: chat.example
profile: production
combined_worker:
  resources:
    requests: {cpu_millis: 500, memory_mib: 1024, scratch_mib: 2048}
    limits: {cpu_millis: 2000, memory_mib: 4096, scratch_mib: 8192}
`
	c, err := Parse([]byte(valid))
	if err != nil {
		t.Fatal(err)
	}
	if err = c.SetFields(map[string]string{"combined_worker.replicas": "3"}); err != nil || c.CombinedWorker.Resources.Requests.ScratchMiB != 2048 {
		t.Fatal("resize lost request", err)
	}
	for before, after := range map[string]string{"production": "community", "500": "0", "1024": "4097", "2048": "8193", "2000": "499", "8192": "2147483648", "scratch_mib": "scratch_mb", "4096": "4Gi"} {
		if _, err := Parse([]byte(strings.Replace(valid, before, after, 1))); err == nil {
			t.Errorf("accepted %s in place of %s", after, before)
		}
	}
}

func TestWorkerPlacement(t *testing.T) {
	const valid = `version: 1
domain: chat.example
profile: production
combined_worker:
  placement:
    node_selector:
      - {key: kubernetes.io/os, value: linux}
      - {key: pool, value: video}
    tolerations:
      - {key: dedicated, value: "", effect: NoSchedule}
`
	c, err := Parse([]byte(valid))
	if err != nil {
		t.Fatal(err)
	}
	if err = c.SetFields(map[string]string{"combined_worker.concurrency": "2"}); err != nil || c.CombinedWorker.Placement.NodeSelector["pool"] != "video" {
		t.Fatal("lost placement during resize", err)
	}
	for before, after := range map[string]string{"production": "community", "kubernetes.io/os": "pool", "pool": "bad..domain/pool", "linux": "true", "dedicated": "*", "NoSchedule": "Never", "value: \"\"": "operator: Exists", "video": "video, effect: NoSchedule"} {
		if _, err := Parse([]byte(strings.Replace(valid, before, after, 1))); err == nil {
			t.Errorf("accepted %s in place of %s", after, before)
		}
	}
}

func TestInterruptedJournalCleanup(t *testing.T) {
	path := filepath.Join(t.TempDir(), "kaede.yaml")
	s, err := New("community", "journal.example.org")
	if err != nil {
		t.Fatal(err)
	}
	if err := s.Save(path); err != nil {
		t.Fatal(err)
	}
	before := Deployment{Profile: "community", Version: "1.0.0", Revision: s.Revision, Project: "test"}
	pending := before
	pending.Version, pending.Phase = "1.0.1", "application"
	backup := func() error { return WithDeployedSnapshot(path, func(*Snapshot) error { return nil }) }
	if err := before.Record(path); err != nil {
		t.Fatal(err)
	}
	for _, version := range []string{"1.0.0", "1.0.1"} {
		// A recovered rollout may be retried with the exact same target.
		if err := pending.Record(path); err != nil {
			t.Fatal(err)
		}
		if !errors.Is(backup(), ErrRecovery) {
			t.Fatal("unfinished switch did not block backup")
		}
		raw, err := private(stateFile(path, true))
		if err != nil {
			t.Fatal(err)
		}
		final := before
		final.Version = version
		if err := final.Record(path); err != nil {
			t.Fatal(err)
		}
		// Model a crash after publishing deployed.json but before unlink.
		if err := atomic(stateFile(path, true), raw); err != nil {
			t.Fatal(err)
		}
		if err := backup(); err != nil {
			t.Fatalf("completed switch still blocked: %v", err)
		}
		if got, err := ReadDeployment(path, false); err != nil || got == nil || *got != final {
			t.Fatal("lost installed release", err)
		}
		changed := bytes.Replace(raw, []byte(`"application"`), []byte(`"maintenance"`), 1)
		if err := atomic(stateFile(path, true), changed); err != nil {
			t.Fatal(err)
		}
		if !errors.Is(backup(), ErrRecovery) {
			t.Fatal("completion covered an altered checkpoint")
		}
	}
	legacy, err := json.Marshal(pending)
	if err != nil {
		t.Fatal(err)
	}
	if err := atomic(stateFile(path, true), legacy); err != nil {
		t.Fatal(err)
	}
	if !errors.Is(backup(), ErrRecovery) {
		t.Fatal("legacy checkpoint treated as completed")
	}
}

func TestBackupRestartRequiresSameInstallation(t *testing.T) {
	path := filepath.Join(t.TempDir(), "kaede.yaml")
	s, err := New("production", "restart.example.org")
	if err != nil {
		t.Fatal(err)
	}
	if err = s.Save(path); err != nil {
		t.Fatal(err)
	}
	d := Deployment{Profile: "production", Version: "1.0.0", Revision: s.Revision, Project: "uid/ns"}
	if err := d.Record(path); err != nil {
		t.Fatal(err)
	}
	data := json.RawMessage(`{"owner":"original"}`)
	if err := WithDeployedSnapshot(path, func(*Snapshot) error {
		if err := BeginBackupRestart(path, d.Project, data); err != nil {
			return err
		}
		if BeginBackupRestart(path, d.Project, json.RawMessage(`{}`)) != ErrRecovery {
			t.Fatal("replaced pending operation")
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	unexpected := func(json.RawMessage) error { t.Fatal("resumed unrelated operation"); return nil }
	if WithBackupRestart(path, "uid/other", unexpected) == nil {
		t.Fatal("wrong namespace")
	}
	failed := errors.New("readiness failed")
	if err := WithBackupRestart(path, d.Project, func(json.RawMessage) error { return failed }); !errors.Is(err, failed) {
		t.Fatal(err)
	}
	if err := WithBackupRestart(path, d.Project, func(raw json.RawMessage) error {
		if !bytes.Equal(raw, data) {
			t.Fatal("lost restart state")
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if WithBackupRestart(path, d.Project, unexpected) == nil {
		t.Fatal("replayed backup")
	}
	d.Phase = "settings"
	if err := d.Record(path); err != nil {
		t.Fatal(err)
	}
	if WithBackupRestart(path, d.Project, unexpected) == nil || FinishBackupRestart(path) == nil {
		t.Fatal("consumed settings checkpoint")
	}
}

func TestRetargetExternalBroker(t *testing.T) {
	for _, profile := range []string{"community", "production"} {
		s, err := New("production", "chat.example.org")
		if err != nil {
			t.Fatal(err)
		}
		old := credential(s, "DRAGONFLY_PASSWORD")
		if err = s.SetSecret("KAEDE_DRAGONFLY_URL", "rediss://:"+old+"@broker.example.org:6379/0"); err != nil {
			t.Fatal(err)
		}
		ns := ""
		if profile == "production" {
			ns = "restore"
		}
		if err = s.Retarget(profile, "", ns); err != nil {
			t.Fatal(err)
		}
		pw := credential(s, "DRAGONFLY_PASSWORD")
		if pw == "" || pw == old || credential(s, "KAEDE_DRAGONFLY_URL") != "redis://:"+pw+"@dragonfly:6379/0" {
			t.Fatal("restore retained external broker credentials")
		}
		if err = s.Retarget(profile, "", ns); err != nil || credential(s, "DRAGONFLY_PASSWORD") != pw {
			t.Fatal("retarget rotated bundled credentials", err)
		}
	}
}
