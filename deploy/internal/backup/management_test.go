package backup

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
)

func TestRecoverManagementRevision(t *testing.T) {
	s, err := config.New("production", "test.example.org")
	if err != nil {
		t.Fatal(err)
	}
	if err = s.PinCluster("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "kaede"); err != nil {
		t.Fatal(err)
	}
	items := []kubernetes.Object{{"kind": "Secret", "metadata": map[string]string{"name": "test"}}}
	digest, err := kubernetes.Fingerprint(items)
	if err != nil {
		t.Fatal(err)
	}
	image := "registry/app@sha256:" + digest
	m := &release.Manifest{Format: 1, Version: "1.0.1", MinimumInstaller: "1.0.0", MinimumUpgrade: "1.0.0", Source: strings.Repeat("a", 40), Digest: digest, Revoked: map[string]bool{}, MigrationSHA256: digest, SettingsSHA256: digest, Images: map[string]string{"backend": image, "frontend": image}, Artifacts: map[string]string{"kaede.schema.json": digest}}
	d := config.Deployment{Revision: strings.Repeat("b", 32), Digest: digest, Profile: "production", Version: m.Version, Project: s.Config.ClusterUID + "/kaede"}
	set := opened{snapshot: s}
	set.Manifest.Deployment = d
	path := filepath.Join(t.TempDir(), "new", "kaede.yaml")
	if err = saveManagement(path, set, items, m); err != nil {
		t.Fatal(err)
	}
	if err = saveManagement(path, set, items, m); !errors.Is(err, os.ErrExist) {
		t.Fatal("replaced management directory", err)
	}
	if err = config.WithDeployedSnapshot(path, func(saved *config.Snapshot) error {
		if saved.Revision != d.Revision || saved.Config.ClusterUID != s.Config.ClusterUID || len(saved.Secrets) == 0 {
			return errors.New("backup would use a different revision")
		}
		_, err := config.InstalledInventory(path, digest, nil)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if installed, err := config.ReadDeployment(path, false); err != nil || installed == nil || *installed != d {
		t.Fatal(installed, err)
	}
}
