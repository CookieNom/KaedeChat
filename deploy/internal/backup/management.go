package backup

import (
	"context"
	"errors"
	"os"
	"path/filepath"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
	"github.com/CookieNom/KaedeChat/deploy/internal/render"
)

// RecoverManagement never loads a data component or switches workloads.
// The caller has authenticated the exact installed release and receipt hash.
func RecoverManagement(ctx context.Context, archive, identity, expected, path string, m *release.Manifest, c *kubernetes.Client) error {
	parent := filepath.Dir(path)
	if _, err := os.Lstat(parent); !os.IsNotExist(err) || c == nil || m == nil || expected == "" {
		return errors.New("require a new management directory, trusted receipt hash, signed release and pinned Kubernetes cluster")
	}
	set, err := readSet(archive, identity, "")
	if err != nil {
		return err
	}
	if set.SHA256 != expected {
		return errors.New("management archive checksum mismatch")
	}
	d, s := set.Manifest.Deployment, set.snapshot
	t := c.Target()
	if d.Profile != "production" || d.Project != c.Identity() || d.Version != m.Version || d.Phase != "" || d.Infisical != "" || s.Config.ClusterUID != t.ClusterUID || s.Config.Settings["KAEDE_NAMESPACE"] != t.Namespace {
		return errors.New("require a matching native Kubernetes release with bundled storage and native credentials")
	}
	list, err := render.KubernetesWithFiles(s, render.Options{Bundled: t.Bundled, Namespace: t.Namespace, Backend: m.Images["backend"], Frontend: m.Images["frontend"], Images: m.Images})
	if err != nil {
		return err
	}
	items := list["items"].([]kubernetes.Object)
	digest, err := kubernetes.Fingerprint(items)
	if err != nil || digest != d.Digest {
		return errors.New("installer does not reproduce the archived inventory")
	}
	check := func(op context.Context) (map[string]string, error) {
		live, err := c.Release(op)
		if err != nil {
			return nil, err
		}
		if live["revision"] != d.Revision || live["version"] != d.Version || live["inventory"] != digest || live["backend"] != m.Images["backend"] || live["frontend"] != m.Images["frontend"] {
			return nil, errors.New("archive no longer matches the installed release")
		}
		if d.NamespaceUID != "" {
			uid, err := c.NamespaceUID(op)
			if err != nil || uid != d.NamespaceUID {
				return nil, errors.New("namespace was replaced")
			}
		}
		return live, nil
	}
	if _, err = check(ctx); err != nil {
		return err
	}
	return c.WithLease(ctx, func(op context.Context) error {
		live, err := check(op)
		if err != nil {
			return err
		}
		if _, err = c.InspectLegacy(op, items, live); err != nil {
			return err
		}
		if err = op.Err(); err != nil {
			return err
		}
		return saveManagement(path, set, items, m)
	})
}

func saveManagement(path string, set opened, items []kubernetes.Object, m *release.Manifest) error {
	parent := filepath.Dir(path)
	d := set.Manifest.Deployment
	// Reserve the new directory exclusively. Never replace an existing state
	// tree or remove operator files if publication is interrupted.
	if err := os.Mkdir(parent, 0700); err != nil {
		return err
	}
	if err := set.snapshot.RecoverRevision(path, d.Revision); err != nil {
		return err
	}
	return config.WithSnapshot(path, func(s *config.Snapshot) error {
		if err := config.SaveInventory(path, d.Digest, items); err != nil {
			return err
		}
		if err := set.Manifest.Channel.Restore(path); err != nil {
			return err
		}
		if err := release.RecordInstalled(path, m); err != nil {
			return err
		}
		return d.Record(path)
	})
}
