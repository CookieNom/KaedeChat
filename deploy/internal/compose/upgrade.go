package compose

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
	"go.yaml.in/yaml/v3"
)

// StageApplication preserves the installed template and its companion files.
// Only signed application and scanner image references may change. In particular,
// a new installer must not silently replace edge rules or storage options.
func (p *Project) StageApplication(source, target map[string]string) (*Project, error) {
	return p.stageImages(source, target, false, true)
}

// StageMaintenance also permits reviewed edge image updates, preserving
// the installed listener configuration and all storage images.
func (p *Project) StageMaintenance(source, target map[string]string) (*Project, error) {
	return p.stageImages(source, target, true, true)
}

func (p *Project) PreviewImages(source, target map[string]string, maintenance bool) (*Project, error) {
	return p.stageImages(source, target, maintenance, false)
}

func (p *Project) stageImages(source, target map[string]string, maintenance, persist bool) (*Project, error) {
	dir := filepath.Dir(p.File)
	files, err := releaseFiles(dir, p.Digest)
	if err != nil {
		return nil, err
	}
	var doc object
	if err = yaml.Unmarshal(files["compose.yaml"], &doc); err != nil {
		return nil, err
	}
	services, ok := doc["services"].(object)
	if !ok || !slices.Equal(keys(services), p.Services) {
		return nil, errors.New("invalid installed service inventory")
	}
	for name, item := range services {
		svc, ok := item.(object)
		role := name
		switch name {
		case "capacity", "api", "gateway", "public", "scheduler", "preflight", "migrate", "storage-init", "photodna", "worker":
			role = "backend"
		case "tls":
			role = "caddy"
		case "limits":
			role = "nginx"
		default:
			if strings.HasPrefix(name, "worker-") {
				role = "backend"
			}
		}
		if !ok || !pinned.MatchString(source[role]) || svc["image"] != source[role] || !pinned.MatchString(target[role]) || svc["pull_policy"] == "never" {
			return nil, fmt.Errorf("installed service %s does not match the signed release", name)
		}
		if role != "backend" && role != "frontend" && role != "clamav" && !(maintenance && (role == "caddy" || role == "nginx")) && target[role] != source[role] {
			return nil, config.ErrMaintenance
		}
		svc["image"] = target[role]
	}
	data, err := yaml.Marshal(doc)
	if err != nil {
		return nil, err
	}
	files["compose.yaml"] = data
	next := *p
	next.YAML = data
	next.Digest = filesDigest(files, false)
	next.File = filepath.Join(filepath.Dir(dir), p.revisionID+"-"+next.Digest, "compose.yaml")
	if !persist {
		return &next, nil
	}
	return stageRelease(&next, files)
}

func (p *Project) verifyStorage(ctx context.Context) error {
	return p.run(ctx, "media bucket access check", "run", "--no-deps", "--rm", "-T", "storage-init", "python", "-c", config.VerifyS3)
}

func (p *Project) switchApplication(ctx context.Context) error {
	var workers []string
	for _, name := range p.Services {
		if name == "worker" || strings.HasPrefix(name, "worker-") {
			workers = append(workers, name)
		}
	}
	for _, group := range [][]string{{"capacity", "photodna", "clamav"}, workers, {"api"}, {"gateway"}, {"public"}, {"scheduler"}, {"frontend"}} {
		if !slices.ContainsFunc(group, func(name string) bool { return slices.Contains(p.Services, name) }) {
			continue
		}
		if err := p.start(ctx, group...); err != nil {
			return err
		}
	}
	if !p.Ready(ctx) {
		return errors.New("application readiness failed")
	}
	return p.requireHealthy(ctx)
}

func (old *Project) requireActiveAPI(ctx context.Context) error {
	// Preserve intentional shutdowns, including backup handoffs, while
	// allowing a running but unready application to be replaced.
	op, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	active, err := old.Command(op, "ps", "--status", "running", "--status", "restarting", "--services", "api").Output()
	if err != nil || strings.TrimSpace(string(active)) != "api" {
		return errors.New("check that the installed API is active before switching releases")
	}
	return nil
}

// Upgrade changes application images only, preserving the verified project. A failed
// migration never starts a new writer or attempts to downgrade the database.
func (p *Project) Upgrade(ctx context.Context, path string, old *Project, before, after config.Deployment, target *release.Manifest, baseline []byte, rollback bool) error {
	if old.Name != p.Name || old.Name != before.Project || old.Digest != before.Digest || !slices.Equal(old.Services, p.Services) || before.Revision != after.Revision {
		return errors.New("source release or topology does not match the installed Community project")
	}
	if err := p.Check(ctx); err != nil {
		return err
	}
	// The application checkpoint is recorded only after migration success.
	// Reconcile a partial switch without attempting a second migration.
	resumeSwitch := after.Phase == "application"
	if rollback || resumeSwitch {
		if err := old.requireActiveAPI(ctx); err != nil {
			return err
		}
	} else if !old.Ready(ctx) {
		return errors.New("source application unavailable")
	}
	if !rollback && !resumeSwitch {
		op, cancel := context.WithTimeout(ctx, time.Minute)
		defer cancel()
		candidate := p.Command(op, "run", "--rm", "--no-deps", "-T", "preflight", "kaede", "migration-plan")
		candidate.Stdin = bytes.NewReader(baseline)
		data, err := candidate.Output()
		if err != nil {
			return errors.New("migration analysis unavailable")
		}
		if err = target.UpgradePath(before.Version, baseline, data); err != nil {
			return err
		}
		after.Phase = "online-migration"
		if err = after.Record(path); err != nil {
			return err
		}
		command, err := target.MigrationCommand(baseline)
		if err != nil {
			return err
		}
		args := append([]string{"run", "--rm", "--no-deps", "-T", "migrate"}, command...)
		if err = p.run(ctx, "migration", args...); err != nil {
			return err
		}
		if !old.Ready(ctx) {
			return errors.New("source failed readiness after migration, reconcile before changing services")
		}
	}
	if !rollback {
		if err := p.verifyStorage(ctx); err != nil {
			return err
		}
	}
	after.Phase = "application"
	if err := after.Record(path); err != nil {
		return err
	}
	if err := p.switchApplication(ctx); err != nil {
		recovery, cancel := context.WithTimeout(context.WithoutCancel(ctx), 10*time.Minute)
		defer cancel()
		if recoverErr := old.switchApplication(recovery); recoverErr != nil {
			return errors.Join(err, fmt.Errorf("previous application recovery failed: %w", recoverErr))
		}
		return config.Restored(err, before.Record(path))
	}
	after.Phase = ""
	return after.Record(path)
}
