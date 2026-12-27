package main

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/infra"
	"github.com/pulumi/pulumi/sdk/v3/go/auto"
	"github.com/pulumi/pulumi/sdk/v3/go/auto/optpreview"
	"github.com/pulumi/pulumi/sdk/v3/go/auto/optup"
	p "github.com/pulumi/pulumi/sdk/v3/go/pulumi"
)

// Exercise the real CLI without installing plugins or accessing a provider.
func TestLocalStackLifecycle(t *testing.T) {
	cliPath := os.Getenv("KAEDE_TEST_PULUMI")
	if cliPath == "" {
		t.Skip("set KAEDE_TEST_PULUMI to the pinned CLI executable")
	}
	root := t.TempDir()
	for _, d := range []string{"bin", "state"} {
		if err := os.Mkdir(filepath.Join(root, d), 0700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.Symlink(cliPath, filepath.Join(root, "bin", "pulumi")); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PULUMI_HOME", root)
	t.Setenv("PULUMI_BACKEND_URL", "file://"+filepath.Join(root, "state"))
	t.Setenv("PULUMI_CONFIG_PASSPHRASE", "disposable")
	t.Setenv("PULUMI_CONFIG_PASSPHRASE_FILE", "")
	t.Setenv("PULUMI_SKIP_UPDATE_CHECK", "true")
	t.Setenv("PULUMI_DISABLE_AUTOMATIC_PLUGIN_ACQUISITION", "true")
	cli, err := auto.NewPulumiCommand(&auto.PulumiCommandOptions{Root: root})
	if err != nil {
		t.Fatal(err)
	}
	if cli.Version().String() != infra.PulumiVersion {
		t.Fatal("unexpected Pulumi version")
	}
	ctx := t.Context()
	type component struct{ p.ResourceState }
	program := func(ctx *p.Context) error {
		return ctx.RegisterComponentResource("test:local:Component", "example", &component{}, p.Protect(true))
	}
	stack, err := auto.NewStackInlineSource(ctx, "local", "kaede-provision", program, auto.Pulumi(cli))
	if err != nil {
		t.Fatal(err)
	}
	plan := filepath.Join(root, "plan.json")
	preview := func() string {
		t.Helper()
		// Each helper invocation starts with a fresh workspace.
		s, err := auto.SelectStackInlineSource(ctx, "local", "kaede-provision", program, auto.Pulumi(cli))
		if err != nil {
			t.Fatal(err)
		}
		if err := prepareStack(ctx, &s); err != nil {
			t.Fatal(err)
		}
		if _, err := s.Preview(ctx, optpreview.Plan(plan)); err != nil {
			t.Fatal(err)
		}
		raw, err := os.ReadFile(plan)
		if err != nil {
			t.Fatal(err)
		}
		digest, err := reviewPlan(raw, "input", "backend", "1")
		if err != nil {
			t.Fatal(err)
		}
		return digest
	}
	if preview() != preview() {
		t.Fatal("approval changed across identical previews")
	}
	if _, err := stack.Up(ctx, optup.Plan(plan)); err != nil {
		t.Fatal(err)
	}
	preview()
}
