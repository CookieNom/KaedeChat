package compose

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"reflect"
	"slices"
	"strings"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func previewPoolMove(a, b model, old, next *config.Config) ([]string, error) {
	// The models must differ only by complete, disjoint sets of worker
	// services running the installed backend. Existing services stay live.
	var changed []string
	for _, pair := range []struct {
		from, to model
		cfg      *config.Config
	}{{b, a, next}, {a, b, old}} {
		image := pair.from.Services["api"]["image"]
		if image == nil {
			return nil, config.ErrMaintenance
		}
		for _, name := range keys(pair.from.Services) {
			service := pair.from.Services[name]
			if keep, ok := pair.to.Services[name]; ok {
				if !reflect.DeepEqual(service, keep) {
					return nil, fmt.Errorf("%s changes during worker handover: %w", name, config.ErrMaintenance)
				}
				continue
			}
			pool, worker := strings.CutPrefix(name, "worker-")
			if _, ok := pair.cfg.Workers[pool]; !worker || !ok || service["image"] != image || service["healthcheck"] == nil {
				return nil, config.ErrMaintenance
			}
			changed = append(changed, name)
		}
	}
	return changed, nil
}

func (p *Project) newPools(old *Project) []string {
	var added []string
	for _, name := range p.Services {
		if (name == "worker" || strings.HasPrefix(name, "worker-")) && !slices.Contains(old.Services, name) {
			added = append(added, name)
		}
	}
	return added
}

func (p *Project) checkPoolNames(ctx context.Context, old *Project) error {
	added := p.newPools(old)
	if len(added) == 0 || len(old.newPools(p)) == 0 {
		return config.ErrMaintenance
	}
	op, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	out, err := p.Command(op, append([]string{"ps", "--all", "--quiet"}, added...)...).Output()
	if err != nil || len(bytes.TrimSpace(out)) != 0 {
		return errors.New("destination pool names must be unused in the Compose project")
	}
	return nil
}

func (p *Project) verifyPools(ctx context.Context) error {
	if err := p.CheckServices(ctx); err != nil {
		return err
	}
	snapshot, err := config.SavedRevision(p.configPath, p.revisionID)
	if err != nil {
		return err
	}
	raw, err := p.Probe(ctx, "worker-status")
	if err != nil {
		return err
	}
	return config.VerifyPoolLeases(snapshot.Config.Workers, raw)
}

// The reverse path uses the same order. Never remove a consumer until
// every role has a ready replacement on the existing consumer group.
func (p *Project) movePools(ctx context.Context, old *Project) error {
	added, retiring := p.newPools(old), old.newPools(p)
	if len(added) == 0 || len(retiring) == 0 {
		return config.ErrMaintenance
	}
	if err := p.start(ctx, added...); err != nil {
		return err
	}
	if err := p.verifyPools(ctx); err != nil {
		return err
	}
	if err := old.run(ctx, "stop retiring workers", append([]string{"stop", "--timeout", "120"}, retiring...)...); err != nil {
		return err
	}
	if err := p.verifyPools(ctx); err != nil {
		return err
	}
	return old.run(ctx, "remove retired workers", append([]string{"rm", "--force"}, retiring...)...)
}
