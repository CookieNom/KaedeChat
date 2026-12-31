package infra

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"time"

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

// ValidBackend limits backend options to non-secret settings for the selected
// store. Never pass custom storage endpoints to cloud resource providers.
func ValidBackend(raw string) bool {
	u, err := url.Parse(raw)
	if err != nil || u.User != nil || u.Opaque != "" || strings.Contains(raw, "#") || !strings.HasPrefix(raw, u.Scheme+":") {
		return false
	}
	switch u.Scheme {
	case "file":
		return filepath.IsAbs(u.Path) && u.Host == "" && u.RawQuery == ""
	case "https":
		return u.Hostname() != "" && u.RawQuery == ""
	case "s3":
		if !name.MatchString(u.Host) {
			return false
		}
	default:
		return false
	}
	options, err := url.ParseQuery(u.RawQuery)
	if err != nil {
		return false
	}
	for key, values := range options {
		if len(values) != 1 {
			return false
		}
		value := values[0]
		switch key {
		case "endpoint":
			endpoint, err := url.Parse(value)
			if err != nil || endpoint.Scheme != "https" || endpoint.Hostname() == "" || endpoint.User != nil ||
				(endpoint.Path != "" && endpoint.Path != "/") || strings.ContainsAny(value, "?#") {
				return false
			}
		case "region":
			if !name.MatchString(value) {
				return false
			}
		case "s3ForcePathStyle":
			if value != "true" && value != "false" {
				return false
			}
		default:
			return false
		}
	}
	return true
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
	if !ValidBackend(os.Getenv("PULUMI_BACKEND_URL")) {
		return result, errors.New("select a file, HTTPS or S3 PULUMI_BACKEND_URL with supported options and no embedded credentials")
	}
	dir, err := os.MkdirTemp("", "kaedectl-infra-*")
	if err != nil {
		return result, err
	}
	defer os.RemoveAll(dir)
	for asset, path := range Assets(run.Input.Request) {
		if ctx.Err() != nil {
			return result, ctx.Err()
		}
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
	// The Linux helper cancels the Automation API through its signal
	// context. Give it time to stop plugins before removing the workspace.
	if runtime.GOOS == "linux" {
		cmd.Cancel = func() error { return cmd.Process.Signal(os.Interrupt) }
		cmd.WaitDelay = 2 * time.Minute
	}
	cmd.Dir = dir
	cmd.Stdin = bytes.NewReader(payload)
	cmd.Env = helperEnvironment(run.Input.Request, dir, os.Environ())
	output, err := cmd.Output()
	if ctx.Err() != nil {
		return Report{}, errors.New("infrastructure operation interrupted, reconcile the stack and provider inventory before retrying")
	}
	if failure, ok := err.(*exec.ExitError); ok {
		switch failure.ExitCode() {
		case ExitPreviewFailed:
			return Report{}, errors.New("Pulumi preview failed before apply. Check provider access and compare the stack with the current inventory, including addresses and protected resources")
		case ExitBlockedChange:
			return Report{}, errors.New("preview blocked before apply. Kaede can only create resources or leave them unchanged. Review the proposed changes in Pulumi, including any effects on volumes and network access")
		case ExitPending:
			return Report{}, errors.New("Pulumi has pending operations. Match the stack to provider resources and resolve interrupted operations before retrying")
		case ExitUnverified:
			if run.Approval != "" {
				if check.Provider == "proxmoxve" {
					return Report{}, errors.New("Proxmox applied the plan but the VM inventory is unverified. Check guest agents and addresses, then review a fresh preview on the same stack before retrying")
				}
				return Report{}, errors.New("infrastructure applied but provider outputs are unverified, reconcile the existing stack before proceeding")
			}
		}
	}
	if err != nil || Decode(output, &result) != nil || result.Version != Version || result.Provider != check.Provider || result.Applied != (run.Approval != "") {
		return Report{}, errors.New("infrastructure operation failed, inspect stack state and run a fresh preview")
	}
	return result, nil
}

// ExitUnverified signals that Up succeeded but the inventory did not match.
const ExitUnverified = 3

// ExitPending blocks a retry after an interrupted provider change.
const ExitPending = 4

// These failures occur before Up. Never expose the provider's raw diagnostics.
const ExitPreviewFailed = 5
const ExitBlockedChange = 6

// Pulumi passes the environment to child plugins. Select credentials by
// project and backend, and prevent fallback to the caller's home directory.
func helperEnvironment(r Request, dir string, environ []string) []string {
	values := map[string]string{}
	for _, kv := range environ {
		k, v, ok := strings.Cut(kv, "=")
		if ok {
			values[k] = v
		}
	}
	path := filepath.Join(dir, "bin") + ":/usr/bin:/bin"
	if r.Provider == "aws" && r.Stage == "provision" {
		path += ":/usr/local/bin"
	}
	env := []string{"HOME=" + dir, "TMPDIR=" + dir, "PATH=" + path, "PULUMI_HOME=" + dir, "PULUMI_DISABLE_AUTOMATIC_PLUGIN_ACQUISITION=true", "PULUMI_SKIP_UPDATE_CHECK=true", "PULUMI_IGNORE_AMBIENT_PLUGINS=true"}
	allow := func(keys ...string) {
		for _, k := range keys {
			if v, ok := values[k]; ok {
				env = append(env, k+"="+v)
			}
		}
	}
	allow("PULUMI_BACKEND_URL", "PULUMI_CONFIG_PASSPHRASE_FILE")
	backend := values["PULUMI_BACKEND_URL"]
	if strings.HasPrefix(backend, "https://") {
		allow("PULUMI_ACCESS_TOKEN")
	}
	if strings.HasPrefix(backend, "s3://") || (r.Stage == "provision" && r.Provider == "aws") {
		allow("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_REGION", "AWS_DEFAULT_REGION", "AWS_PROFILE", "AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE", "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_ROLE_ARN", "AWS_ROLE_SESSION_NAME")
	} else {
		env = append(env, "AWS_EC2_METADATA_DISABLED=true")
	}
	if r.Stage == "platform" {
		allow("SSH_AUTH_SOCK")
	} else if r.Stage == "provision" {
		switch r.Provider {
		case "hcloud":
			allow("HCLOUD_TOKEN")
		case "openstack":
			allow("OS_AUTH_URL", "OS_AUTH_TYPE", "OS_REGION_NAME", "OS_USERNAME", "OS_PASSWORD", "OS_USER_ID", "OS_USER_DOMAIN_NAME", "OS_USER_DOMAIN_ID", "OS_PROJECT_NAME", "OS_PROJECT_ID", "OS_PROJECT_DOMAIN_NAME", "OS_PROJECT_DOMAIN_ID", "OS_TOKEN", "OS_APPLICATION_CREDENTIAL_ID", "OS_APPLICATION_CREDENTIAL_SECRET", "OS_CACERT", "OS_CLOUD", "OS_CLIENT_CONFIG_FILE")
		case "proxmoxve":
			allow("SSL_CERT_FILE", "PROXMOX_VE_ENDPOINT", "PROXMOX_VE_USERNAME", "PROXMOX_VE_PASSWORD", "PROXMOX_VE_API_TOKEN", "PROXMOX_VE_SSH_USERNAME", "SSH_AUTH_SOCK")
		}
	}
	return env
}
