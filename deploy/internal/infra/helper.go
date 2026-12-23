package infra

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/release"
)

type Run struct {
	Input    Input  `json:"input"`
	Approval string `json:"approval,omitempty"`
	Release  string `json:"release"`
}

// Assets maps each immutable release asset name to its private execution path.
// Materializing checked bytes into a new directory avoids a verify/exec race.
func Assets(r Request) map[string]string {
	suffix := "-" + runtime.GOOS + "-" + runtime.GOARCH
	assets := map[string]string{"kaedectl-infra" + suffix: "kaedectl-infra", "pulumi-v" + PulumiVersion + suffix: "bin/pulumi", "pulumi-language-go-v" + PulumiVersion + suffix: "bin/pulumi-language-go"}
	p, _ := Lookup(r.Provider)
	plugins := p.Plugins
	if r.Stage == "platform" {
		plugins = []string{"command"}
	}
	for _, plugin := range plugins {
		if r.Stage == "provision" && plugin == "command" {
			continue
		}
		base := "pulumi-resource-" + plugin
		assets[base+"-v"+Plugins[plugin]+suffix] = filepath.Join("plugins", "resource-"+plugin+"-v"+Plugins[plugin], base)
	}
	return assets
}
func Execute(ctx context.Context, bundle string, m *release.Manifest, run Run) (Report, error) {
	var result Report
	check, err := run.Input.Review()
	if err != nil {
		return result, err
	}
	if len(check.Blockers) != 0 || run.Input.Request.Stage == "inspect" || run.Release != m.Version {
		return result, errors.New("resolve infrastructure preflight before executing a project")
	}
	dir, err := os.MkdirTemp("", "kaedectl-infra-*")
	if err != nil {
		return result, err
	}
	defer os.RemoveAll(dir)
	for asset, path := range Assets(run.Input.Request) {
		src := filepath.Join(bundle, asset)
		info, err := os.Lstat(src)
		if err != nil || !info.Mode().IsRegular() || info.Size() > 2<<30 {
			return result, fmt.Errorf("missing or unsafe %s", asset)
		}
		data, err := os.ReadFile(src)
		if err != nil || m.VerifyAsset(asset, data) != nil {
			return result, fmt.Errorf("unverified infrastructure asset %s", asset)
		}
		dest := filepath.Join(dir, path)
		if err = os.MkdirAll(filepath.Dir(dest), 0700); err != nil {
			return result, err
		}
		if err = os.WriteFile(dest, data, 0700); err != nil {
			return result, err
		}
	}
	payload, err := json.Marshal(run)
	if err != nil {
		return result, err
	}
	cmd := exec.CommandContext(ctx, filepath.Join(dir, "kaedectl-infra"))
	cmd.Dir = dir
	cmd.Stdin = bytes.NewReader(payload)
	// Keep credentials in the provider's standard environment. Pulumi plugin
	// resolution, backend and child program paths must not come from PATH.
	for _, kv := range os.Environ() {
		key, _, _ := strings.Cut(kv, "=")
		if strings.HasPrefix(key, "KAEDE_") || key == "PATH" || strings.HasPrefix(key, "PULUMI_") && key != "PULUMI_BACKEND_URL" && key != "PULUMI_ACCESS_TOKEN" && key != "PULUMI_CONFIG_PASSPHRASE_FILE" {
			continue
		}
		cmd.Env = append(cmd.Env, kv)
	}
	cmd.Env = append(cmd.Env, "PATH="+filepath.Join(dir, "bin")+":/usr/bin:/bin", "PULUMI_HOME="+dir, "PULUMI_DISABLE_AUTOMATIC_PLUGIN_ACQUISITION=true", "PULUMI_SKIP_UPDATE_CHECK=true", "PULUMI_IGNORE_AMBIENT_PLUGINS=true")
	output, err := cmd.Output()
	if err != nil || Decode(output, &result) != nil || result.Version != Version || result.Provider != check.Provider || result.Applied != (run.Approval != "") {
		return Report{}, errors.New("infrastructure operation failed, inspect stack state and run a fresh preview")
	}
	return result, nil
}
