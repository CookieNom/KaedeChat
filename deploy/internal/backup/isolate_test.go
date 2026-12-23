//go:build unix

package backup

import (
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
