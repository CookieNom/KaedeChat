package cli

import (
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
