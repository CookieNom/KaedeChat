//go:build unix

package backup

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

	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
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
	for _, mode := range []string{"changed-before", "changed-after", "slow-scanner", "failed-writer", "success"} {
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
			check(s.Save(opt.ConfigPath))
			target, err := compose.Prepare(s, opt)
			check(err)
			check(isolate(target))
			d := config.Deployment{Profile: "community", Version: "1.0.0", Project: target.Name, Digest: target.Digest, Revision: s.Revision, Phase: "isolated-verified", ArchiveSHA256: strings.Repeat("b", 64), RecoverySHA256: strings.Repeat("a", 64)}
			check(d.Record(opt.ConfigPath))
			// No connection to Docker. Simulate a restart changing recovered
			// data and an application failure after workers have started.
			script := `#!/bin/sh
last=""
for arg; do last="$arg"; done
printf '%s\n' "$last" >> "$HOME/log"
case "$last" in
--services) printf 'postgres\ndragonfly\ngarage\n' ;;
proof)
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
			err = CutoverCommunity(context.Background(), s, d, opt)
			log, e := os.ReadFile(filepath.Join(root, "log"))
			check(e)
			if bytes.Contains(log, []byte("migrate")) || bytes.Contains(log, []byte("storage-init")) {
				t.Fatal("reran initial setup")
			}
			current, e := config.ReadDeployment(opt.ConfigPath, false)
			check(e)
			pending, e := config.ReadDeployment(opt.ConfigPath, true)
			check(e)
			if mode == "slow-scanner" {
				if err == nil || current != nil || pending == nil || *pending != d || bytes.Contains(log, []byte("garage")) || bytes.Contains(log, []byte("worker")) {
					t.Fatal("premature cutover", err, string(log))
				}
				check(CutoverCommunity(context.Background(), s, *pending, opt))
				installed, e := config.ReadDeployment(opt.ConfigPath, false)
				check(e)
				if installed == nil || installed.Digest != d.Digest {
					t.Fatal("scanner retry did not finish")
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
			if mode == "changed-before" {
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
