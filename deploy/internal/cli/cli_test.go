//go:build unix

package cli

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/spf13/cobra"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func TestSettingsImportRequiresNewInstanceAcknowledgement(t *testing.T) {
	root := t.TempDir()
	path, source := filepath.Join(root, "kaede.yaml"), filepath.Join(root, "legacy.env")
	if err := os.WriteFile(source, []byte("KAEDE_DOMAIN=chat.example.org\n"), 0600); err != nil {
		t.Fatal(err)
	}
	args := []string{"--config", path, "config", "import", source, "--profile", "community"}
	var out bytes.Buffer
	if Run(append(args, "--yes"), &out, &out) == 0 || !strings.Contains(out.String(), "--settings-only") {
		t.Fatal("generic confirmation allowed an accidental new instance")
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatal("unacknowledged import saved configuration")
	}
	for _, flags := range [][]string{{"--dry-run"}, {"--settings-only", "--yes"}} {
		out.Reset()
		if Run(append(args, flags...), &out, &out) != 0 {
			t.Fatal(out.String())
		}
	}
	if _, err := config.Open(path); err != nil {
		t.Fatal(err)
	}
}

func TestOfflineConfiguration(t *testing.T) {
	root := t.TempDir()
	path := filepath.Join(root, "kaede.yaml")
	run := func(code int, args ...string) {
		t.Helper()
		var out, stderr bytes.Buffer
		got := Run(append([]string{"--config", path, "--output", "json", "--non-interactive"}, args...), &out, &stderr)
		if got != code || !json.Valid(out.Bytes()) || stderr.Len() != 0 || strings.Contains(out.String(), "private-marker") {
			t.Fatalf("status %d, expected %d, malformed or unsafe result", got, code)
		}
	}
	read := func(p string) string {
		t.Helper()
		data, err := os.ReadFile(p)
		if err != nil {
			t.Fatal(err)
		}
		return string(data)
	}
	run(2, "init", "--domain", "chat.example.org")
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatal("unconfirmed setup touched the configuration")
	}
	run(0, "init", "--domain", "chat.example.org", "--yes")
	state := filepath.Join(root, ".kaede", "state", "current")
	original := read(state)
	key := func() string {
		return read(filepath.Join(root, ".kaede", "revisions", read(state), "secrets", "application_key"))
	}
	firstKey := key()
	run(2, "init", "--domain", "another.example.org", "--yes")
	run(2, "config", "set", "settings.KAEDE_SECRET_KEY", "private-marker", "--yes")
	if original != read(state) {
		t.Fatal("rejected writes changed the saved revision")
	}
	run(0, "config", "set", "federation.replicas.total", "1TiB", "--yes")
	if original == read(state) || key() != firstKey {
		t.Fatal("budget change must advance revision while preserving credentials")
	}
	run(0, "config", "validate")
	changed := read(state)
	run(2, "config", "discard", "--yes")
	installed := config.Deployment{Revision: original, Version: "1.0.0", Profile: "community", Project: "test"}
	if err := installed.Record(path); err != nil {
		t.Fatal(err)
	}
	run(0, "config", "discard", "--dry-run")
	run(2, "config", "discard")
	if read(state) != changed {
		t.Fatal("discard preview changed settings")
	}
	run(0, "config", "discard", "--yes")
	run(0, "config", "validate")
	if read(state) != original || key() != firstKey {
		t.Fatal("deployed revision not restored")
	}
	if _, err := config.SavedRevision(path, changed); err != nil {
		t.Fatal("lost pending revision", err)
	}
	run(2, "config", "set", "network.public_tls", "true", "--yes")
	run(2, "secrets", "rotate", "KAEDE_GATEWAY_SECRET_KEY", "--maintenance", "--yes")
	run(2, "secrets", "rotate", "KAEDE_PROXY_SECRET", "--dry-run")
	if read(state) != original {
		t.Fatal("unsupported edits replaced the deployed revision")
	}
	edit := func(data string) {
		t.Helper()
		if err := os.WriteFile(path, []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
		s, err := config.Open(path)
		if err != nil || !s.Modified() {
			t.Fatal("manual change not detected", err)
		}
	}
	saved := read(path)
	edit(saved + "combined_worker:\n    replicas: 3\n")
	draft, err := config.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	_, previous, err := (&options{path: path}).previousSettings(&targetFlags{version: installed.Version}, draft)
	if err != nil || previous == nil || previous.Config.CombinedWorker.Replicas != 1 {
		t.Fatal("preview ignored manual edits", err)
	}
	run(0, "config", "save", "--dry-run")
	run(2, "config", "save")
	if read(state) != original {
		t.Fatal("unconfirmed file edit was saved")
	}
	run(0, "config", "save", "--yes")
	updated := read(state)
	s, err := config.SavedRevision(path, updated)
	if err != nil || s.Config.CombinedWorker.Replicas != 3 || updated == original || key() != firstKey {
		t.Fatal("manual resize was not preserved", err)
	}
	edit(read(path) + "\n")
	run(0, "config", "save", "--yes")
	if read(state) != updated {
		t.Fatal("formatting alone created another revision")
	}
	if err := config.WithSnapshot(path, func(*config.Snapshot) error { return nil }); err != nil {
		t.Fatal("saved file still blocks deployment", err)
	}
	run(0, "config", "discard", "--yes")
	installed.Phase = "online-migration"
	if err := installed.Record(path); err != nil {
		t.Fatal(err)
	}
	run(6, "config", "discard", "--yes")
	edit(saved + "combined_worker:\n    replicas: 2\n")
	run(6, "config", "save", "--yes")
	if read(state) != original {
		t.Fatal("manual save bypassed pending operation")
	}
	if !json.Valid([]byte(read(filepath.Join(root, "kaede.schema.json")))) {
		t.Fatal("invalid editor schema")
	}
}

