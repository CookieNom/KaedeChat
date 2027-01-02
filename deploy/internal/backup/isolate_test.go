//go:build unix

package backup

import (
	"bytes"
	"context"
	"encoding/json"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
)

func TestIsolatedComposePreservesStagedRelease(t *testing.T) {
	root := t.TempDir()
	if err := os.Chmod(root, 0700); err != nil {
		t.Fatal(err)
	}
	opt := compose.Options{ConfigPath: filepath.Join(root, "kaede.yaml"), Images: map[string]string{}}
	for _, name := range strings.Fields("backend frontend postgres garage dragonfly caddy clamav") {
		opt.Images[name] = name + "@sha256:" + strings.Repeat("c", 64)
	}
	saved, err := config.New("community", "drill.example.org")
	if err != nil {
		t.Fatal(err)
	}
	if err = saved.Save(opt.ConfigPath); err != nil {
		t.Fatal(err)
	}
	project, err := compose.Prepare(saved, opt)
	if err != nil {
		t.Fatal(err)
	}
	before := project.File
	if err = isolate(project); err != nil {
		t.Fatal(err)
	}
	d := config.Deployment{Profile: "community", Revision: saved.Revision, Project: project.Name, Digest: project.Digest}
	current, err := compose.Installed(opt.ConfigPath, d)
	if err != nil || current.File != before {
		t.Fatalf("restore changed deployment staging: %v", err)
	}
	if _, err = exec.LookPath("docker"); err != nil {
		return
	}
	// The same standalone model must also work after moving the directory.
	moved := filepath.Join(root, "renamed")
	if err = os.Mkdir(moved, 0700); err != nil {
		t.Fatal(err)
	}
	if err = os.Rename(filepath.Join(root, ".kaede"), filepath.Join(moved, ".kaede")); err != nil {
		t.Fatal(err)
	}
	project.File = filepath.Join(moved, ".kaede", "state", "recovery.yaml")
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	data, err := project.Command(ctx, "--profile", "*", "config", "--format", "json").Output()
	if err != nil {
		t.Fatal(err)
	}
	var model struct {
		Secrets  map[string]struct{ File string }
		Services map[string]struct {
			Environment map[string]string
			Volumes     []struct{ Type, Source string }
		}
	}
	if err = json.Unmarshal(data, &model); err != nil {
		t.Fatal(err)
	}
	if len(model.Secrets) == 0 || model.Services["dragonfly"].Environment["DFLY_requirepass"] == "" {
		t.Fatal("missing secrets or vendor credentials")
	}
	var bind bool
	for _, v := range model.Services["garage"].Volumes {
		if v.Type == "bind" {
			if _, err = os.Stat(v.Source); err != nil {
				t.Fatal(err)
			}
			bind = true
		}
	}
	if !bind {
		t.Fatal("Garage config missing")
	}
	for _, secret := range model.Secrets {
		if _, err = config.ReadPrivate(secret.File); err != nil {
			t.Fatal(err)
		}
	}
}

