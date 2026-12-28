package main

import (
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/infra"
	"github.com/pulumi/pulumi/sdk/v3/go/auto"
	"github.com/pulumi/pulumi/sdk/v3/go/auto/optpreview"
	"github.com/pulumi/pulumi/sdk/v3/go/auto/optup"
	p "github.com/pulumi/pulumi/sdk/v3/go/pulumi"
)

// The release job supplies the staged binaries. Verify the SDKs actually
// embedded in EKS before exercising the Kubernetes version override.
func TestEKSDependencies(t *testing.T) {
	path := os.Getenv("KAEDE_TEST_EKS_PLUGIN")
	if path == "" {
		t.Skip("requires staged EKS binary")
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	for sdk, version := range map[string]string{"aws": infra.Plugins["aws"], "kubernetes": eksKubernetesSDK, "pulumi": infra.PulumiVersion} {
		pattern := regexp.MustCompile(`"name":\s*"@pulumi/` + sdk + `",\s*"version":\s*"([^"]+)"`)
		match := pattern.FindSubmatch(data)
		if len(match) != 2 || string(match[1]) != version {
			t.Fatalf("review EKS embedded %s SDK before release, expected %s", sdk, version)
		}
	}
}

// A cached inventory can pass address validation even after a VM changes IP.
func TestVMInventoryRefresh(t *testing.T) {
	for _, provider := range []string{"hcloud", "openstack", "proxmoxve"} {
		preview, apply := planOptions("plan.json", infra.Request{Stage: "provision", Provider: provider})
		var before optpreview.Options
		var during optup.Options
		for _, option := range preview {
			option.ApplyOption(&before)
		}
		for _, option := range apply {
			option.ApplyOption(&during)
		}
		if !before.Refresh || !during.Refresh {
			t.Errorf("%s may use stale VM addresses during preview or apply", provider)
		}
	}
}

// Exercise local state and optional offline Kubernetes rendering.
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
	plugin := os.Getenv("KAEDE_TEST_KUBERNETES_PLUGIN")
	if plugin != "" {
		dir := filepath.Join(root, "plugins", "resource-kubernetes-v"+infra.Plugins["kubernetes"])
		if err := os.MkdirAll(dir, 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink(plugin, filepath.Join(dir, "pulumi-resource-kubernetes")); err != nil {
			t.Fatal(err)
		}
		t.Setenv("KUBECONFIG", filepath.Join(root, "absent"))
		t.Setenv("PULUMI_IGNORE_AMBIENT_PLUGINS", "true")
	}
	program := func(ctx *p.Context) error {
		// Provisioning exports encrypted routing details on every preview.
		ctx.Export("inventory", p.ToSecret(p.String("fixture-inventory")))
		ctx.Export("connection", p.ToSecret(p.String("fixture-connection")))
		if plugin != "" {
			if err := ctx.RegisterResourceTransform(eksKubernetesProvider); err != nil {
				return err
			}
			type provider struct{ p.ProviderResourceState }
			var k provider
			if err := ctx.RegisterResource("pulumi:providers:kubernetes", "eks-test", p.Map{"renderYamlToDirectory": p.String(filepath.Join(root, "render"))}, &k, p.Version(eksKubernetesSDK)); err != nil {
				return err
			}
		}
		return ctx.RegisterComponentResource("test:local:Component", "example", &component{}, p.Protect(true))
	}
	stack, err := auto.NewStackInlineSource(ctx, "local", "kaede-provision", program, auto.Pulumi(cli))
	if err != nil {
		t.Fatal(err)
	}
	plan := filepath.Join(root, "plan.json")
	previewOptions, applyOptions := planOptions(plan, infra.Request{Stage: "provision", Provider: "hcloud"})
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
		// The helper applies the final preview in its own workspace. A new
		// stack has no saved deployment to share its encryption settings.
		stack = s
		preview, err := s.Preview(ctx, previewOptions...)
		if err != nil {
			t.Fatal(err)
		}
		for action := range preview.ChangeSummary {
			if action != "create" && action != "same" {
				t.Fatalf("unexpected refreshed operation %s", action)
			}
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
	if _, err := stack.Up(ctx, applyOptions...); err != nil {
		t.Fatal(err)
	}
	if preview() != preview() {
		t.Fatal("refreshed approval drifted")
	}
	if _, err := stack.Up(ctx, applyOptions...); err != nil {
		t.Fatal(err)
	}
	// Rehearse the operator's manual cleanup against this temporary backend.
	// No infrastructure program should run during the state-only teardown.
	if err := os.WriteFile(filepath.Join(root, "Pulumi.yaml"), []byte("name: kaede-provision\nruntime: go\n"), 0600); err != nil {
		t.Fatal(err)
	}
	run := func(args ...string) {
		t.Helper()
		cmd := exec.CommandContext(ctx, cliPath, args...)
		cmd.Dir = root
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("local cleanup %s: %v %s", args[0], err, out)
		}
	}
	run("stack", "export", "--stack", "local", "--file", "protected.json")
	run("state", "unprotect", "--stack", "local", "--yes", "urn:pulumi:local::kaede-provision::test:local:Component::example")
	run("destroy", "--stack", "local", "--preview-only")
	run("destroy", "--stack", "local", "--yes")
	info, err := stack.Info(ctx)
	if err != nil || info.ResourceCount == nil || *info.ResourceCount != 0 {
		t.Fatal("disposable stack still contains resources", err)
	}

	// An interrupted first create can leave no registered resources.
	// Pulumi import clears pending operations. Simulate the saved
	// checkpoint directly in this test's private file backend.
	path := filepath.Join(root, "state", ".pulumi", "stacks", "kaede-provision", "local.json")
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var snapshot map[string]any
	if err := json.Unmarshal(raw, &snapshot); err != nil {
		t.Fatal(err)
	}
	deployment := snapshot["checkpoint"].(map[string]any)["latest"].(map[string]any)
	deployment["pending_operations"] = json.RawMessage(`[{"type":"creating","resource":{"urn":"urn:pulumi:local::kaede-provision::test:local:Component::example","type":"test:local:Component","custom":false}}]`)
	raw, err = json.Marshal(snapshot)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, raw, 0600); err != nil {
		t.Fatal(err)
	}
	if err := prepareStack(ctx, &stack); err != pending {
		t.Fatalf("pending create did not stop preview: %v", err)
	}
}
