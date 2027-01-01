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
	for _, profile := range []string{"community", "production", "restore-s3", "voice", "turn"} {
		t.Run(profile, func(t *testing.T) {
			d := t.TempDir()
			path := filepath.Join(d, "kaede.yaml")
			roles := []string{"preflight", "api", "gateway", "public", "worker", "scheduler", "migrate", "storage-init"}
			if profile == "restore-s3" {
				roles = []string{"preflight", "storage-init"}
				source, err := config.New("community", "chat.example.org")
				if err != nil {
					t.Fatal(err)
				}
				if err = source.Config.SetFields(map[string]string{
					"settings.KAEDE_MEDIA_STORAGE_BACKEND": "s3",
					"settings.KAEDE_MEDIA_PUBLIC_BASE_URL": "https://cdn.example.org",
					"settings.KAEDE_MEDIA_S3_ENDPOINT":     "https://storage.example.org",
				}); err != nil {
					t.Fatal(err)
				}
				const key = "KAEDE_MEDIA_S3_SESSION_TOKEN"
				if err = source.SetSecret(key, "temporary-session-token"); err != nil {
					t.Fatal(err)
				}
				ref := source.Config.Credentials[key]
				if err = source.Retarget("production", "test-cluster", "kaede"); err != nil {
					t.Fatal(err)
				}
				if source.Config.Credentials[key] != "" || source.Secrets[ref] != "" || source.Config.Settings["KAEDE_MEDIA_PUBLIC_BASE_URL"] != "https://media.chat.example.org" {
					t.Fatal("restore retained external storage settings")
				}
				if err = source.Save(path); err != nil {
					t.Fatal(err)
				}
			} else if profile == "voice" || profile == "turn" {
				roles = []string{"preflight"}
				voice, err := config.New("community", "chat.example.org")
				if err != nil {
					t.Fatal(err)
				}
				fields := map[string]string{"settings.KAEDE_VOICE_ENABLED": "true"}
				if profile == "turn" {
					fields["settings.LIVEKIT_TURN_CERT_PATH"] = "/tls/fullchain.pem"
					fields["settings.LIVEKIT_TURN_KEY_PATH"] = "/tls/privkey.pem"
				}
				if err = voice.Config.SetFields(fields); err != nil {
					t.Fatal(err)
				}
				for _, key := range []string{"LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"} {
					if err = voice.SetSecret(key, strings.Repeat("a1", 20)); err != nil {
						t.Fatal(err)
					}
				}
				if err = voice.Save(path); err != nil {
					t.Fatal(err)
				}
			} else if Run([]string{"init", "--profile", profile, "--config", path, "--domain", "chat.example.org", "--yes"}, io.Discard, io.Discard) != 0 {
				t.Fatal("init failed")
			}
			s, err := config.Open(path)
			if err != nil {
				t.Fatal(err)
			}
			for _, role := range roles {
				t.Run(role, func(t *testing.T) {
					env, _, err := catalog.RoleEnvironment(role, s.Config.Settings, s.Config.Credentials)
					if err != nil {
						t.Fatal(err)
					}
					if role == "public" {
						key := s.Secrets[s.Config.Credentials["KAEDE_GATEWAY_SECRET_KEY"]]
						catalog.PublicEnvironment(env, key, `{"uk":{"provider":"awin","publisher_id":"123","token":"private-token"}}`)
						if env["KAEDE_SECRET_KEY"] == key || env["KAEDE_SECRET_KEY_FILE"] != "" || strings.Contains(env["KAEDE_AFFILIATE_CREDENTIALS"], "private-token") {
							t.Fatal("private credential shared with public service")
						}
					}
					if profile == "production" && (role == "api" || role == "gateway") {
						prefix := "KAEDE_" + strings.ToUpper(role) + "_DB_"
						if env[prefix+"POOL_SIZE"] != "3" || env[prefix+"MAX_OVERFLOW"] != map[string]string{"api": "2", "gateway": "1"}[role] {
							t.Fatal("missing web pool limits")
						}
					}
					if profile == "turn" && (env["LIVEKIT_TURN_CERT_PATH"] != "/tls/fullchain.pem" || env["LIVEKIT_TURN_KEY_PATH"] != "/tls/privkey.pem") {
						t.Fatal("preflight missing TURN certificate paths")
					}
					root := filepath.Join(d, ".kaede", "revisions", s.Revision, "secrets")
					cmd := exec.Command(python, "-B", "-c", `
import sys
from pathlib import Path
from app.core import credential_file, credentials
from app.core.settings import Settings, StorageSettings
credential_file.ROOT = Path(sys.argv[1])
role = sys.argv[2]
if role == "scheduler":
    from app.scheduler import scheduler
elif role == "storage-init":
    StorageSettings(_env_file=None)
else:
    settings = Settings(_env_file=None)
    if role == "preflight":
        from app.cli import validate_external_secrets
        validate_external_secrets(settings.environment, credentials.preflight_values(settings), include_voice=settings.voice_enabled)
        from unittest.mock import patch
        with patch("redis.Redis.from_url") as connect:
            broker = connect.return_value.__enter__.return_value
            broker.ping.return_value = True
            for status in ({"role": "master"}, {"role": "slave"}, {}):
                broker.info.return_value = status
                try:
                    exec(sys.argv[3])
                except SystemExit:
                    assert status.get("role") != "master"
                else:
                    assert status.get("role") == "master"
`, root, role, config.VerifyBroker)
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
