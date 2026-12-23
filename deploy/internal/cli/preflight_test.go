//go:build unix

package cli

import (
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/catalog"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

// Run in the backend CI job with the locked Python environment. Mount paths
// are redirected into a disposable tree so no host credentials are consulted.
func TestBackendPreflight(t *testing.T) {
	python := os.Getenv("KAEDECTL_TEST_PYTHON")
	if python == "" {
		t.Skip("requires backend dependencies")
	}
	for _, profile := range []string{"community", "production"} {
		t.Run(profile, func(t *testing.T) {
			d := t.TempDir()
			path := filepath.Join(d, "kaede.yaml")
			if Run([]string{"init", "--profile", profile, "--config", path, "--domain", "chat.example.org", "--yes"}, io.Discard, io.Discard) != 0 {
				t.Fatal("init failed")
			}
			s, err := config.Open(path)
			if err != nil {
				t.Fatal(err)
			}
			for _, role := range []string{"preflight", "api", "gateway", "worker", "scheduler", "migrate", "storage-init"} {
				t.Run(role, func(t *testing.T) {
					env, _, err := catalog.RoleEnvironment(role, s.Config.Settings, s.Config.Credentials)
					if err != nil {
						t.Fatal(err)
					}
					root := filepath.Join(d, ".kaede", "revisions", s.Revision, "secrets")
					cmd := exec.Command(python, "-B", "-c", `
import sys
from pathlib import Path
from app.core import credentials
from app.core.settings import Settings, StorageSettings
credentials.ROOT = Path(sys.argv[1])
role = sys.argv[2]
if role == "scheduler":
    from app.scheduler import scheduler
elif role == "storage-init":
    StorageSettings(_env_file=None)
else:
    settings = Settings(_env_file=None)
    if role == "preflight":
        from app.cli import validate_external_secrets
        validate_external_secrets(settings.environment, credentials.preflight_values(settings), include_voice=False)
`, root, role)
					cmd.Dir = "../../../backend"
					cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "PYTHONPATH=" + os.Getenv("PYTHONPATH")}
					for k, v := range env {
						if strings.HasSuffix(k, "_FILE") && strings.HasPrefix(v, "/run/secrets/") {
							v = filepath.Join(root, filepath.Base(v))
						}
						cmd.Env = append(cmd.Env, k+"="+v)
					}
					if output, err := cmd.CombinedOutput(); err != nil {
						for _, value := range s.Secrets {
							output = []byte(strings.ReplaceAll(string(output), value, "[redacted]"))
						}
						t.Fatalf("%v: %s", err, output)
					}
				})
			}
		})
	}
}
