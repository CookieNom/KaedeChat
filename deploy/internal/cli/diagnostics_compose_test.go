//go:build unix

package cli

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func TestDiagnosticsUseDeployedSettings(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("PATH", dir)
	const docker = `#!/bin/sh
echo PRIVATE >&2
case "$*" in
  *"exec -T api kaede replica-usage")
    echo '{"replicas":{"affected_guilds":[{"paused":true}]},"remote_media":{"over_limit":false},"capacity":{"enabled":true,"resources":{"postgres":{"state":"normal"},"wal":{"state":"stale"}},"provider_capacity":"unknown"}}' ;;
  *"exec -T api kaede search-status")
    echo '{"ready":false,"status":"missing"}'; exit 1 ;;
  *"exec -T api python -c "*) exit 0 ;;
  *"logs --no-color --no-log-prefix --timestamps --tail 7 worker")
    echo '2026-12-23T10:01:02Z {"event":"request_completed","status_code":200,"url":"PRIVATE"}' ;;
  *) exit 2 ;;
esac
`
	if err := os.WriteFile(filepath.Join(dir, "docker"), []byte(docker), 0700); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(dir, "kaede.yaml")
	s, err := config.New("community", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	if err = s.SetSecret("KAEDE_SEARCH_MASTER_KEY", strings.Repeat("s", 32)); err != nil {
		t.Fatal(err)
	}
	if err = s.Config.Set("settings.KAEDE_SEARCH_ENABLED", "true"); err != nil {
		t.Fatal(err)
	}
	if err = s.Save(path); err != nil {
		t.Fatal(err)
	}
	images := map[string]string{}
	for _, name := range strings.Fields("postgres garage caddy backend frontend dragonfly clamav meilisearch nginx livekit grafana prometheus loki") {
		images[name] = name + "@sha256:" + strings.Repeat("a", 64)
	}
	p, err := compose.Prepare(s, compose.Options{ConfigPath: path, Images: images})
	if err != nil {
		t.Fatal(err)
	}
	d := config.Deployment{Project: p.Name, Revision: s.Revision, Digest: p.Digest, Profile: "community", Version: "1.0.0"}
	if err = d.Record(path); err != nil {
		t.Fatal(err)
	}
	if err = s.Config.SetPool("heavy", 2, 1); err != nil {
		t.Fatal(err)
	}
	if err = s.Config.Set("settings.KAEDE_SEARCH_ENABLED", "false"); err != nil {
		t.Fatal(err)
	}
	if err = s.Save(path); err != nil {
		t.Fatal(err)
	}

	var output bytes.Buffer
	run := func(role string) int {
		output.Reset()
		return Run([]string{"--config", path, "--output", "json", "logs", role, "--tail", "7"}, &output, &output)
	}
	if run("media") != 0 || !json.Valid(output.Bytes()) || !strings.Contains(output.String(), `"service":"worker"`) || !strings.Contains(output.String(), `"status":200`) || strings.Contains(output.String(), "PRIVATE") {
		t.Fatal("expected sanitized events from the deployed combined worker")
	}
	if run("gateway") == 0 || strings.Contains(output.String(), "PRIVATE") {
		t.Fatal("expected a sanitized process failure")
	}
	output.Reset()
	var report summary
	if Run([]string{"--config", path, "--output", "json", "doctor"}, &output, &output) != 1 ||
		json.Unmarshal(output.Bytes(), &report) != nil || report.Ready == nil || !*report.Ready ||
		!bytes.Contains(report.Checks["search-status"], []byte("missing")) || bytes.Contains(output.Bytes(), []byte("PRIVATE")) {
		t.Fatal("doctor should show search failure separately from API readiness while edits are pending")
	}
	issues := strings.Join(report.Issues, " ")
	if !strings.Contains(issues, "1 paused") || !strings.Contains(issues, "WAL") || strings.Contains(issues, "provider quota") {
		t.Fatal("doctor missed storage pressure or treated unmeasured provider space as full", issues)
	}
}