func TestCommunityCutover(t *testing.T) {
	for _, mode := range []string{"missing-image", "active-helper", "changed-before", "changed-after", "slow-scanner", "port-conflict", "failed-writer", "success"} {
		t.Run(mode, func(t *testing.T) {
			root := t.TempDir()
			check := func(e error) {
				t.Helper()
				if e != nil {
					t.Fatal(e)
				}
			}
			opt := compose.Options{ConfigPath: filepath.Join(root, "kaede.yaml"), Images: map[string]string{}}
			for _, name := range strings.Fields("backend frontend postgres garage dragonfly caddy clamav") {
				opt.Images[name] = name + "@sha256:" + strings.Repeat("c", 64)
			}
			s, err := config.New("community", "cut.example.org")
			check(err)
			listener, err := net.Listen("tcp4", "127.0.0.1:0")
			check(err)
			defer listener.Close()
			check(s.Config.Set("settings.KAEDE_CADDY_HOST_PORT", strconv.Itoa(listener.Addr().(*net.TCPAddr).Port)))
			if mode != "port-conflict" {
				check(listener.Close())
			}
			check(s.Save(opt.ConfigPath))
			target, err := compose.Prepare(s, opt)
			check(err)
			check(isolate(target))
			d := config.Deployment{Profile: "community", Version: "1.0.0", Project: target.Name, Digest: target.Digest, Revision: s.Revision, Phase: "isolated-verified", ArchiveSHA256: strings.Repeat("b", 64), RecoverySHA256: strings.Repeat("a", 64)}
			check(d.Record(opt.ConfigPath))
			// No connection to Docker. Simulate a restart changing recovered
			// data and an application failure after workers have started.
			script := `#!/bin/sh
if test "$1" = image; then
  if test "$MODE" = missing-image && test "${5%%@*}" = caddy; then exit 1; fi
  exit 0
fi
last=""
for arg; do last="$arg"; done
printf '%s\n' "$last" >> "$HOME/log"
case "$last" in
json)
  for service in postgres dragonfly garage; do
    printf '{"Service":"%s","State":"running"}\n' "$service"
  done
  if test "$MODE" = active-helper; then
    echo '{"Service":"garage","State":"running","Labels":"com.docker.compose.oneoff=True"}'
  fi ;;
proof-recovery)
  if test "$MODE" = changed-before || { test "$MODE" = changed-after && test -f "$HOME/restarted"; }; then printf '%064d' 1; else printf '%s' "$PROOF"; fi ;;
clamav)
 case "$*" in
 *" stop "*) : > "$HOME/stopped" ;;
 *) if test "$MODE" = slow-scanner && ! test -f "$HOME/stopped"; then exit 1; fi ;;
 esac ;;
garage) : > "$HOME/restarted" ;;
*) case "$*" in
  *" up "*" worker"*) if test "$MODE" = failed-writer; then exit 1; fi ;;
  *" stop "*) : > "$HOME/fenced" ;;
  *) echo '{}' ;;
esac ;;
esac
`
			script = strings.NewReplacer("$MODE", mode, "$PROOF", d.RecoverySHA256).Replace(script)
			check(os.WriteFile(filepath.Join(root, "docker"), []byte(script), 0700))
			t.Setenv("PATH", root)
			t.Setenv("HOME", root)
			err = CutoverCommunity(context.Background(), s, CutoverCheck{Deployment: d}, opt)
			log, e := os.ReadFile(filepath.Join(root, "log"))
			check(e)
			if bytes.Contains(log, []byte("migrate")) || bytes.Contains(log, []byte("storage-init")) {
				t.Fatal("reran initial setup")
			}
			current, e := config.ReadDeployment(opt.ConfigPath, false)
			check(e)
			pending, e := config.ReadDeployment(opt.ConfigPath, true)
			check(e)
			if mode == "slow-scanner" || mode == "port-conflict" {
				if mode == "port-conflict" {
					check(listener.Close())
					if err == nil || !strings.Contains(err.Error(), "caddy port") {
						t.Fatal(err)
					}
				}
				if err == nil || current != nil || pending == nil || *pending != d || bytes.Contains(log, []byte("garage")) || bytes.Contains(log, []byte("worker")) {
					t.Fatal("premature cutover", err, string(log))
				}
				check(CutoverCommunity(context.Background(), s, CutoverCheck{Deployment: *pending}, opt))
				installed, e := config.ReadDeployment(opt.ConfigPath, false)
				check(e)
				if installed == nil || installed.Digest != d.Digest {
					t.Fatal("cutover retry did not finish")
				}
				return
			}
			if mode == "success" {
				if err != nil || pending != nil || current == nil || current.ArchiveSHA256 != "" || current.RecoverySHA256 != "" || !bytes.Contains(log, []byte("caddy")) {
					t.Fatal("cutover failed", err, string(log))
				}
				return
			}
			if err == nil || current != nil || pending == nil || bytes.Contains(log, []byte("caddy")) && mode != "failed-writer" {
				t.Fatal("unsafe promotion", err, string(log))
			}
			expected := "cutover"
			if mode == "missing-image" {
				if !strings.Contains(err.Error(), "sha256:"+strings.Repeat("c", 64)) || bytes.Contains(log, []byte("clamav")) {
					t.Fatal("missing image must block scanner startup", err, string(log))
				}
				expected = "isolated-verified"
			}
			if mode == "changed-before" || mode == "active-helper" {
				expected = "isolated-verified"
			}
			if pending.Phase != expected {
				t.Fatal(pending.Phase, err, string(log))
			}
			if mode == "failed-writer" {
				_, e = os.Stat(filepath.Join(root, "fenced"))
				check(e)
			}
		})
	}
}

