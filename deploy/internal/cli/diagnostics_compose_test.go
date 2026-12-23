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

func TestLogTailUsesDeployedRoles(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("PATH", dir)
	const docker = `#!/bin/sh
echo PRIVATE >&2
case "$*" in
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
}
