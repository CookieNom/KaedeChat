package compose

import (
	"context"
	"errors"
	"maps"
	"reflect"
	"slices"
	"strings"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

// Only the per-worker outbound networks created by Docker can coexist
// during this change. A custom subnet can overlap the active network.
func withoutWorkerNetworks(m model) object {
	infra := maps.Clone(m.Infrastructure)
	networks, _ := infra["networks"].(object)
	networks = maps.Clone(networks)
	for name, network := range networks {
		if name != "out-worker" && !strings.HasPrefix(name, "out-worker-") {
			continue
		}
		if m.Services[strings.TrimPrefix(name, "out-")] != nil && reflect.DeepEqual(network, object{"internal": false}) {
			delete(networks, name)
		}
	}
	infra["networks"] = networks
	return infra
}

func previewLegacyMove(old, next model, cfg *config.Config) ([]string, error) {
	if !reflect.DeepEqual(withoutWorkerNetworks(old), withoutWorkerNetworks(next)) {
		return nil, config.ErrMaintenance
	}
	image := old.Services["api"]["image"]
	if image == nil || old.Services["worker"]["image"] != image || next.Services["worker"] != nil {
		return nil, config.ErrMaintenance
	}
	var changed []string
	for _, name := range keys(next.Services) {
		svc := next.Services[name]
		if pool, ok := strings.CutPrefix(name, "worker-"); ok {
			if _, found := cfg.Workers[pool]; !found || svc["healthcheck"] == nil || svc["image"] != image {
				return nil, config.ErrMaintenance
			}
			changed = append(changed, name)
		}
	}
	if len(changed) != len(cfg.Workers) || len(next.Services) != len(old.Services)-1+len(changed) {
		return nil, config.ErrMaintenance
	}
	for _, name := range keys(old.Services) {
		if name == "worker" {
			continue
		}
		a, b := old.Services[name], next.Services[name]
		if b == nil {
			return nil, config.ErrMaintenance
		}
		publisher := name == "api" || name == "gateway" || name == "scheduler"
		if !publisher && reflect.DeepEqual(a, b) {
			continue
		}
		if !publisher && !slices.Contains([]string{"migrate", "storage-init", "preflight"}, name) {
			return nil, config.ErrMaintenance
		}
		clean := maps.Clone(b)
		env, _ := b["environment"].(object)
		env = maps.Clone(env)
		if publisher && (env["KAEDE_TASK_ROUTES"] != "roles" || env["KAEDE_TASK_ENABLED_ROLES"] == nil) {
			return nil, config.ErrMaintenance
		}
		delete(env, "KAEDE_TASK_ROUTES")
		delete(env, "KAEDE_TASK_ENABLED_ROLES")
		clean["environment"] = env
		if !reflect.DeepEqual(a, clean) {
			return nil, config.ErrMaintenance
		}
	}
	return append(changed, "api", "gateway", "scheduler", "worker"), nil
}

func (p *Project) startDrainer(ctx context.Context) error {
	op, cancel := context.WithTimeout(ctx, 7*time.Minute)
	defer cancel()
	cmd := p.Command(op, "--file", "-", "up", "-d", "--wait", "--wait-timeout", "300", "--no-deps", "worker")
	cmd.Stdin = strings.NewReader(`{"services":{"worker":{"environment":{"KAEDE_TASK_ROUTES":"roles","KAEDE_WORKER_DRAIN_LEGACY":"true"}}}}`)
	if err := cmd.Run(); err != nil {
		return errors.New("combined worker could not start draining the original queue")
	}
	return nil
}

func (p *Project) moveLegacy(ctx context.Context, from *Project, rollback bool) error {
	added, retiring := p.newPools(from), from.newPools(p)
	if len(added) == 0 || len(retiring) == 0 {
		return config.ErrMaintenance
	}
	if err := p.start(ctx, added...); err != nil {
		return err
	}
	if !rollback {
		if err := p.verifyPools(ctx); err != nil {
			return err
		}
		if err := from.startDrainer(ctx); err != nil {
			return err
		}
	}
	if err := p.start(ctx, "api", "gateway"); err != nil {
		return err
	}
	if err := from.run(ctx, "stop old scheduler", "stop", "--timeout", "120", "scheduler"); err != nil {
		return err
	}
	if err := p.start(ctx, "scheduler"); err != nil {
		return err
	}
	if err := config.AwaitDrain(ctx, p.Probe, rollback); err != nil {
		return err
	}
	if err := p.verifyPools(ctx); err != nil {
		return err
	}
	if err := from.run(ctx, "stop drained workers", append([]string{"stop", "--timeout", "120"}, retiring...)...); err != nil {
		return err
	}
	if err := config.ConfirmDrain(ctx, p.Probe, rollback); err != nil {
		return errors.Join(err, from.start(ctx, retiring...))
	}
	if err := p.verifyPools(ctx); err != nil {
		return err
	}
	return from.run(ctx, "remove drained workers", append([]string{"rm", "--force"}, retiring...)...)
}
