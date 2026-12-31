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

func helperFixture(t *testing.T, script string) (string, *release.Manifest, Run) {
	t.Helper()
	bundle := t.TempDir()
	t.Setenv("PULUMI_BACKEND_URL", "file://"+bundle)
	run := Run{Input: setup(t, "bare-metal", "platform"), Release: "1.0.0"}
	manifest := &release.Manifest{Version: run.Release, Artifacts: map[string]string{}}
	for asset, name := range Assets(run.Input.Request) {
		data := []byte("fixture")
		if name == "kaedectl-infra" {
			data = []byte("#!/bin/sh\nset -e\n" + script)
		}
		if err := os.WriteFile(filepath.Join(bundle, asset), data, 0600); err != nil {
			t.Fatal(err)
		}
		manifest.Artifacts[asset] = fmt.Sprintf("%x", sha256.Sum256(data))
	}
	return bundle, manifest, run
}

func TestPreviewFailureDiagnostics(t *testing.T) {
	for code, want := range map[int]string{
		ExitBlockedChange: "only create resources",
		ExitPreviewFailed: "Pulumi preview failed",
		1:                 "inspect stack state",
	} {
		bundle, manifest, run := helperFixture(t, fmt.Sprintf("echo sensitive; echo sensitive >&2; exit %d", code))
		for _, approval := range []string{"", strings.Repeat("a", 64)} {
			run.Approval = approval
			report, err := Execute(t.Context(), bundle, manifest, run)
			if err == nil || !strings.Contains(err.Error(), want) || strings.Contains(err.Error(), "sensitive") || report.Applied || report.Digest != "" {
				t.Fatalf("unsafe or misleading response for exit %d: %v", code, err)
			}
		}
	}
}

func TestCancelWaitsForHelperBeforeRemovingWorkspace(t *testing.T) {
	bundle, manifest, run := helperFixture(t, `trap 'test -x "$HOME/kaedectl-infra" && touch ../stopped; exit 1' INT
touch ../started
i=0
while [ "$i" -lt 60 ]; do sleep 0.05; i=$((i+1)); done
exit 1
`)
	root := t.TempDir()
	t.Setenv("TMPDIR", root)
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
