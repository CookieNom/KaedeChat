package backup

import (
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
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
  image: postgres:16.16-alpine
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
  worker:
    <<: *stub
    healthcheck:
      test: ["CMD", "false"]
      interval: 1s
      retries: 1
  scheduler:
    <<: *stub
    entrypoint: ["sh","-ec","test ! -f /tmp/started && touch /tmp/started && exec sleep 300"]
  limits: *stub
  tls: *stub
  caddy: *stub
  postgres: *stub
  dragonfly: *stub
  inactive: *stub
  migrate:
    <<: *stub
    profiles: ["jobs"]
  worker-pair:
    <<: *stub
    profiles: ["drill"]
    scale: 2
`
	p.YAML = []byte(model)
	if err := os.WriteFile(p.File, p.YAML, 0600); err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := p.Command(context.Background(), "--profile", "*", "down", "--volumes", "--timeout", "2").Run(); err != nil {
			t.Errorf("clean up %s: %v", p.Name, err)
		}
	}()
	if err := p.run("create", nil, nil, "up", "-d", "--pull", "never"); err != nil {
		t.Fatal(err)
	}
	if err := p.stopServices([]string{"inactive"}); err != nil {
		t.Fatal(err)
	}
	active, err := p.running()
	if err != nil || len(active) != 8 {
		t.Fatal("unexpected initial state", active, err)
	}
	p.Services = slices.Clone(active)
	// A job started with Compose up lacks the compose run one-off label.
	// Backup must not interrupt it or start it again during recovery.
	p.Services = append(p.Services, "migrate")
	if err := p.run("migration", nil, nil, "up", "-d", "--pull", "never", "migrate"); err != nil {
		t.Fatal(err)
	}
	err = p.withStoppedWriters(false, &Receipt{}, func([]string) error {
		t.Fatal("backup began shutdown with an active migration")
		return nil
	}, nil)
	if err == nil || !strings.Contains(err.Error(), "migrate") {
		t.Fatal("expected active migration refusal", err)
	}
	if err := p.stopServices([]string{"migrate"}); err != nil {
		t.Fatal(err)
	}
	root := t.TempDir()
	file := filepath.Join(root, "kaede.yaml")
	if err := os.MkdirAll(filepath.Join(root, ".kaede", "state"), 0700); err != nil {
		t.Fatal(err)
	}
	var receipt Receipt
	status := Status{Started: time.Now()}
	err = p.withStoppedWriters(false, &receipt, nil, func(adapter) error {
		body := []byte("synthetic archive")
		receipt = Receipt{Path: filepath.Join(root, "set.age"), SHA256: fmt.Sprintf("%x", sha256.Sum256(body))}
		return os.WriteFile(receipt.Path, body, 0600)
	})
	if err = status.finish(file, &receipt, Offsite{}, err); err != nil {
		t.Fatal(err)
	}
	saved := Health(file)
	if saved.State != "complete" || saved.Copied || saved.SHA256 != receipt.SHA256 {
		t.Fatal(saved)
	}
	for _, name := range []string{"worker", "scheduler"} {
		if !strings.Contains(strings.Join(saved.RestartWarnings, " "), name) {
			t.Fatal(saved)
		}
	}
	active = slices.DeleteFunc(active, func(name string) bool { return name == "scheduler" })
	live, err := p.running()
	slices.Sort(live)
	slices.Sort(active)
	if err != nil || !slices.Equal(active, live) {
		t.Fatal(live, err)
	}
	// The scheduler failed to come back. The next backup must still report
	// its outage, even though it was absent from the second stop list.
	var retry Receipt
	if err := p.withStoppedWriters(false, &retry, nil, func(adapter) error { return nil }); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(strings.Join(retry.RestartWarnings, " "), "scheduler (0 ready") {
		t.Fatal("retry lost the scheduler outage", retry.RestartWarnings)
	}
	if live, err := p.running(); err != nil || slices.Contains(live, "inactive") || slices.Contains(live, "scheduler") {
		t.Fatal("retry changed previously stopped services", live, err)
	}
	if err = p.stopServices([]string{"tls"}); err != nil {
		t.Fatal(err)
	}
	if err = p.withStoppedWriters(false, &receipt, nil, func(adapter) error { t.Fatal("missing edge accepted"); return nil }); err == nil {
		t.Fatal("missing edge accepted")
	}
	if err = p.run("restore", nil, nil, "start", "tls"); err != nil {
		t.Fatal(err)
	}
	failure := errors.New("out of space")
	for _, checkpoint := range []bool{false, true} {
		err = p.withWriterHandoff(false, &Receipt{}, nil, func(adapter) error { return nil }, func() error {
			if checkpoint {
				return errors.Join(config.ErrRecovery, failure)
			}
			return failure
		})
		if !errors.Is(err, failure) {
			t.Fatal(err)
		}
		live, e := p.running()
		slices.Sort(live)
		if e != nil || (!checkpoint && !slices.Equal(live, active)) || (checkpoint && len(live) != 2) {
			t.Fatal(checkpoint, live, e)
		}
	}
	if err = p.run("restore", nil, nil, "start", "api", "worker", "limits", "tls", "caddy"); err != nil {
		t.Fatal(err)
	}
	for _, stay := range []bool{false, true} {
		var receipt Receipt
		err = p.withStoppedWriters(stay, &receipt, nil, func(adapter) error { return failure })
		if err == nil || !errors.Is(err, failure) {
			t.Fatalf("unexpected capture or restart error: %v", err)
		}
		if !stay && !strings.Contains(strings.Join(receipt.RestartWarnings, " "), "worker") {
			t.Fatal("missing unhealthy worker warning")
		}
		live, err := p.running()
		slices.Sort(live)
		slices.Sort(active)
		if err != nil || (!stay && !slices.Equal(active, live)) || (stay && len(live) != 2) {
			t.Fatalf("unexpected running services %v, %v", live, err)
		}
	}
	if err = p.withStoppedWriters(false, &Receipt{}, nil, func(adapter) error { t.Fatal("ordinary backup proceeded after stopped source"); return nil }); err == nil {
		t.Fatal("accepted stopped source")
	}
	if err = p.resumeSource([]string{"api", "migrate"}); err == nil {
		t.Fatal("allowed unrecorded job")
	}
	if err = p.resumeSource([]string{"api", "worker", "caddy"}); err == nil {
		t.Fatal("opened edge with unhealthy worker")
	}
	live, err = p.running()
	if err != nil || slices.Contains(live, "caddy") {
		t.Fatal("edge reopened before writer readiness")
	}
	if err = p.resumeSource([]string{"api", "caddy"}); err != nil {
		t.Fatal(err)
	}
	live, err = p.running()
	if err != nil || !slices.Contains(live, "caddy") || slices.Contains(live, "tls") || slices.Contains(live, "inactive") {
		t.Fatal("did not respect recorded service selection")
	}

	// Lose one of two configured containers. Compose start can succeed
	// with just the remaining replica, but the edge must stay closed.
	p.Services = append(p.Services, "worker-pair")
	if err := p.run("create worker", nil, nil, "up", "-d", "--pull", "never", "--scale", "worker-pair=1", "worker-pair"); err != nil {
		t.Fatal(err)
	}
	if err := p.stopServices([]string{"worker-pair", "caddy"}); err != nil {
		t.Fatal(err)
	}
	if err := p.resumeSource([]string{"api", "worker-pair", "caddy"}); err == nil || !strings.Contains(err.Error(), "worker-pair (1 ready, 1 running, 2 expected)") {
		t.Fatal("accepted incomplete worker pool", err)
	}
	if live, err := p.running(); err != nil || slices.Contains(live, "caddy") {
		t.Fatal("edge reopened with missing replica", live, err)
	}

	// A compose run helper reports the service name "api" too. It must
	// neither satisfy the running-API check nor permit a manual restart.
	if err := p.stopServices([]string{"api"}); err != nil {
		t.Fatal(err)
	}
	helperName := p.Name + "-helper"
	if err := p.run("helper", nil, nil, "run", "--rm", "-d", "--name", helperName, "--no-deps", "--entrypoint", "sleep", "api", "300"); err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := exec.Command("docker", "--context", "default", "stop", "--timeout", "2", helperName).Run(); err != nil {
			t.Errorf("remove disposable helper: %v", err)
		}
	}()
	if err := p.resumeSource([]string{"api", "caddy"}); err == nil || !strings.Contains(err.Error(), "helper") {
		t.Fatal("resumed with a running helper", err)
	}
	if err := p.withStoppedWriters(false, &Receipt{}, nil, func(adapter) error { t.Fatal("captured with a running helper"); return nil }); err == nil || !strings.Contains(err.Error(), "helper") {
		t.Fatal("helper counted as a running API", err)
	}
}

func TestResumeCommunityRequiresMatchingBackup(t *testing.T) {
	root := t.TempDir()
	path := filepath.Join(root, "kaede.yaml")
	check := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	s, err := config.New("community", "resume.example.org")
	check(err)
	check(s.Config.Set("combined_worker.replicas", "2"))
	check(s.Save(path))
	images := map[string]string{}
	for _, name := range strings.Fields("backend frontend postgres garage dragonfly caddy clamav") {
		images[name] = name + "@sha256:" + strings.Repeat("a", 64)
	}
	installed, err := compose.Stage(s, compose.Options{Images: images, ConfigPath: path})
	check(err)
	d := config.Deployment{Project: installed.Name, Profile: "community", Revision: s.Revision, Digest: installed.Digest, Version: "1.0.0"}
	check(d.Record(path))
	check(os.WriteFile(filepath.Join(root, "docker"), []byte(`#!/bin/sh
case "$*" in
 *" start "*) echo "$*" >> "$HOME/starts" ;;
 *" stop "*)
   test -s "$HOME/.kaede/state/community-fence.json" || exit 1
   : > "$HOME/offline"
   exit 1 ;;
 *" ps "*)
   if test -f "$HOME/offline"; then
     if test -f "$HOME/helper"; then
       echo '[{"Service":"api","State":"running","Labels":"com.docker.compose.oneoff=True"}]'
     else
       echo '[]'
     fi
   else
     echo '{"Service":"api","State":"running","Health":"healthy"}'
     echo '{"Service":"caddy","State":"running","Health":"healthy"}'
     if test -f "$HOME/partial"; then
       echo '{"Service":"worker","State":"running","Health":"healthy"}'
     fi
     if test -f "$HOME/complete"; then
       echo '{"Service":"worker","State":"running","Health":"healthy"}'
     fi
   fi ;;
 *) exit 1 ;;