func TestRestoreCommunityListener(t *testing.T) {
	s, err := config.New("community", "test.example.org")
	if err != nil {
		t.Fatal(err)
	}
	if err = restoreEdge(s, Manifest{PublicTLS: true}, compose.Options{}); err != nil || !s.Config.PublicTLS {
		t.Fatal("lost TLS", err)
	}
	if err = restoreEdge(s, Manifest{PublicTLS: true}, compose.Options{EdgePort: 19876}); err != nil || s.Config.PublicTLS || s.Config.Settings["KAEDE_CADDY_HOST_PORT"] != "19876" {
		t.Fatal("loopback override", err)
	}
	if err = restoreEdge(s, Manifest{EdgePort: 19234}, compose.Options{}); err != nil || s.Config.Settings["KAEDE_CADDY_HOST_PORT"] != "19234" {
		t.Fatal("lost saved loopback override", err)
	}
	if err = restoreEdge(s, Manifest{}, compose.Options{PublicTLS: true}); err != nil || !s.Config.PublicTLS {
		t.Fatal("legacy TLS override", err)
	}
}

func TestIsolatedSetupMigration(t *testing.T) {
	rev := strings.Repeat("a", 40)
	baseline := strings.Repeat("b", 64)
	target := strings.Repeat("c", 64)
	m := Manifest{Deployment: config.Deployment{Version: "setup-" + rev, Profile: "production"}, SetupMigrationSHA256: baseline}
	path := release.MigrationPath{Baseline: baseline, Target: target, Revisions: []string{"approved"}}
	policy := RestorePolicy{Signed: &release.Manifest{Digest: strings.Repeat("d", 64), Version: "2.0.0", MigrationSHA256: target, QueueProtocol: 1, SetupRestorePaths: map[string]release.MigrationPath{rev: path}}}
	if _, err := policy.migration(m, "2.0.0"); err == nil {
		t.Fatal("implicit migration")
	}
	policy.MigrateSetup = true
	if p, err := policy.migration(m, "2.0.0"); err != nil || p == nil || p.Revisions[0] != "approved" {
		t.Fatal(p, err)
	}
	for _, change := range []func(*Manifest, *release.Manifest){
		func(m *Manifest, _ *release.Manifest) { m.Deployment.Version = "setup-" + strings.Repeat("f", 40) },
		func(m *Manifest, _ *release.Manifest) { m.SetupMigrationSHA256 = "" },
		func(m *Manifest, _ *release.Manifest) { m.SetupMigrationSHA256 = target },
		func(_ *Manifest, r *release.Manifest) { r.MigrationSHA256 = baseline },
		func(_ *Manifest, r *release.Manifest) { r.QueueProtocol++ },
		func(_ *Manifest, r *release.Manifest) { r.Digest = "" },
	} {
		archive, manifest := m, *policy.Signed
		change(&archive, &manifest)
		if _, err := (RestorePolicy{Signed: &manifest, MigrateSetup: true}).migration(archive, "2.0.0"); err == nil {
			t.Fatal("unverified setup transition accepted")
		}
	}
}
