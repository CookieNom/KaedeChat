package cli

import (
	"context"
	"errors"

	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
)

func (f targetFlags) installedVersion() string {
	if f.local != "" {
		return "local"
	}
	return f.version
}

func (o *options) previousSettings(f targetFlags, s *config.Snapshot) (*config.Deployment, *config.Snapshot, error) {
	d, err := config.ReadDeployment(o.path, false)
	if err != nil || d == nil || s.Revision == d.Revision {
		return d, nil, err
	}
	if d.Profile != s.Config.Profile || d.Version != f.installedVersion() {
		return nil, nil, errors.New("apply settings separately from release or profile changes")
	}
	if p, e := config.ReadDeployment(o.path, true); e != nil || p != nil {
		return nil, nil, errors.New("reconcile the interrupted operation before applying edits")
	}
	old, err := config.SavedRevision(o.path, d.Revision)
	if err != nil {
		return nil, nil, err
	}
	if err = config.CompatibleSettings(old, s); err != nil {
		return nil, nil, err
	}
	return d, old, nil
}

func (f targetFlags) community(path string, images map[string]string) compose.Options {
	return compose.Options{ConfigPath: path, Images: images, SubnetPool: f.subnets, PublicTLS: f.publicTLS, EdgePort: f.port, DockerGateway: f.gateway, AllowLocalImages: f.local != ""}
}

func (f targetFlags) previousInventory(ctx context.Context, s *config.Snapshot, images map[string]string, d *config.Deployment) ([]kubernetes.Object, error) {
	client, items, err := f.kubernetes(ctx, s, images)
	if err != nil {
		return nil, err
	}
	hash, err := kubernetes.Fingerprint(items)
	if err != nil || client == nil || client.Identity() != d.Project || hash != d.Digest {
		return nil, errors.New("previous release inventory mismatch")
	}
	return items, nil
}

func (o *options) applySettings(ctx context.Context, client *kubernetes.Client, f targetFlags, images map[string]string, old *config.Snapshot, items []kubernetes.Object, before, after config.Deployment) error {
	previous, err := f.previousInventory(ctx, old, images, &before)
	if err != nil {
		return err
	}
	if after.Project != before.Project {
		return errors.New("target changed during planning")
	}
	return client.Upgrade(ctx, previous, items, before, after, &release.Manifest{Images: images}, nil, false, func(_ context.Context, d config.Deployment) error { return d.Record(o.path) })
}