func TestLocalPlanDoesNotStageOrDisclose(t *testing.T) {
	root := t.TempDir()
	images := map[string]string{}
	for _, k := range strings.Fields("backend frontend postgres caddy garage dragonfly clamav meilisearch nginx livekit grafana prometheus loki") {
		images[k] = k + ":developer-build"
	}
	data, _ := json.Marshal(images)
	file := filepath.Join(root, "images.json")
	if err := os.WriteFile(file, data, 0600); err != nil {
		t.Fatal(err)
	}
	for _, profile := range []string{"community", "production"} {
		t.Run(profile, func(t *testing.T) {
			dir := t.TempDir()
			path := filepath.Join(dir, "kaede.yaml")
			var out bytes.Buffer
			if Run([]string{"--config", path, "init", "--profile", profile, "--domain", "test.example.org", "--yes"}, &out, &out) != 0 {
				t.Fatal(out.String())
			}
			out.Reset()
			args := []string{"--config", path, "plan", "--output", "json", "--local-images", file}
			if profile == "production" {
				args = append(args, "--namespace", "example")
			}
			if Run(args, &out, &out) != 0 {
				t.Fatal(out.String())
			}
			var result overview
			if json.Unmarshal(out.Bytes(), &result) != nil || result.Verified || result.Live || len(result.Services) < 6 {
				t.Fatal("incorrect offline plan")
			}
			if len(result.Workers) != 1 || result.Workers[0].Name != "worker" || result.Workers[0].Replicas != 1 {
				t.Fatal(result.Workers)
			}
			db := result.Database
			if db == nil || profile == "production" && (db.WebTotal != 33 || db.WithSurge != 62) || profile == "community" && (db.WebTotal != 45 || db.WithSurge != 45) {
				t.Fatal("unexpected web pool estimate", db)
			}
			worker := result.Workers[0]
			if len(worker.Credentials) == 0 {
				t.Fatal("missing worker credential references")
			}
			if profile == "production" && (worker.Processes != 2 || worker.Requests["cpu"] != "500m" || worker.Limits["memory"] != "4Gi") || profile == "community" && (worker.Processes != 1 || worker.Requests != nil) {
				t.Fatal(worker)
			}
			if (profile == "production") != strings.Contains(result.Warning, "point-in-time recovery") {
				t.Fatal("incorrect database recovery warning")
			}
			if (profile == "production") != strings.Contains(result.Warning, "host edge route") {
				t.Fatal("incorrect missing edge warning")
			}
			if _, err := os.Stat(filepath.Join(dir, ".kaede", "state", "project")); !os.IsNotExist(err) {
				t.Fatal("plan changed project state")
			}
			if strings.Contains(out.String(), "SECRET") || strings.Contains(out.String(), "developer-build") {
				t.Fatal("raw configuration in plan")
			}
		})
	}
}

