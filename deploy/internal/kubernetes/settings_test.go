package kubernetes

import (
	"path/filepath"
	"slices"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/render"
)

func TestSettingsRevisionRollout(t *testing.T) {
	path := filepath.Join(t.TempDir(), "kaede.yaml")
	s, err := config.New("production", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	if err = s.Save(path); err != nil {
		t.Fatal(err)
	}
	s, err = config.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	previous := s.Revision
	if err = s.SetSecret("KAEDE_KLIPY_API_KEY", "synthetic"); err != nil {
		t.Fatal(err)
	}
	if err = s.Save(path); err != nil {
		t.Fatal(err)
	}
	old, err := config.SavedRevision(path, previous)
	if err != nil {
		t.Fatal(err)
	}
	s, err = config.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	inventory := func(snapshot *config.Snapshot) map[Resource]Object {
		list, e := render.KubernetesWithFiles(snapshot, render.Options{Namespace: "test"})
		if e != nil {
			t.Fatal(e)
		}
		items, e := index("test", list["items"].([]Object))
		if e != nil {
			t.Fatal(e)
		}
		return items
	}
	before, after := inventory(old), inventory(s)
	updates, inputs, err := applicationChanges(before, after, true)
	if err != nil {
		t.Fatal(err)
	}
	if !slices.Contains(updates, Resource{"Deployment", "api"}) || len(inputs) == 0 {
		t.Fatalf("missing API rollout or mounted input: %v %v", updates, inputs)
	}
	if _, _, err = applicationChanges(before, after, false); err == nil {
		t.Fatal("allowed a settings change during a release upgrade")
	}
	delete(after, Resource{"Deployment", "api"})
	if _, _, err = applicationChanges(before, after, true); err == nil {
		t.Fatal("allowed workload deletion")
	}
}
