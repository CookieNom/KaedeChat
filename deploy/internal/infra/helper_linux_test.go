package infra

import (
	"context"
	"crypto/sha256"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/release"
)

func TestCancelWaitsForHelperBeforeRemovingWorkspace(t *testing.T) {
	root, bundle := t.TempDir(), t.TempDir()
	t.Setenv("TMPDIR", root)
	t.Setenv("PULUMI_BACKEND_URL", "file://"+bundle)
	run := Run{Input: setup(t, "bare-metal", "platform"), Release: "1.0.0"}
	manifest := &release.Manifest{Version: run.Release, Artifacts: map[string]string{}}
	for asset, name := range Assets(run.Input.Request) {
		data := []byte("fixture")
		if name == "kaedectl-infra" {
			data = []byte(`#!/bin/sh
set -e
trap 'test -x "$HOME/kaedectl-infra" && touch ../stopped; exit 1' INT
touch ../started
i=0
while [ "$i" -lt 60 ]; do sleep 0.05; i=$((i+1)); done
exit 1
`)
		}
		if err := os.WriteFile(filepath.Join(bundle, asset), data, 0600); err != nil {
			t.Fatal(err)
		}
		manifest.Artifacts[asset] = fmt.Sprintf("%x", sha256.Sum256(data))
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	done := make(chan error, 1)
	go func() { _, err := Execute(ctx, bundle, manifest, run); done <- err }()
	for {
		if _, err := os.Stat(filepath.Join(root, "started")); err == nil {
			break
		}
		select {
		case err := <-done:
			t.Fatal("helper did not start", err)
		case <-ctx.Done():
			t.Fatal(ctx.Err())
		case <-time.After(10 * time.Millisecond):
		}
	}
	cancel()
	select {
	case err := <-done:
		if err == nil || !strings.Contains(err.Error(), "reconcile") {
			t.Fatal(err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("helper did not stop")
	}
	files, err := os.ReadDir(root)
	if err != nil || len(files) != 2 || files[0].Name() != "started" || files[1].Name() != "stopped" {
		t.Fatal("helper shutdown or cleanup incomplete", err, files)
	}
}
