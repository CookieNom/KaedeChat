package backup

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func TestColdBrokerRecovery(t *testing.T) {
	imageFile := os.Getenv("KAEDE_REHEARSAL_LOCAL_IMAGES")
	if imageFile == "" {
		t.Skip("requires isolated Docker with the pinned rehearsal image set")
	}
	check := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	raw, err := os.ReadFile(imageFile)
	check(err)
	root := t.TempDir()
	check(os.Chmod(root, 0700))
	opt := compose.Options{AllowLocalImages: true, ConfigPath: filepath.Join(root, "kaede.yaml"), SubnetPool: "10.239.0.0/21"}
	check(json.Unmarshal(raw, &opt.Images))
	source, err := config.New("community", "cold.example.org")
	check(err)
	check(source.Config.Set("settings.KAEDE_MEDIA_VIDEO_ENCODE_SLOTS", "1"))
	check(source.Save(opt.ConfigPath))
	instance, err := compose.Stage(source, opt)
	check(err)
	// A broker replacement must lose even scheduled snapshots, regardless of wall time.
	override := filepath.Join(root, "ephemeral.yaml")
	check(os.WriteFile(override, []byte("services:\n  dragonfly:\n    volumes:\n      - type: tmpfs\n        target: /data\n"), 0600))
	ctx, cancel := context.WithTimeout(context.Background(), 8*time.Minute)
	defer cancel()
	defer func() {
		cleanup, stop := context.WithTimeout(context.Background(), time.Minute)
		defer stop()
		if err := instance.Command(cleanup, "--file", override, "--profile", "*", "down", "--volumes", "--remove-orphans", "--timeout", "5").Run(); err != nil {
			t.Errorf("cleanup of %s: %v", instance.Name, err)
		}
	}()
	run := func(in io.Reader, out io.Writer, args ...string) {
		t.Helper()
		cmd := instance.Command(ctx, append([]string{"--file", override}, args...)...)
		cmd.Stdin, cmd.Stdout, cmd.Stderr = in, out, os.Stderr
		check(cmd.Run())
	}
	run(nil, nil, "up", "--wait", "--wait-timeout", "90", "-d", "--no-deps", "postgres", "garage", "dragonfly")
	for _, job := range []string{"storage-init", "migrate"} {
		run(nil, nil, "run", "--no-deps", "--rm", "-T", job)
	}
	run(nil, nil, "up", "--wait", "--wait-timeout", "200", "-d", "--no-deps", "api", "gateway", "worker")
	script, err := os.ReadFile("testdata/cold_restart.py")
	check(err)
	var state bytes.Buffer
	run(nil, &state, "exec", "-T", "api", "python", "-c", string(script), "before")
	started := time.Now()
	run(nil, nil, "kill", "-s", "SIGKILL", "dragonfly")
	run(nil, nil, "up", "-d", "--no-deps", "--force-recreate", "dragonfly")
	run(&state, nil, "exec", "-T", "api", "python", "-c", string(script), "after")
	t.Logf("Community: history, session refresh, gateway delivery and worker job verified %s after broker loss", time.Since(started))
}
