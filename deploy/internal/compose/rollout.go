package compose

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"path/filepath"
	"regexp"
	"slices"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func Installed(path string, d config.Deployment) (*Project, error) {
	if d.Profile != "community" || !projectName.MatchString(d.Project) || !revision.MatchString(d.Revision) || !regexp.MustCompile("^[a-f0-9]{64}$").MatchString(d.Digest) {
		return nil, errors.New("invalid saved Compose release")
	}
	root := filepath.Join(filepath.Dir(path), ".kaede")
	id, err := readFile(filepath.Join(root, "state", "project"))
	if err != nil || string(id) != d.Project {
		return nil, errors.New("project identity changed")
	}
	file := filepath.Join(root, "releases", d.Revision+"-"+d.Digest, "compose.yaml")
	if _, err = readFile(file); err != nil {
		return nil, err
	}
	return &Project{Name: d.Project, File: file, Digest: d.Digest}, nil
}

func (p *Project) run(ctx context.Context, phase string, args ...string) error {
	op, cancel := context.WithTimeout(ctx, 15*time.Minute)
	defer cancel()
	if err := p.Command(op, args...).Run(); err != nil {
		return fmt.Errorf("Compose %s failed, inspect %s with docker compose ps", phase, p.Name)
	}
	return nil
}

func (p *Project) Check(ctx context.Context) error {
	if err := p.run(ctx, "validation", "--profile", "jobs", "config", "--quiet"); err != nil {
		return err
	}
	return p.run(ctx, "preflight", "run", "--no-deps", "--rm", "-T", "preflight")
}

func (p *Project) Probe(ctx context.Context, command string) (json.RawMessage, error) {
	switch command {
	case "replica-usage", "worker-status", "scanner-status", "monitoring-status":
	default:
		return nil, errors.New("unknown diagnostic")
	}
	op, cancel := context.WithTimeout(ctx, 45*time.Second)
	defer cancel()
	result, err := p.Command(op, "exec", "-T", "api", "kaede", command).Output()
	// Health commands may return useful JSON with a failing exit status.
	if !json.Valid(result) || len(result) > 8<<20 {
		return nil, fmt.Errorf("%s unavailable", command)
	}
	return json.RawMessage(result), err
}

func (p *Project) start(ctx context.Context, services ...string) error {
	args := []string{"up", "-d", "--wait", "--wait-timeout", "300", "--no-deps"}
	for _, s := range services {
		if slices.Contains(p.Services, s) {
			args = append(args, s)
		}
	}
	if len(args) == 6 {
		return errors.New("empty service group")
	}
	return p.run(ctx, "startup", args...)
}

// Install initializes a fresh project. Retry only the exact staged revision,
// without tearing down data or recreating credentials after interruption.
func (p *Project) Install(ctx context.Context, path string, d config.Deployment, local bool) error {
	previous, err := config.ReadDeployment(path, false)
	if err != nil {
		return err
	}
	pending, err := config.ReadDeployment(path, true)
	if err != nil {
		return err
	}
	if pending != nil {
		pending.Phase = ""
		if *pending != d {
			return errors.New("finish or recover the interrupted release first")
		}
	}
	if previous != nil {
		if *previous != d {
			return errors.New("existing deployment requires upgrade and backup checks")
		}
		// Only verify the live application. Never turn a second init into a reset.
		if err = p.run(ctx, "readiness", "exec", "-T", "api", "python", "-c", apiReady); err != nil {
			return err
		}
		if err = p.requireHealthy(ctx); err != nil {
			return err
		}
		if pending != nil {
			return d.Record(path)
		}
		return nil
	}
	if pending == nil {
		out, err := p.Command(ctx, "ps", "--all", "--quiet").Output()
		if err != nil || len(out) != 0 {
			return errors.New("could not establish an empty Compose project")
		}
	}
	checkpoint := func(phase string) error { d.Phase = phase; return d.Record(path) }
	if err = checkpoint("preflight"); err != nil {
		return err
	}
	if !local {
		if err = p.run(ctx, "pull", "--profile", "jobs", "pull", "--policy", "missing"); err != nil {
			return err
		}
	}
	if err = p.Check(ctx); err != nil {
		return err
	}
	if err = checkpoint("storage"); err != nil {
		return err
	}
	if err = p.start(ctx, "postgres", "dragonfly", "garage", "meilisearch", "clamav", "capacity"); err != nil {
		return err
	}
	for _, job := range []string{"storage-init", "migrate"} {
		if err = checkpoint(job); err != nil {
			return err
		}
		if err = p.run(ctx, job, "run", "--no-deps", "--rm", "-T", job); err != nil {
			return err
		}
	}
	if err = checkpoint("application"); err != nil {
		return err
	}
	var app []string
	for _, name := range p.Services {
		switch name {
		case "preflight", "migrate", "storage-init", "postgres", "dragonfly", "garage", "meilisearch", "clamav", "capacity", "caddy", "tls", "limits":
			continue
		}
		app = append(app, name)
	}
	if err = p.start(ctx, app...); err != nil {
		return err
	}
	if err = p.run(ctx, "readiness", "exec", "-T", "api", "python", "-c", apiReady); err != nil {
		return err
	}
	if err = p.requireHealthy(ctx); err != nil {
		return err
	}
	if err = checkpoint("edge"); err != nil {
		return err
	}
	if err = p.start(ctx, "caddy", "limits", "tls"); err != nil {
		return err
	}
	return checkpoint("")
}

const apiReady = "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/ready',timeout=5).read()"

func (p *Project) Ready(ctx context.Context) bool {
	op, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	return p.Command(op, "exec", "-T", "api", "python", "-c", apiReady).Run() == nil
}

// The bundled scanner may finish fetching signatures before clamd has
// created its socket. A stale in-memory database then needs one reload.
func (p *Project) requireHealthy(ctx context.Context) error {
	op, cancel := context.WithTimeout(ctx, 2*time.Minute)
	defer cancel()
	checks := []string{"worker-status", "scanner-status"}
	if slices.Contains(p.Services, "prometheus") {
		checks = append(checks, "monitoring-status")
	}
	for _, check := range checks {
		reloaded := false
		for {
			data, err := p.Probe(op, check)
			if err == nil {
				break
			}
			if check == "scanner-status" && !reloaded {
				var state struct{ Signatures string }
				if json.Unmarshal(data, &state) == nil && state.Signatures == "stale" {
					if err := p.run(op, "scanner reload", "exec", "-T", "clamav", "clamdscan", "--reload"); err != nil {
						return err
					}
					reloaded = true
				}
			}
			select {
			case <-op.Done():
				return fmt.Errorf("%s failed readiness checks, inspect the service before retrying", check)
			case <-time.After(5 * time.Second):
			}
		}
	}
	return nil
}