esac
`), 0700))
	t.Setenv("PATH", root)
	t.Setenv("HOME", root)
	ctx := context.Background()
	check(config.WithDeployedSnapshot(path, func(_ *config.Snapshot) error {
		previous := time.Now().Add(-time.Hour)
		check((Status{Started: time.Now(), PreviousStart: &previous, State: "running"}).record(path))
		if Health(path).State != "running" {
			t.Fatal("live capture reported as interrupted")
		}
		return nil // simulate process exit before publishing a final status
	}))
	if Health(path).State != "interrupted" {
		t.Fatal("orphaned running record missed despite free installation lock")
	}
	previous := d
	previous.Version = "0.9.0"
	check(saveFence(path, previous, []string{"api"}))
	if ResumeCommunity(ctx, path) == nil {
		t.Fatal("resumed a different deployment")
	}
	check(saveFence(path, d, []string{"api", "caddy"}))
	check((Status{Started: time.Now(), State: "failed"}).record(path))
	check(ResumeCommunity(ctx, path))
	if ResumeCommunity(ctx, path) == nil {
		t.Fatal("reused a consumed move record")
	}
	data, err := os.ReadFile(filepath.Join(root, "starts"))
	check(err)
	lines := strings.Split(strings.TrimSpace(string(data)), "\n")
	if len(lines) != 2 || !strings.HasSuffix(lines[0], " start api") || !strings.HasSuffix(lines[1], " start caddy") {
		t.Fatal("unexpected restart sequence")
	}

	// Interrupt an ordinary backup during shutdown. A helper outlives the
	// command, then a scheduled retry replaces the failed status record.
	check(os.Chmod(root, 0700))
	recipient, err := Keygen(filepath.Join(root, "identity"))
	check(err)
	helper := filepath.Join(root, "helper")
	check(os.WriteFile(helper, nil, 0600))
	attempt := func() error {
		_, err := Create(ctx, path, filepath.Join(root, "set.age"), recipient, Offsite{}, false, nil)
		return err
	}
	if err := attempt(); err == nil || !strings.Contains(err.Error(), "helper") {
		t.Fatal("missed incomplete restart", err)
	}
	if ResumeCommunity(ctx, path) == nil {
		t.Fatal("resumed while helper still active")
	}
	check(os.Remove(helper))
	if err := attempt(); err == nil || !strings.Contains(err.Error(), "API already stopped") {
		t.Fatal("scheduled retry failed to detect stopped source", err)
	}
	if len(Health(path).ActiveBeforeStop) != 0 {
		t.Fatal("retry should have replaced backup status")
	}
	check(os.Remove(filepath.Join(root, "offline")))
	check(ResumeCommunity(ctx, path))
	restarted, err := os.ReadFile(filepath.Join(root, "starts"))
	check(err)
	if string(restarted) != string(data)+string(data) {
		t.Fatal("lost original restart set")
	}
	if ResumeCommunity(ctx, path) == nil {
		t.Fatal("replayed ordinary restart record")
	}

	// A scheduled retry sees a recovered API and edge but no worker.
	// Preserve the original selection before any further shutdown.
	check(saveFence(path, d, []string{"api", "worker", "caddy"}))
	if err := attempt(); err == nil || !strings.Contains(err.Error(), "resume-community") {
		t.Error("retry did not protect the earlier restart set", err)
	}
	if _, err := os.Stat(filepath.Join(root, "offline")); !os.IsNotExist(err) {
		t.Error("retry stopped services during partial recovery")
		check(os.Remove(filepath.Join(root, "offline")))
	}

	// A single healthy replica cannot satisfy a two-worker release.
	check(os.WriteFile(filepath.Join(root, "starts"), nil, 0600))
	check(os.WriteFile(filepath.Join(root, "partial"), nil, 0600))
	if err := ResumeCommunity(ctx, path); err == nil || !strings.Contains(err.Error(), "worker") {
		t.Fatal("partial worker recovery accepted", err)
	}
	starts, err := os.ReadFile(filepath.Join(root, "starts"))
	check(err)
	if !strings.Contains(string(starts), "start api worker") || strings.Contains(string(starts), "caddy") {
		t.Fatal("lost the worker or reopened the edge prematurely")
	}
	check(os.WriteFile(filepath.Join(root, "complete"), nil, 0600))
	check(ResumeCommunity(ctx, path))
	if ResumeCommunity(ctx, path) == nil {
		t.Fatal("replayed completed recovery")
	}
}

func TestStopServicesWaitsForComposeStatus(t *testing.T) {
	root := t.TempDir()
	// Only the first status is stale. Repeating stop would reset the
	// observation and could interfere with a concurrently started service.
	const script = `#!/bin/sh
case " $* " in
  *" stop "*)
    test ! -f "$HOME/requested" || exit 1
    : > "$HOME/requested" ;;
  *" ps "*)
    test -f "$HOME/requested" || exit 1
    if test ! -f "$HOME/observed"; then
      : > "$HOME/observed"
      echo '[{"Service":"worker","State":"running"},{"Service":"api","State":"exited"}]'
    else
      : > "$HOME/confirmed"
      echo '[{"Service":"worker","State":"exited"},{"Service":"postgres","State":"running"}]'
    fi ;;
  *) exit 1 ;;
esac
`
	if err := os.WriteFile(filepath.Join(root, "docker"), []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", root)
	t.Setenv("HOME", root)
	p := project{&compose.Project{Name: "fixture", File: filepath.Join(root, "compose.yaml")}, context.Background()}
	if err := p.stopServices([]string{"api", "worker"}); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(filepath.Join(root, "confirmed")); err != nil {
		t.Fatal("accepted stale running state", err)
	}
}