func TestOfflineRootRecoveryReceipt(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "kaede.yaml")
	id := filepath.Join(dir, "recovery.key")
	archive := filepath.Join(dir, "root.age")
	run := func(args ...string) map[string]any {
		t.Helper()
		var out, stderr bytes.Buffer
		var result map[string]any
		if Run(append([]string{"--config", path, "--non-interactive", "--output", "json"}, args...), &out, &stderr) != 0 || stderr.Len() != 0 || json.Unmarshal(out.Bytes(), &result) != nil {
			t.Fatalf("unexpected result for %s %s", args[0], args[1])
		}
		return result
	}
	run("init", "--domain", "chat.example.org", "--yes")
	recipient := run("backup", "keygen", id, "--yes")["recipient"].(string)
	run("config", "set", "backup.recipient", recipient, "--yes")
	receipt := run("secrets", "export-root", "--destination", archive, "--yes")
	preview := run("secrets", "recover-root", archive, "--identity", id, "--sha256", receipt["sha256"].(string), "--dry-run")
	if preview["verified"] != true || preview["restored"] != false || len(preview["missing_before"].([]any)) != 0 {
		t.Fatal("offline verification should not change the installation")
	}
}

func TestRecoveryExitCodes(t *testing.T) {
	path := filepath.Join(t.TempDir(), "kaede.yaml")
	s, err := config.New("community", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	if err = s.Save(path); err != nil {
		t.Fatal(err)
	}
	cause := errors.New("interruption")
	if exitCode("upgrade", path, config.Restored(cause, nil)) != 5 || exitCode("upgrade", path, config.Restored(cause, cause)) != 6 {
		t.Fatal("restoration must include the durable record")
	}
	for phase, code := range map[string]int{"isolated-verified": 2, "cutover": 6} {
		d := config.Deployment{Phase: phase, Version: "1.0.0", Revision: s.Revision, Profile: "community"}
		if err = d.Record(path); err != nil {
			t.Fatal(err)
		}
		if got := exitCode("cutover", path, cause); got != code {
			t.Fatalf("%s got %d", phase, got)
		}
	}
	for phase, code := range map[string]int{"preflight": 3, "storage": 4, "online-migration": 6, "maintenance": 6} {
		d := config.Deployment{Phase: phase, Version: "1.0.0", Revision: s.Revision, Profile: "community"}
		if err = d.Record(path); err != nil {
			t.Fatal(err)
		}
		if got := exitCode("deploy", path, cause); got != code {
			t.Fatalf("%s got %d", phase, got)
		}
	}
}

func TestInstalledFolderRevisionSurvivesMappingChange(t *testing.T) {
	root := t.TempDir()
	path := filepath.Join(root, "kaede.yaml")
	s, err := config.New("production", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	if err = s.Save(path); err != nil {
		t.Fatal(err)
	}
	mapping := filepath.Join(root, "roles.json")
	write := func(revision string) {
		data := `{"version":1,"cluster_uid":"uid","namespace":"chat","auth":"auth","project_id":"sample","environment":"prod","folder":"/kaede","operator_namespace":"operator","operator_name":"controller","operator_version":"0.11.0","revisions":{"api":"` + revision + `"}}`
		if err := os.WriteFile(mapping, []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
	}
	write("previous")
	o := options{path: path}
	f := targetFlags{cluster: "target", infisical: mapping, version: "1.0.0"}
	if _, _, err = o.previousSettings(&f, s); err != nil {
		t.Fatal(err)
	}
	d := config.Deployment{Infisical: f.mapping, Profile: "production", Revision: s.Revision, Version: f.version}
	if err = d.Record(path); err != nil {
		t.Fatal(err)
	}
	write("replacement")
	before, old, err := o.previousSettings(&f, s)
	if err != nil || old == nil || before.Infisical != d.Infisical || !strings.Contains(f.mapping, "replacement") || !strings.Contains(before.Infisical, "previous") {
		t.Fatal("lost independent folder revisions", err)
	}
	f.infisical = ""
	if _, _, err = o.previousSettings(&f, s); err == nil {
		t.Fatal("accidental handover")
	}
	f.nativeSecrets = true
	if _, old, err = o.previousSettings(&f, s); err != nil || old == nil || f.mapping != "" {
		t.Fatal("explicit native handover unavailable", err)
	}
}

func TestUserTimerLogoutWarning(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("PATH", dir)
	for _, tc := range []struct {
		response     string
		enable, warn bool
	}{{"exit 1", true, true}, {"echo no", true, true}, {"echo yes", true, false}, {"echo no", false, false}} {
		if err := os.WriteFile(filepath.Join(dir, "loginctl"), []byte("#!/bin/sh\n"+tc.response+"\n"), 0700); err != nil {
			t.Fatal(err)
		}
		cmd := &cobra.Command{}
		cmd.SetContext(context.Background())
		var out bytes.Buffer
		cmd.SetOut(&out)
		if err := (&options{output: "json"}).timerOutput(cmd, map[string]any{"timer": "test.timer"}, tc.enable); err != nil {
			t.Fatal(err)
		}
		if !json.Valid(out.Bytes()) || strings.Contains(out.String(), "loginctl enable-linger") != tc.warn {
			t.Fatal(out.String())
		}
	}
}

func TestRecoveryManifest(t *testing.T) {
	file := filepath.Join(t.TempDir(), "images.json")
	pin := "registry.example.org/pg@sha256:" + strings.Repeat("a", 64)
	render := func(stamp, image string) (int, string) {
		t.Helper()
		data, _ := json.Marshal(map[string]string{"backend": "fixture", "frontend": "fixture", "cnpg-postgres": image})
		if err := os.WriteFile(file, data, 0600); err != nil {
			t.Fatal(err)
		}
		var out, stderr bytes.Buffer
		code := Run([]string{"backup", "plan-pitr", "--local-images", file, "--target-time", stamp, "--storage-class", "ssd", "--size", "10Gi", "--namespace", "db-rehearsal", "--object-store", "readonly", "--output", "json"}, &out, &stderr)
		return code, out.String()
	}
	stamp := "2025-04-01T06:00:00.123456+06:00"
	code, raw := render(stamp, pin)
	var plan struct {
		Metadata struct{ Name, Namespace string }
		Spec     struct {
			Plugins   []any
			ImageName string
			Bootstrap struct {
				Recovery struct{ RecoveryTarget struct{ TargetTime string } }
			}
			ExternalClusters []struct {
				Plugin struct{ Parameters map[string]string }
			}
		}
	}
	if code != 0 || json.Unmarshal([]byte(raw), &plan) != nil || plan.Metadata.Name != "kaede-recovery" || plan.Metadata.Namespace != "db-rehearsal" || plan.Spec.ImageName != pin || len(plan.Spec.Plugins) > 0 || len(plan.Spec.ExternalClusters) != 1 || plan.Spec.Bootstrap.Recovery.RecoveryTarget.TargetTime != "2025-04-01 00:00:00.123456+00" {
		t.Fatal("invalid recovery plan", raw)
	}
	params := plan.Spec.ExternalClusters[0].Plugin.Parameters
	if params["barmanObjectName"] != "readonly" || params["serverName"] != "kaede-pg" {
		t.Fatal(params)
	}
	for _, bad := range []string{
		"", "2025-04-01T06:00:00", "2025-04-01T06:00:00.1234567Z", "9999-01-01T00:00:00Z",
		"2025-04-01T06:00:00.1234560009Z", "2025-04-01T06:00:00,5Z",
		"2025-04-01T06:00:00+01:60", "2025-04-01T06:00:00+24:00",
	} {
		if code, _ := render(bad, pin); code == 0 {
			t.Fatal("unsafe target", bad)
		}
	}
	if code, _ := render(stamp, "pg:latest"); code == 0 {
		t.Fatal("accepted mutable database image")
	}
}

func TestOwnerHint(t *testing.T) {
	var out bytes.Buffer
	cmd := &cobra.Command{}
	cmd.SetOut(&out)
	path := "--kubeconfig=/a'b $(echo unexpected)"
	ownerHint(cmd, "kubectl", path, "exec", "deployment/api", "--")
	_, line, found := strings.Cut(out.String(), "\nkubectl ")
	if !found {
		t.Fatal(out.String())
	}
	run := func(user string) ([]byte, error) {
		c := exec.Command("sh", "-c", "set -- "+line+"printf '%s\\n' \"$@\"")
		c.Env = []string{"LOCAL_USERNAME=" + user}
		return c.Output()
	}
	if _, err := run(""); err == nil {
		t.Fatal("accepted missing username")
	}
	if got, err := run("my name"); err != nil || string(got) != path+"\nexec\ndeployment/api\n--\nkaede\nadmin-grant\n--role\nowner\n--\nmy name\n" {
		t.Fatalf("%q %v", got, err)
	}
}
