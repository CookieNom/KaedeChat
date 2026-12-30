package compose

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"go.yaml.in/yaml/v3"
)

func staged(path string, d config.Deployment) (*Project, error) {
	path, err := filepath.Abs(path)
	if err != nil {
		return nil, err
	}
	root := filepath.Join(filepath.Dir(path), ".kaede", "releases")
	dir := filepath.Join(root, d.Revision+"-"+d.Digest)
	if privateDir(root) != nil || privateDir(dir) != nil {
		return nil, errors.New("unsafe Compose release directory")
	}
	files, err := releaseFiles(dir, d.Digest)
	if err != nil {
		return nil, err
	}
	p := &Project{Name: d.Project, File: filepath.Join(dir, "compose.yaml"), YAML: files["compose.yaml"], Digest: d.Digest, configPath: path, revisionID: d.Revision, auxiliaryDigest: filesDigest(files, true)}
	m, err := p.model()
	if err != nil {
		return nil, err
	}
	p.Services = keys(m.Services)
	return p, nil
}

type model struct {
	Services       map[string]object `yaml:"services"`
	Secrets        map[string]object `yaml:"secrets"`
	Infrastructure object            `yaml:",inline"`
}

func (p *Project) model() (model, error) {
	var result model
	if yaml.Unmarshal(p.YAML, &result) != nil || result.Services["api"] == nil {
		return result, errors.New("invalid staged Compose model")
	}
	for name, secret := range result.Secrets {
		if secret["file"] != "../../revisions/"+p.revisionID+"/secrets/"+name {
			return result, errors.New("unexpected credential mount source")
		}
	}
	return result, nil
}

// PreviewChanges ignores changed revision paths for unchanged secret bytes.
// During credential rotation storage-init runs in verify-only mode.
func (p *Project) PreviewChanges(previous Project) ([]string, error) {
	if p.Name == "" || p.Name != previous.Name || p.configPath != previous.configPath {
		return nil, errors.New("settings must target the installed Compose project")
	}
	if p.auxiliaryDigest != previous.auxiliaryDigest {
		return nil, config.ErrMaintenance
	}
	a, err := previous.model()
	if err != nil {
		return nil, err
	}
	b, err := p.model()
	if err != nil {
		return nil, err
	}
	old, err := config.SavedRevision(p.configPath, previous.revisionID)
	if err != nil {
		return nil, err
	}
	next, err := config.SavedRevision(p.configPath, p.revisionID)
	if err != nil {
		return nil, err
	}
	if err = config.CompatibleSettings(old, next); err != nil {
		return nil, err
	}
	if len(old.Config.Workers) == 0 && len(next.Config.Workers) > 0 {
		return previewLegacyMove(a, b, next.Config)
	}
	if !reflect.DeepEqual(a.Infrastructure, b.Infrastructure) {
		return nil, config.ErrMaintenance
	}
	if !slices.Equal(p.Services, previous.Services) {
		return previewPoolMove(a, b, old.Config, next.Config)
	}
	changed := []string{}
	if config.S3Changed(old, next) {
		changed = append(changed, "storage-init")
	}
	for _, name := range p.Services {
		prior, desired := a.Services[name], b.Services[name]
		if prior["image"] != desired["image"] {
			return nil, errors.New("use upgrade to change service images")
		}
		for _, key := range []string{"volumes", "networks", "ports", "network_mode", "user", "extra_hosts"} {
			if !reflect.DeepEqual(prior[key], desired[key]) {
				return nil, fmt.Errorf("%s: %w", name, config.ErrMaintenance)
			}
		}
		modified := !reflect.DeepEqual(prior, desired)
		refs, _ := desired["secrets"].([]any)
		for _, v := range refs {
			ref, ok := v.(string)
			if !ok || next.Secrets[ref] == "" {
				return nil, errors.New("unresolved credential mount")
			}
			modified = modified || old.Secrets[ref] != next.Secrets[ref]
		}
		if !modified {
			continue
		}
		switch name {
		case "preflight", "migrate", "storage-init":
			continue
		case "api", "scheduler", "gateway", "public", "photodna", "worker":
		default:
			if !strings.HasPrefix(name, "worker-") {
				return nil, fmt.Errorf("%s: %w", name, config.ErrMaintenance)
			}
		}
		changed = append(changed, name)
	}
	return changed, nil
}

func (p *Project) applySettings(ctx context.Context, changed []string) error {
	var workers []string
	for _, name := range changed {
		if name == "worker" || strings.HasPrefix(name, "worker-") {
			workers = append(workers, name)
		}
	}
	for _, group := range [][]string{{"photodna"}, workers, {"api"}, {"gateway"}, {"public"}, {"scheduler"}} {
		args := []string{"up", "-d", "--no-deps", "--force-recreate", "--wait", "--wait-timeout", "300"}
		count := len(args)
		for _, name := range group {
			if slices.Contains(changed, name) {
				args = append(args, name)
			}
		}
		if len(args) == count {
			continue
		}
		if err := p.run(ctx, "settings rollout", args...); err != nil {
			return err
		}
		if len(workers) > 0 && group[0] == workers[0] {
			if err := p.requireHealthy(ctx); err != nil {
				return err
			}
		}
	}
	if !p.Ready(ctx) {
		return errors.New("API did not become ready after settings rollout")
	}
	return p.requireHealthy(ctx)
}

