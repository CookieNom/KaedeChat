package backup

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"testing"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
)

// Exercise real Compose service selection and readiness waits without exposing
// ports, mounting host directories or starting a database.
func TestComposeBackupRestart(t *testing.T) {
	if os.Getenv("KAEDE_REHEARSAL_COMPOSE_STOP") != "1" {
		t.Skip("requires disposable Docker services")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()
	p := project{&compose.Project{Name: fmt.Sprintf("kaede-resume-%d", time.Now().UnixNano()), File: filepath.Join(t.TempDir(), "compose.yaml")}, ctx}
	const model = `x-stub: &stub
  image: postgres:16.14-alpine
  network_mode: none
  entrypoint: ["sleep", "300"]
  init: true
services:
  api:
    <<: *stub
    healthcheck:
      test: ["CMD", "true"]
      interval: 1s
      timeout: 2s
      retries: 5
  worker: *stub
  caddy: *stub
  postgres: *stub
  dragonfly: *stub
  inactive: *stub
`
	if err := os.WriteFile(p.File, []byte(model), 0600); err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := p.Command(context.Background(), "down", "--volumes", "--timeout", "2").Run(); err != nil {
			t.Errorf("clean up %s: %v", p.Name, err)
		}
	}()
	if err := p.run("create", nil, nil, "up", "--wait", "--pull", "never"); err != nil {
		t.Fatal(err)
	}
	if err := p.run("disable", nil, nil, "stop", "inactive"); err != nil {
		t.Fatal(err)
	}
	active, err := p.running()
	if err != nil || len(active) != 5 {
		t.Fatal("unexpected initial state", active, err)
	}
	failure := errors.New("out of space")
	for _, stay := range []bool{false, true} {
		err = p.withStoppedWriters(stay, func(adapter) error { return failure })
		if err == nil || err.Error() != failure.Error() {
			t.Fatalf("unexpected capture or restart error: %v", err)
		}
		live, err := p.running()
		slices.Sort(live)
		slices.Sort(active)
		if err != nil || (!stay && !slices.Equal(active, live)) || (stay && len(live) != 2) {
			t.Fatalf("unexpected running services %v, %v", live, err)
		}
	}
	if err = p.withStoppedWriters(false, func(adapter) error { t.Fatal("ordinary backup proceeded after stopped source"); return nil }); err == nil {
		t.Fatal("accepted stopped source")
	}
}
