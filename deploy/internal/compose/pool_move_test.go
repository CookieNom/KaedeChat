package compose

import (
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"os"
	"slices"
	"strings"
	"testing"
)

func poolProjects(t *testing.T, s *config.Snapshot, opt Options) (*Project, *Project) {
	t.Helper()
	base, err := s.Config.YAML()
	if err != nil {
		t.Fatal(err)
	}
	project := func(pools string) *Project {
		t.Helper()
		data := string(base) + "\nworkers:\n  general: {roles: [bots, maintenance, email, federation, safety, push], replicas: 1}\n" + pools
		if err := os.WriteFile(opt.ConfigPath, []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
		next, err := config.Open(opt.ConfigPath)
		if err != nil {
			t.Fatal(err)
		}
		if err = next.Save(opt.ConfigPath); err != nil {
			t.Fatal(err)
		}
		p, err := Prepare(next, opt)
		if err != nil {
			t.Fatal(err)
		}
		return p
	}
	old := project("  shared: {roles: [chat, media, image, animation, video], replicas: 1}\n")
	split := project("  messages: {roles: [chat], replicas: 1}\n  files: {roles: [media, image, animation, video], replicas: 1}\n")
	return old, split
}

func TestPreviewNamedSplitMerge(t *testing.T) {
	s, opt := fixture(t)
	opt.SubnetPool = "10.222.0.0/21"
	old, next := poolProjects(t, s, opt)
	changes, err := next.PreviewChanges(*old)
	if err != nil || !slices.Equal(changes, []string{"worker-files", "worker-messages", "worker-shared"}) {
		t.Fatal(changes, err)
	}
	changes, err = old.PreviewChanges(*next)
	if err != nil || !slices.Equal(changes, []string{"worker-shared", "worker-files", "worker-messages"}) {
		t.Fatal(changes, err)
	}
	next.YAML = []byte(strings.ReplaceAll(string(next.YAML), "worker-messages:", "arbitrary:"))
	if _, err := next.PreviewChanges(*old); err == nil {
		t.Fatal("accepted non-pool service")
	}
}

func legacyProjects(t *testing.T, opt Options, s *config.Snapshot) (*Project, *Project) {
	t.Helper()
	source, e := Prepare(s, opt)
	if e != nil {
		t.Fatal(e)
	}
	raw, e := s.Config.YAML()
	if e != nil {
		t.Fatal(e)
	}
	data := string(raw) + "\nworkers:\n  messages: {roles: [chat], replicas: 1}\n  others: {roles: [bots, maintenance, email, federation, safety, push, media, image, animation, video, voice, search, background-removal], replicas: 1}\n"
	if e = os.WriteFile(opt.ConfigPath, []byte(data), 0600); e != nil {
		t.Fatal(e)
	}
	draft, e := config.Open(opt.ConfigPath)
	if e != nil {
		t.Fatal(e)
	}
	if e = draft.Save(opt.ConfigPath); e != nil {
		t.Fatal(e)
	}
	target, e := Prepare(draft, opt)
	if e != nil {
		t.Fatal(e)
	}
	return source, target
}

func TestPreviewLegacyMove(t *testing.T) {
	s, opt := fixture(t)
	old, next := legacyProjects(t, opt, s)
	changes, err := next.PreviewChanges(*old)
	if err != nil || !slices.Equal(changes, []string{"worker-messages", "worker-others", "api", "gateway", "scheduler", "worker"}) {
		t.Fatal(changes, err)
	}
	if _, err = old.PreviewChanges(*next); err == nil {
		t.Fatal("unexpected reverse migration")
	}
	s, opt = fixture(t)
	opt.SubnetPool = "10.222.0.0/21"
	old, next = legacyProjects(t, opt, s)
	if _, err = next.PreviewChanges(*old); err == nil {
		t.Fatal("unsafe subnet overlap accepted")
	}
}
