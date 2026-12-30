package cli

import (
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func TestSchedulePassesOnlyApprovedOptions(t *testing.T) {
	o := &options{}
	cmd, _, err := o.updates().Find([]string{"schedule"})
	if err != nil {
		t.Fatal(err)
	}
	if err = cmd.ParseFlags([]string{"--auto", "--backup", "/safe dir/file.age", "--identity", "/safe/id", "--interval", "6h", "--channel-dir", "/releases", "--edge-port", "18881"}); err != nil {
		t.Fatal(err)
	}
	for _, upgrade := range []bool{false, true} {
		args := updateArgs(cmd, upgrade)
		for _, argument := range []string{"--auto=true", "--backup=/safe dir/file.age", "--identity=/safe/id", "--edge-port=18881"} {
			if !slices.Contains(args, argument) {
				t.Fatalf("lost argument %s from %q", argument, args)
			}
		}
		if slices.Contains(args, "--channel-dir=/releases") == upgrade || slices.Contains(args, "--interval=6h") {
			t.Fatalf("wrong update options %q", args)
		}
	}
}

func TestUpdatesRequireOptIn(t *testing.T) {
	for _, args := range [][]string{{"updates", "check", "--notify"}, {"updates", "check", "--auto"}, {"updates", "schedule", "--disable"}} {
		var output strings.Builder
		if Run(args, &output, &output) == 0 || !strings.Contains(output.String(), "--yes") {
			t.Fatal(args, output.String())
		}
	}
}

func TestPreventAutomaticReinstallation(t *testing.T) {
	root := t.TempDir()
	if err := os.MkdirAll(filepath.Join(root, ".kaede", "state"), 0700); err != nil {
		t.Fatal(err)
	}
	o := options{path: filepath.Join(root, "kaede.yaml")}
	// Also protect releases installed by older binaries without a marker.
	if err := o.reserveSwitch("1.2.0", "1.1.0", true, false); err != nil {
		t.Fatal(err)
	}
	if err := o.updateHold("1.2.0", false); !errors.Is(err, errUpdateHeld) {
		t.Fatal("would invoke backup hook", err)
	}
	if err := o.reserveSwitch("1.1.0", "1.2.0", false, true); !errors.Is(err, errUpdateHeld) {
		t.Fatal("automatic reinstall", err)
	}
	if err := o.reserveSwitch("1.1.0", "1.2.0", false, false); err != nil {
		t.Fatal("manual retry", err)
	}
	if err := o.reserveSwitch("1.1.0", "1.2.1", false, true); err != nil {
		t.Fatal("new patch blocked", err)
	}
	if err := o.reserveSwitch("1.1.0", "1.2.1", false, true); !errors.Is(err, errUpdateHeld) {
		t.Fatal("retried failed automatic switch", err)
	}
}

func TestOfflineMirrorOwnership(t *testing.T) {
	channel := t.TempDir()
	version := filepath.Join(channel, "server-v1.0.0")
	if err := os.Mkdir(version, 0700); err != nil {
		t.Fatal(err)
	}
	alias := filepath.Join(t.TempDir(), "operator")
	if err := os.Symlink(version, alias); err != nil {
		t.Fatal(err)
	}
	mapping := filepath.Join(alias, "mirrors.json")
	if err := os.WriteFile(mapping, []byte("{}"), 0600); err != nil {
		t.Fatal(err)
	}
	f := targetFlags{manifest: filepath.Join(version, "release.json"), version: "1.0.0", mirrors: mapping}
	if _, err := f.signedRelease(t.Context()); err == nil || !strings.Contains(err.Error(), "--mirrors") {
		t.Fatal("plan accepted mirror map from the release", err)
	}
	u := updateOptions{mirror: channel, target: f}
	if err := u.validate(); err == nil || !strings.Contains(err.Error(), "--mirrors") {
		t.Fatal("scheduled update accepted mirror map from the channel", err)
	}
	u.target.mirrors = filepath.Join(t.TempDir(), "mirrors.json")
	if err := os.Rename(mapping, u.target.mirrors); err != nil {
		t.Fatal(err)
	}
	if err := u.validate(); err != nil {
		t.Fatal(err)
	}
}
