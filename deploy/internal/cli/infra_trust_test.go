package cli

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestInfraIndependentRoot(t *testing.T) {
	for _, name := range []string{"plan", "apply", "platform-plan", "platform-apply"} {
		cmd, _, err := (&options{}).infra().Find([]string{name})
		if err != nil || cmd.Flags().Lookup("trusted-root") == nil {
			t.Fatalf("missing root option on %s", name)
		}
	}
	bundle := t.TempDir()
	root := filepath.Join(bundle, "root.json")
	if err := os.WriteFile(root, []byte("{}"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := verifyInfraRelease(context.Background(), filepath.Join(t.TempDir(), "release.json"), "1.0.0", bundle, root); err == nil || !strings.Contains(err.Error(), "independent") {
		t.Fatal("accepted trust material from bundle")
	}
}
