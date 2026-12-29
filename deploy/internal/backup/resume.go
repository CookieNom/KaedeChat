package backup

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

// Keep the restart record separate from backup status. A scheduled retry
// after a crash or move must not erase the list of previously active services.
type communityFence struct {
	Deployment config.Deployment
	Active     []string
}

func fencePath(path string) string {
	return filepath.Join(filepath.Dir(statusPath(path)), "community-fence.json")
}

func saveFence(path string, d config.Deployment, active []string) error {
	if !slices.Contains(active, "api") {
		return nil
	}
	// A retry can see the API and edge running after only a partial restart.
	// Do not replace the recovery record with a smaller set of services.
	raw, err := config.ReadPrivate(fencePath(path))
	if err == nil {
		var prior communityFence
		if json.Unmarshal(raw, &prior) != nil {
			return errors.New("invalid Community backup restart record")
		}
		if prior.Deployment == d {
			for _, name := range prior.Active {
				if !slices.Contains(active, name) {
					return errors.New("previous Community backup restart incomplete, check service status and run backup resume-community with the destination fenced")
				}
			}
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	file, err := os.CreateTemp(filepath.Dir(statusPath(path)), ".fence-*")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	err = json.NewEncoder(file).Encode(communityFence{d, active})
	if err == nil {
		err = file.Sync()
	}
	if err = errors.Join(err, file.Close()); err != nil {
		return err
	}
	return os.Rename(file.Name(), fencePath(path))
}

func (p project) resumeSource(active []string) error {
	var writers, edge []string
	if !slices.Contains(active, "api") {
		return errors.New("no active API recorded before capture")
	}
	for _, name := range active {
		if !slices.Contains(p.Services, name) {
			return errors.New("recorded service missing from the installed release")
		}
		switch name {
		case "caddy", "limits", "tls":
			edge = append(edge, name)
		case "api", "gateway", "public", "scheduler", "worker", "photodna", "capacity", "livekit", "frontend":
			writers = append(writers, name)
		default:
			if !strings.HasPrefix(name, "worker-") {
				return errors.New("unexpected service in backup record")
			}
			writers = append(writers, name)
		}
	}
	if _, err := p.running(); err != nil {
		return err
	}
	if err := p.restart(writers); err != nil {
		return err
	}
	if len(edge) > 0 {
		return p.restart(edge)
	}
	return nil
}

func ResumeCommunity(ctx context.Context, path string) error {
	return config.WithDeployedSnapshot(path, func(_ *config.Snapshot) error {
		d, err := config.ReadDeployment(path, false)
		if err != nil || d == nil || d.Profile != "community" {
			return errors.New("select an installed Community source")
		}
		raw, err := config.ReadPrivate(fencePath(path))
		var fence communityFence
		if err != nil || json.Unmarshal(raw, &fence) != nil || fence.Deployment != *d {
			return errors.New("no matching Community backup record for this release")
		}
		installed, err := compose.Installed(path, *d)
		if err != nil {
			return err
		}
		if err = (project{installed, ctx}).resumeSource(fence.Active); err != nil {
			return err
		}
		return os.Remove(fencePath(path))
	})
}
