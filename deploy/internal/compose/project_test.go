//go:build unix

package compose

import (
	"bytes"
	"context"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func fixture(t *testing.T) (*config.Snapshot, Options) {
	t.Helper()
	root := filepath.Join(t.TempDir(), "test install")
	if err := os.Mkdir(root, 0700); err != nil {
		t.Fatal(err)
	}
	s, err := config.New("community", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	opt := Options{ConfigPath: filepath.Join(root, "kaede.yaml"), Images: settings{}}
	for _, image := range strings.Fields("postgres garage caddy backend frontend dragonfly clamav meilisearch nginx livekit grafana prometheus loki") {
		opt.Images[image] = image + "@sha256:" + strings.Repeat("a", 64)
	}
	if err = s.Save(opt.ConfigPath); err != nil {
		t.Fatal(err)
	}
	return s, opt
}

func TestPrepare(t *testing.T) {
	s, opt := fixture(t)
	p, err := Plan(s, opt)
	if err != nil {
		t.Fatal(err)
	}
	if p.Name != "" {
		t.Fatal("planning created project identity")
	}
	if _, err := os.Stat(p.File); !os.IsNotExist(err) {
		t.Fatal("planning wrote assets")
	}
	q, err := Prepare(s, opt)
	if err != nil {
		t.Fatal(err)
	}
	if q.Name == "" || q.Digest != p.Digest || !bytes.Equal(p.YAML, q.YAML) {
		t.Fatal("project changed during preparation")
	}
	for _, value := range s.Secrets {
		if bytes.Contains(p.YAML, []byte(value)) {
			t.Fatal("credential exposed")
		}
	}
	if err = os.Rename(filepath.Dir(opt.ConfigPath), filepath.Dir(opt.ConfigPath)+"-moved"); err != nil {
		t.Fatal(err)
	}
	opt.ConfigPath = filepath.Dir(opt.ConfigPath) + "-moved/kaede.yaml"
	after, err := Prepare(s, opt)
	if err != nil || after.Name != q.Name || after.Digest != q.Digest {
		t.Fatal("identity changed after moving checkout", err)
	}
	other, options := fixture(t)
	clone, err := Prepare(other, options)
	if err != nil || clone.Name == q.Name {
		t.Fatal("same named checkouts shared volumes", err)
	}
	// Access by absolute --config from outside the checkout must still
	// resolve the original volume namespace and relative secret paths.
	d := deployment(after)
	if err = d.Record(opt.ConfigPath); err != nil {
		t.Fatal(err)
	}
	reloaded, err := Installed(opt.ConfigPath, d)
	if err != nil || reloaded.Name != q.Name || reloaded.File != after.File || !bytes.Equal(reloaded.YAML, q.YAML) {
		t.Fatal("renamed installation lost identity", err)
	}
	if _, err = Installed(options.ConfigPath, d); err == nil {
		t.Fatal("accepted another installation's identity")
	}
	if err = os.WriteFile(after.File, []byte("corrupt"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err = Prepare(s, opt); err == nil {
		t.Fatal("staged mutation went unnoticed")
	}
	id := filepath.Join(filepath.Dir(opt.ConfigPath), ".kaede", "state", "project")
	if err = os.Remove(id); err != nil {
		t.Fatal(err)
	}
	if _, err = Plan(s, opt); err == nil {
		t.Fatal("new project identity proposed for a partial copy")
	}
	if err = os.WriteFile(id, []byte(q.Name), 0600); err != nil {
		t.Fatal(err)
	}
	opt.Images["postgres"] = "postgres:latest"
	if _, err = Plan(s, opt); err == nil {
		t.Fatal("unverified image accepted")
	}
}

func TestComposeConfig(t *testing.T) {
	if _, err := exec.LookPath("docker"); err != nil {
		t.Skip("requires Docker Compose")
	}
	for _, mode := range []string{"minimal", "external", "full"} {
		t.Run(mode, func(t *testing.T) {
			s, opt := fixture(t)
			if mode == "full" {
				opt.PublicTLS = true
				if err := s.Config.Set("settings.LIVEKIT_TURN_DOMAIN", "turn.example.org"); err != nil {
					t.Fatal(err)
				}
				opt.DockerGateway = "172.17.0.1"
				for _, key := range []string{"LIVEKIT_TURN_CERT_PATH", "LIVEKIT_TURN_KEY_PATH"} {
					path := filepath.Join(filepath.Dir(opt.ConfigPath), key)
					if err := os.WriteFile(path+".pem", []byte("test"), 0600); err != nil {
						t.Fatal(err)
					}
					if err := os.Symlink(filepath.Base(path)+".pem", path); err != nil {
						t.Fatal(err)
					}
					if err := s.Config.Set("settings."+key, path); err != nil {
						t.Fatal(err)
					}
				}
				for _, key := range []string{"LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "GRAFANA_ADMIN_PASSWORD", "KAEDE_SEARCH_MASTER_KEY"} {
					if err := s.SetSecret(key, "only-a-test-"+key); err != nil {
						t.Fatal(err)
					}
				}
				for _, key := range []string{"KAEDE_VOICE_ENABLED", "KAEDE_OBSERVABILITY_ENABLED", "KAEDE_REQUEST_LOGS_ENABLED", "KAEDE_SEARCH_ENABLED"} {
					if err := s.Config.Set("settings."+key, "true"); err != nil {
						t.Fatal(err)
					}
				}
				if err := s.Config.Set("settings.PROMETHEUS_ALERTMANAGER", "alerts.example.org:443"); err != nil {
					t.Fatal(err)
				}
			}
			if mode == "external" {
				if err := s.Config.Set("settings.KAEDE_MEDIA_STORAGE_BACKEND", "s3"); err != nil {
					t.Fatal(err)
				}
				if err := s.Config.Set("settings.KAEDE_MEDIA_S3_ENDPOINT", "https://s3.example.org"); err != nil {
					t.Fatal(err)
				}
			}
			literal := "a=b # $HOME ${KAEDE_DOMAIN} $$ \"quotes\""
			if err := s.Config.Set("settings.KAEDE_EMAIL_FROM_ADDRESS", "'"+literal+"'"); err != nil {
				t.Fatal(err)
			}
			if err := s.Save(opt.ConfigPath); err != nil {
				t.Fatal(err)
			}
			t.Setenv("KAEDE_DOMAIN", "shell.example.org")
			t.Setenv("COMPOSE_FILE", "wrong.yaml")
			p, err := Prepare(s, opt)
			if err != nil {
				t.Fatal(err)
			}
			if err = os.WriteFile(filepath.Join(filepath.Dir(p.File), ".env"), []byte("KAEDE_DOMAIN=nearby.example.org\n"), 0600); err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
			defer cancel()
			cmd := p.Command(ctx, "--profile", "jobs", "config", "--format", "json", "--no-env-resolution")
			var stderr bytes.Buffer
			cmd.Stderr = &stderr
			out, err := cmd.Output()
			if err != nil {
				t.Fatal(err, stderr.String())
			}
			var result struct {
				Name     string
				Services map[string]struct {
					Init        bool
					Memory      string `json:"mem_limit"`
					Tmpfs       []string
					ReadOnly    bool     `json:"read_only"`
					CapDrop     []string `json:"cap_drop"`
					Ports       []any
					Environment settings
					Secrets     []object
					Volumes     []object
				}
			}
			if err = json.Unmarshal(out, &result); err != nil {
				t.Fatal(err)
			}
			for _, name := range []string{"api", "worker"} {
				svc := result.Services[name]
				if svc.Memory != "4294967296" || len(svc.Tmpfs) != 1 || !strings.Contains(svc.Tmpfs[0], "size=2g") {
					t.Fatalf("unexpected %s limits %q %v", name, svc.Memory, svc.Tmpfs)
				}
			}
			if scanner := result.Services["clamav"]; !scanner.ReadOnly || len(scanner.CapDrop) != 1 || scanner.CapDrop[0] != "ALL" {
				t.Fatal("scanner privileges changed")
			}
			if tmp := result.Services["clamav"].Tmpfs; len(tmp) != 1 || !strings.HasPrefix(tmp[0], "/tmp:") || !strings.Contains(tmp[0], "size=512m") {
				t.Fatalf("unexpected scanner scratch %v", tmp)
			}
			probe := result.Services["capacity"]
			if mode == "full" {
				if !strings.Contains(string(p.YAML), "alerts.example.org:443") || !strings.Contains(string(p.YAML), "out-prometheus") {
					t.Fatal("missing alert delivery")
				}
				raw, err := os.ReadFile(filepath.Join(filepath.Dir(p.File), "livekit.json"))
				var lk struct{ Turn struct{ Domain string } }
				if err != nil || json.Unmarshal(raw, &lk) != nil || lk.Turn.Domain != "turn.example.org" {
					t.Fatal("incorrect advertised TURN domain", err)
				}
				paths := map[string]bool{}
				for _, mount := range result.Services["livekit"].Volumes {
					target := mount["target"].(string)
					if strings.HasPrefix(target, "/tls/") {
						paths[target] = strings.HasSuffix(mount["source"].(string), ".pem") && mount["read_only"] == true
					}
				}
				if !paths["/tls/tls.crt"] || !paths["/tls/tls.key"] {
					t.Fatal("TURN certificate and key must resolve to read-only files")
				}
			}
			if !probe.Init {
				t.Fatal("capacity reporter needs an init process for prompt backup shutdown")
			}
			if len(probe.Secrets) != 1 || probe.Environment["KAEDE_DRAGONFLY_URL_FILE"] == "" || result.Services["worker"].Environment["KAEDE_CAPACITY_PROTECTION_ENABLED"] != "true" {
				t.Fatal("missing broker-only capacity probe")
			}
			targets := map[string]bool{}
			for _, mount := range probe.Volumes {
				if mount["read_only"] != true || mount["type"] != "volume" {
					t.Fatal("unsafe capacity mount")
				}
				targets[mount["source"].(string)] = true
			}
			if !targets["postgres-data"] || targets["garage-meta"] != (mode != "external") || targets["garage-data"] != (mode != "external") || targets["meilisearch-data"] != (mode == "full") {
				t.Fatalf("incorrect probe mounts %v", targets)
			}
			if mode == "full" && result.Services["meilisearch"].Environment["MEILI_UPGRADE_DB"] != "true" {
				t.Fatal("bundled search would reject the existing index after a version change")
			}
			if result.Name != p.Name {
				t.Fatal("project identity changed")
			}
			for name, svc := range result.Services {
				if len(svc.Ports) > 0 && name != "caddy" && name != "tls" && name != "api" && name != "grafana" {
					t.Fatalf("%s published private port", name)
				}
			}
			if mode == "full" && (result.Services["api"].Environment["KAEDE_REQUEST_LOGS_ENABLED"] != "true" || result.Services["worker"].Environment["KAEDE_REQUEST_LOGS_ENABLED"] != "") {
				t.Fatal("request logging must be scoped to API")
			}
			if result.Services["api"].Environment["KAEDE_DOMAIN"] != s.Config.Domain {
				t.Fatal("environment override")
			}
			// Compose re-escapes dollars when serializing its canonical model.
			if result.Services["worker"].Environment["KAEDE_EMAIL_FROM_ADDRESS"] != escape(literal) {
				t.Fatalf("lost literal: %q", result.Services["worker"].Environment["KAEDE_EMAIL_FROM_ADDRESS"])
			}
			if _, ok := result.Services["garage"]; ok == (mode == "external") {
				t.Fatal("Garage selection")
			}
			if result.Services["gateway"].Environment["KAEDE_SECRET_KEY_FILE"] != "/run/secrets/gateway_key" {
				t.Fatal("gateway credential isolation")
			}
		})
	}
}

func TestRawEnvironmentVersionCheck(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("PATH", dir)
	for version, want := range map[string]string{
		"2.26.1": "2.26.1", "v2.29.9": "2.29.9", "private": "unrecognized",
		"2.30.0": "", "v2.31.0-desktop.2": "", "5.8.0": "",
		"2.40.3+ds1-0ubuntu1~24.04.1": "", "2.29.9+ds1-0ubuntu1~24.04.1": "2.29.9",
	} {
		script := "#!/bin/sh\n[ \"$*\" = 'compose version --short' ] || exit 1\necho " + version + "\n"
		if err := os.WriteFile(filepath.Join(dir, "docker"), []byte(script), 0700); err != nil {
			t.Fatal(err)
		}
		err := CheckVersion(context.Background())
		if (err == nil) != (want == "") || err != nil && (!strings.Contains(err.Error(), want) || !strings.Contains(err.Error(), "2.30.0") || strings.Contains(err.Error(), "private")) {
			t.Fatalf("unexpected result for %s: %v", version, err)
		}
	}
}

func TestStartupNetworkDiagnostic(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "docker")
	t.Setenv("PATH", dir)
	p := &Project{Name: "test", File: filepath.Join(dir, "compose.yaml")}
	for message, hint := range map[string]string{
		"all predefined address pools have been fully subnetted":         "--subnet-pool",
		"permission denied while connecting to the Docker daemon socket": "socket permissions",
		"cannot connect to the Docker daemon":                            "default info",
		"port is already allocated":                                      "host port",
		"no space left on device":                                        "inodes",
		"unrelated failure":                                              "startup failed",
	} {
		if err := os.WriteFile(path, []byte("#!/bin/sh\necho 'sensitive "+message+"' >&2\nexit 1\n"), 0700); err != nil {
			t.Fatal(err)
		}
		err := p.run(context.Background(), "startup", "up", "-d")
		if err == nil || strings.Contains(err.Error(), "sensitive") || !strings.Contains(err.Error(), hint) {
			t.Fatalf("unexpected diagnostic %v", err)
		}
	}
}

// Exercise the real default Docker daemon without taking a registry offline.
// A closed loopback port supplies a deterministic registry outage.
func TestOfflineImages(t *testing.T) {
	warm := os.Getenv("KAEDE_TEST_CACHED_IMAGE")
	if warm == "" {
		t.Skip("requires a locally cached image digest")
	}
	if !pinned.MatchString(warm) {
		t.Fatal("expected a pinned test image")
	}
	dir := t.TempDir()
	p := Project{Name: "kaede-offline", File: filepath.Join(dir, "compose.yaml")}
	check := func(extra string) error {
		t.Helper()
		p.YAML = []byte("services:\n  api:\n    image: " + warm + "\n" + extra)
		if err := os.WriteFile(p.File, p.YAML, 0600); err != nil {
			t.Fatal(err)
		}
		ctx, cancel := context.WithTimeout(t.Context(), 30*time.Second)
		defer cancel()
		return p.prepareImages(ctx)
	}
	if err := check(""); err != nil {
		t.Fatal(err)
	}
	cold := "sha256:" + strings.Repeat("b", 64)
	err := check("  migrate:\n    profiles: [jobs]\n    image: 127.0.0.1:1/kaede@" + cold + "\n")
	_, cached, _ := strings.Cut(warm, "@")
	if err == nil || !strings.Contains(err.Error(), cold) || strings.Contains(err.Error(), cached) {
		t.Fatalf("expected only the uncached job digest, got %v", err)
	}
}

func TestScannerReplicaReadiness(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("PATH", dir)
	p := &Project{Name: "test", File: filepath.Join(dir, "compose.yaml"), YAML: []byte("services:\n  api: {}\n  clamav: {scale: 2}\n")}
	script := `#!/bin/sh
case "$*" in
  *"KAEDE_MEDIA_CLAMAV_HOST=test-clamav-2 "*)
    if [ ! -f reloaded ]; then
      echo '{"ready":true,"signatures":"stale"}'
      exit 1
    fi ;;
  *"--index 2 clamav clamdscan --reload") : > reloaded; exit 0 ;;
  *"clamdscan --reload") exit 2 ;;
esac
echo '{"ready":true,"signatures":"fresh"}'
`
	if err := os.WriteFile(filepath.Join(dir, "docker"), []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	data, err := p.Probe(ctx, "scanner-status")
	if err == nil || !bytes.Contains(data, []byte("stale")) {
		t.Fatalf("healthy service hid stale replica: %s, %v", data, err)
	}
	if err := p.requireHealthy(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := p.Probe(ctx, "scanner-status"); err != nil {
		t.Fatal(err)
	}
}