// Reconfigure runs under config.WithSnapshot. Reopen both content-addressed
// releases immediately before use so an edited plan cannot reach Docker.
func (p *Project) Reconfigure(ctx context.Context, previous Project, record config.Deployment) error {
	path := p.configPath
	before, err := config.ReadDeployment(path, false)
	if err != nil || before == nil || before.Project != previous.Name || before.Digest != previous.Digest || before.Revision != previous.revisionID || before.Version != record.Version || record.Digest != p.Digest || record.Project != p.Name || record.Revision != p.revisionID || record.Phase != "" && record.Phase != "settings" {
		return errors.New("select unchanged installed release and saved settings")
	}
	pending, err := config.ReadDeployment(path, true)
	resume := record.Phase == "settings"
	if err != nil || resume != (pending != nil) || resume && *pending != record {
		return errors.New("resolve interrupted operation before applying settings")
	}
	old, err := Installed(path, *before)
	if err != nil {
		return err
	}
	record.Phase = ""
	target, err := Installed(path, record)
	if err != nil {
		return err
	}
	changed, err := target.PreviewChanges(*old)
	if err != nil {
		return err
	}
	moving := !slices.Equal(target.Services, old.Services)
	if moving && !resume {
		if err = target.checkPoolNames(ctx, old); err != nil {
			return err
		}
		if slices.Contains(old.Services, "worker") {
			if err = config.CheckRouteActivity(ctx, old.Probe); err != nil {
				return errors.Join(config.ErrPreflight, err)
			}
		}
	}
	if err = target.Check(ctx); err != nil {
		return err
	}
	if slices.Contains(changed, "storage-init") {
		if err = target.run(ctx, "external storage check", "run", "--no-deps", "--rm", "-T", "storage-init", "python", "-c", config.VerifyS3); err != nil {
			return errors.Join(config.ErrPreflight, err)
		}
	}
	if resume {
		if err = old.requireActiveAPI(ctx); err != nil {
			return err
		}
	} else if !old.Ready(ctx) {
		return errors.New("source API unavailable")
	} else if err = old.requireHealthy(ctx); err != nil {
		return err
	}
	if len(changed) == 0 {
		return record.Record(path)
	}
	record.Phase = "settings"
	if err = record.Record(path); err != nil {
		return err
	}
	apply := func(op context.Context, to, from *Project) error {
		if moving {
			if slices.Contains(old.Services, "worker") {
				return to.moveLegacy(op, from, to == old)
			}
			return to.movePools(op, from)
		}
		return to.applySettings(op, changed)
	}
	if err = apply(ctx, target, old); err != nil {
		timeout := 10 * time.Minute
		if moving && slices.Contains(old.Services, "worker") {
			timeout = 30 * time.Minute
		}
		op, cancel := context.WithTimeout(context.WithoutCancel(ctx), timeout)
		defer cancel()
		if recovery := apply(op, old, target); recovery != nil {
			return errors.Join(err, fmt.Errorf("previous settings recovery failed: %w", recovery))
		}
		return config.Restored(err, before.Record(path))
	}
	record.Phase = ""
	return record.Record(path)
}

func releaseFiles(dir, digest string) (map[string][]byte, error) {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return nil, err
	}
	files := map[string][]byte{}
	for _, e := range entries {
		data, err := readFile(filepath.Join(dir, e.Name()))
		if err != nil {
			return nil, errors.New("unsafe staged Compose asset")
		}
		files[e.Name()] = data
	}
	if filesDigest(files, false) != digest {
		return nil, errors.New("staged Compose assets changed")
	}
	return files, nil
}

// CheckLayout rejects edits requiring service, volume or edge changes
// before publishing a draft. Public TLS can also be selected by a CLI flag.
func CheckLayout(path string, d config.Deployment, a, b map[string]string) error {
	prior, desired := builder{values: a}, builder{values: b}
	for _, key := range []string{"KAEDE_VOICE_ENABLED", "KAEDE_OBSERVABILITY_ENABLED", "KAEDE_MEDIA_STICKER_BACKGROUND_REMOVAL_ENABLED", "KAEDE_PUSH_RELAY_SERVICE_ENABLED"} {
		if (a[key] == "true") != (b[key] == "true") {
			return errors.New(key + " changes the installed service layout")
		}
	}
	if prior.bundledSearch() != desired.bundledSearch() {
		return errors.New("changing bundled search requires a service migration")
	}
	if a["KAEDE_VOICE_ENABLED"] == "true" {
		for _, key := range []string{"LIVEKIT_CONTROL_PORT", "LIVEKIT_RTC_TCP_PORT", "LIVEKIT_RTC_UDP_PORT", "LIVEKIT_TURN_CERT_PATH", "LIVEKIT_TURN_KEY_PATH"} {
			if a[key] != b[key] {
				return errors.New(key + " changes the installed voice service")
			}
		}
	}
	if a["KAEDE_MEDIA_MAX_ATTACHMENT_BYTES"] != b["KAEDE_MEDIA_MAX_ATTACHMENT_BYTES"] || a["KAEDE_CADDY_HOST_PORT"] != b["KAEDE_CADDY_HOST_PORT"] {
		installed, err := Installed(path, d)
		if err != nil {
			return err
		}
		if slices.Contains(installed.Services, "tls") {
			if a["KAEDE_MEDIA_MAX_ATTACHMENT_BYTES"] != b["KAEDE_MEDIA_MAX_ATTACHMENT_BYTES"] {
				return errors.New("the public HTTPS upload limit requires an edge migration")
			}
		} else if a["KAEDE_CADDY_HOST_PORT"] != b["KAEDE_CADDY_HOST_PORT"] {
			return errors.New("changing the installed edge port requires a service migration")
		}
	}
	return nil
}
