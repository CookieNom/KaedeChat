package compose

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
)

func (p *Project) switchApplication(ctx context.Context) error {
	var workers []string
	for _, name := range p.Services {
		if name == "worker" || strings.HasPrefix(name, "worker-") {
			workers = append(workers, name)
		}
	}
	for _, group := range [][]string{{"capacity", "photodna"}, workers, {"api"}, {"gateway"}, {"scheduler"}, {"frontend"}} {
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

// Upgrade changes application images only. Both projects have been recreated
// from signed image maps against the exact same saved settings. A failed
// migration never starts a new writer or attempts to downgrade the database.
func (p *Project) Upgrade(ctx context.Context, path string, old *Project, before, after config.Deployment, target *release.Manifest, baseline []byte, rollback bool) error {
	if old.Name != p.Name || old.Name != before.Project || old.Digest != before.Digest || !slices.Equal(old.Services, p.Services) || before.Revision != after.Revision {
		return errors.New("source release or topology does not match the installed Community project")
	}
	if err := p.run(ctx, "pull", "--profile", "jobs", "pull", "--policy", "missing"); err != nil {
		return err
	}
	if err := p.Check(ctx); err != nil {
		return err
	}
	if rollback {
		// Preserve intentional shutdowns, including backup handoffs, while
		// allowing a running but unready application to be replaced.
		op, cancel := context.WithTimeout(ctx, 15*time.Second)
		defer cancel()
		active, err := old.Command(op, "ps", "--status", "running", "--status", "restarting", "--services", "api").Output()
		if err != nil || strings.TrimSpace(string(active)) != "api" {
			return errors.New("check that the installed API is active before rollback")
		}
	} else if !old.Ready(ctx) {
		return errors.New("source application unavailable")
	}
	if !rollback {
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
	after.Phase = "application"
	if err := after.Record(path); err != nil {
		return err
	}
	if err := p.switchApplication(ctx); err != nil {
		if recoverErr := old.switchApplication(ctx); recoverErr != nil {
			return errors.Join(err, fmt.Errorf("previous application recovery failed: %w", recoverErr))
		}
		return config.Restored(err, before.Record(path))
	}
	after.Phase = ""
	return after.Record(path)
}
