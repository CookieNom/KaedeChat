package compose

import (
	"bytes"
	"context"
	"errors"
	"slices"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
)

type Maintenance struct {
	Source, Target    *release.Manifest
	Previous, Desired *Project
	Before, After     config.Deployment
	Baseline          []byte
	Rollback          bool
}

// Prepare pulls and validates the exact staged candidate while the previous
// application is still serving. No jobs here may mutate the database.
func (m Maintenance) Prepare(ctx context.Context) error {
	p := m.Desired
	if p.Name != m.Before.Project || p.Name != m.Previous.Name || p.Digest != m.After.Digest || m.Previous.Digest != m.Before.Digest || m.Before.Revision != m.After.Revision || !slices.Equal(p.Services, m.Previous.Services) {
		return errors.New("maintenance project mismatch")
	}
	if err := release.MaintenanceTransition(m.Source, m.Target, m.Rollback); err != nil {
		return err
	}
	if err := p.run(ctx, "pull", "--profile", "jobs", "pull", "--policy", "missing"); err != nil {
		return err
	}
	if err := p.Check(ctx); err != nil {
		return err
	}
	if m.Rollback {
		return m.Previous.requireActiveAPI(ctx)
	}
	if !m.Previous.Ready(ctx) {
		return errors.New("source API unavailable")
	}
	op, cancel := context.WithTimeout(ctx, time.Minute)
	defer cancel()
	cmd := p.Command(op, "run", "--rm", "--no-deps", "-T", "preflight", "kaede", "migration-plan")
	cmd.Stdin = bytes.NewReader(m.Baseline)
	report, err := cmd.Output()
	if err != nil {
		return errors.New("maintenance analysis unavailable")
	}
	return m.Target.CheckMaintenance(m.Source, m.Baseline, report)
}

// Apply is called only after stopped-writer capture and offline verification.
// From this checkpoint onward, never restart the prior schema's writers.
func (m Maintenance) Apply(ctx context.Context, path string) (result error) {
	after := m.After
	after.Phase = "maintenance"
	if err := after.Record(path); err != nil {
		return err
	}
	p := m.Desired
	if !m.Rollback {
		cmd, err := m.Target.MaintenanceCommand(m.Source, m.Baseline)
		if err != nil {
			return errors.Join(config.ErrRecovery, err)
		}
		if err = p.run(ctx, "maintenance migration", append([]string{"run", "--rm", "--no-deps", "-T", "migrate"}, cmd...)...); err != nil {
			return errors.Join(config.ErrRecovery, err)
		}
	}
	defer func() {
		if result != nil {
			result = errors.Join(config.ErrRecovery, result, p.fenceApplication(ctx))
		}
	}()
	if err := p.start(ctx, "capacity"); err != nil {
		return err
	}
	if err := p.activate(ctx, nil); err != nil {
		return err
	}
	after.Phase = ""
	return after.Record(path)
}
