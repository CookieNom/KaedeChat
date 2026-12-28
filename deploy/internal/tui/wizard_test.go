package tui

import (
	"bufio"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func plain(t *testing.T, input string) *UI {
	t.Helper()
	out, err := os.CreateTemp(t.TempDir(), "output")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { out.Close() })
	return &UI{plain: true, out: out, reader: bufio.NewReader(strings.NewReader(input))}
}

func TestPlainReview(t *testing.T) {
	const key = "KAEDE_KLIPY_API_KEY"
	const marker = "private_GIF_key"
	path := filepath.Join(t.TempDir(), "kaede.yaml")
	s, err := config.New("community", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	if err = s.SetSecret(key, marker); err != nil {
		t.Fatal(err)
	}
	if err = s.Config.Set("settings.KAEDE_KLIPY_ENABLED", "true"); err != nil {
		t.Fatal(err)
	}
	// Disable GIFs, remove the integration key and discard the draft at review.
	_, err = plain(t, "1\n1\n2\n10\n3\n").Edit(s, path, "integrations", false)
	if !errors.Is(err, ErrCancel) {
		t.Fatal("discard should cancel")
	}
	ui := plain(t, "1\n1\n2\n10\n1\n")
	edited, err := ui.Edit(s, path, "integrations", false)
	if err != nil {
		t.Fatal(err)
	}
	if edited.Config.Credentials[key] != "" || edited.Secrets[s.Config.Credentials[key]] != "" || s.Secrets[s.Config.Credentials[key]] != marker || s.Config.Settings["KAEDE_KLIPY_ENABLED"] != "true" {
		t.Fatal("integration credential was not isolated to draft")
	}
	durable := s.Secrets[s.Config.Credentials["KAEDE_SAFETY_EVIDENCE_KEY"]]
	if durable == "" || durable != edited.Secrets[edited.Config.Credentials["KAEDE_SAFETY_EVIDENCE_KEY"]] {
		t.Fatal("durable key changed")
	}
	out, err := os.ReadFile(ui.out.Name())
	if err != nil || strings.Contains(string(out), marker) || strings.Contains(string(out), durable) || !strings.Contains(string(out), "KAEDE_KLIPY_API_KEY (removed)") {
		t.Fatal("review failed redaction or omitted removal")
	}
}

func TestPlainSetupBack(t *testing.T) {
	path := filepath.Join(t.TempDir(), "kaede.yaml")
	// Edit the first budget, go back at confirmation, then skip optional setup.
	ui := plain(t, "1\nchat.example.org\n2\n2\n1GiB\n\n\n\n\n\n2\n1\n1\n1\n1\n1\n")
	s, err := ui.Setup(path, "community", "", true)
	if err != nil {
		t.Fatal(err)
	}
	if got, _ := s.Config.FieldValue("federation.replicas.per_guild"); got != "2GiB" {
		t.Fatal("cancelled budget saved")
	}
	if !s.Config.PublicTLS || s.Config.Settings["KAEDE_PUSH_RELAY_ENABLED"] != "false" {
		t.Fatal("incorrect public setup or optional defaults")
	}
	if _, err = os.Lstat(path); !os.IsNotExist(err) {
		t.Fatal("setup preview wrote configuration")
	}
}

func TestPinnedSetupAndPools(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "kaede.yaml")
	target := filepath.Join(dir, "target.json")
	if err := os.WriteFile(target, []byte(`{"namespace":"kaede-tests","context":"test-context","cluster_uid":"test-id","kubeconfig":"unused"}`), 0600); err != nil {
		t.Fatal(err)
	}
	ui := plain(t, "1\nchat.example.org\n1\n"+target+"\n1\n1\n1\n1\n1\n2\n8\n2\n1\n2\n3\n10\n1\n")
	s, err := ui.Setup(path, "production", "", true)
	if err != nil {
		t.Fatal(err)
	}
	if s.Config.ClusterUID != "test-id" || s.Config.Settings["KAEDE_NAMESPACE"] != "kaede-tests" {
		t.Fatal("lost cluster identity")
	}
	if err = s.Config.Set("settings.KAEDE_NAMESPACE", "changed"); err == nil {
		t.Fatal("accepted new namespace")
	}
	pool := s.Config.Workers["combined"]
	if len(pool.Roles) == 0 || pool.Replicas != 2 || pool.Concurrency != 3 {
		t.Fatal("worker pool missing")
	}
}

func TestScaleExistingCombinedWorker(t *testing.T) {
	s, err := config.New("production", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	edited, err := plain(t, "2\n3\n4\n10\n1\n").Edit(s, filepath.Join(t.TempDir(), "kaede.yaml"), "capacity", true)
	if err != nil {
		t.Fatal(err)
	}
	p := edited.Config.CombinedWorker
	if roles := config.ChangedServices(s, edited); len(roles) != 1 || roles[0] != "worker" {
		t.Fatalf("affected roles: %v", roles)
	}
	if p.Replicas != 3 || p.Concurrency != 4 || edited.Config.WorkerService("video") != "worker" || config.CompatibleSettings(s, edited) != nil {
		t.Fatal("worker sizing changed role routing")
	}
	if edited.Config.SetPool("media", 1, 1) == nil {
		t.Fatal("accepted mixed worker layouts")
	}
}
