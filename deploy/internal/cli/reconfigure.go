package cli

import (
	"context"
	"encoding/json"
	"errors"

	"github.com/spf13/cobra"

	"github.com/CookieNom/KaedeChat/deploy/internal/adoption"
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

func (f *targetFlags) bindHandover(cmd *cobra.Command) {
	cmd.Flags().BoolVar(&f.nativeSecrets, "native-secrets", false, "explicitly switch a deployed Infisical installation to native Secrets")
}

func (f *targetFlags) pinMapping(d *config.Deployment) error {
	f.mapping = ""
	if f.nativeSecrets {
		if d == nil || d.Infisical == "" || f.infisical != "" || f.cluster == "" {
			return errors.New("--native-secrets requires an installed Infisical mapping, a cluster and no --infisical")
		}
		return nil
	}
	if f.infisical != "" {
		spec, err := kubernetes.LoadInfisical(f.infisical)
		if err != nil {
			return err
		}
		raw, err := json.Marshal(spec)
		if err != nil {
			return err
		}
		f.mapping = string(raw)
	} else if d != nil && d.Infisical != "" {
		return errors.New("provide --infisical or request a handover with --native-secrets")
	}
	return nil
}

func (o *options) previousSettings(f *targetFlags, s *config.Snapshot) (*config.Deployment, *config.Snapshot, error) {
	d, err := config.ReadDeployment(o.path, false)
	if err != nil {
		return nil, nil, err
	}
	if err = f.pinMapping(d); err != nil {
		return nil, nil, err
	}
	if d == nil || s.Revision == d.Revision && d.Infisical == f.mapping && !s.Modified() {
		if f.resumeSettings {
			return nil, nil, config.ErrRecovery
		}
		return d, nil, nil
	}
	if d.Profile != s.Config.Profile || d.Version != f.installedVersion() {
		return nil, nil, errors.New("apply settings separately from release or profile changes")
	}
	if p, e := config.ReadDeployment(o.path, true); e != nil || (p != nil) != f.resumeSettings {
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

func (f targetFlags) previousInventory(ctx context.Context, path string, desired *kubernetes.Client, s *config.Snapshot, images map[string]string, d *config.Deployment) ([]kubernetes.Object, error) {
	// A mutable operator file can already describe the next revision.
	// Pre-mapping records may instead be re-pinned with the original
	// operator file, but only if it reproduces the exact deployed digest.
	supplied := f.mapping
	f.infisical, f.mapping = "", d.Infisical
	client, items, err := f.kubernetes(ctx, s, images)
	if err != nil {
		return nil, err
	}
	hash, err := kubernetes.Fingerprint(items)
	if err == nil && hash != d.Digest && d.Infisical == "" && supplied != "" {
		f.mapping = supplied
		client, items, err = f.kubernetes(ctx, s, images)
		if err != nil {
			return nil, err
		}
		hash, err = kubernetes.Fingerprint(items)
	}
	// An edit cannot carry a new renderer or a different image set into
	// service. Those changes require a separate release transition.
	if err != nil || client == nil || client.Identity() != d.Project || hash != d.Digest {
		return nil, errors.New("previous release inventory mismatch")
	}
	if err = desired.PreviousBindings(client); err != nil {
		return nil, err
	}
	return config.InstalledInventory(path, d.Digest, items)
}

func (o *options) applySettings(ctx context.Context, client *kubernetes.Client, f targetFlags, images map[string]string, old, next *config.Snapshot, items []kubernetes.Object, before, after config.Deployment) error {
	previous, err := f.previousInventory(ctx, o.path, client, old, images, &before)
	if err != nil {
		return err
	}
	if after.Project != before.Project {
		return errors.New("target changed during planning")
	}
	if err = config.SaveInventory(o.path, before.Digest, previous); err != nil {
		return err
	}
	if config.NamedPoolChange(old.Config, next.Config) {
		return client.MovePools(ctx, previous, items, old.Config, next.Config, before, after, func(_ context.Context, d config.Deployment) error { return d.Record(o.path) })
	}
	return client.Upgrade(ctx, previous, items, before, after, &release.Manifest{Images: images}, kubernetes.UpgradeOptions{CheckS3: config.S3Changed(old, next), CheckBroker: config.BrokerChanged(old, next)}, func(_ context.Context, d config.Deployment) error { return d.Record(o.path) })
}

// Check against the installed settings even if the operator has already
// staged several unrelated edits. The renderer still verifies the final diff.
func (o *options) checkEdit(next *config.Snapshot) error {
	d, err := config.ReadDeployment(o.path, false)
	if err != nil || d == nil {
		return err
	}
	if op, err := config.ReadDeployment(o.path, true); err != nil || op != nil {
		return config.ErrRecovery
	}
	if adoption.Adopted(d) {
		return errors.New("convert the adopted installation before changing its settings")
	}
	old, err := config.SavedRevision(o.path, d.Revision)
	if err != nil {
		return err
	}
	if err = config.CompatibleSettings(old, next); err != nil {
		return err
	}
	if d.Profile != "community" {
		return nil
	}
	return compose.CheckLayout(o.path, *d, old.Config.Settings, next.Config.Settings)
}
