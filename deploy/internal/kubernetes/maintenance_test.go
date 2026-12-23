package kubernetes

import (
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
	"github.com/CookieNom/KaedeChat/deploy/internal/render"
)

func TestBundledMaintenance(t *testing.T) {
	s, err := config.New("production", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	inventory := func(version string) (*release.Manifest, []Object) {
		images := map[string]string{"backend": "backend:" + version, "frontend": "frontend:" + version}
		list, err := render.KubernetesWithFiles(s, render.Options{Namespace: "test", Backend: images["backend"], Frontend: images["frontend"]})
		if err != nil {
			t.Fatal(err)
		}
		return &release.Manifest{Images: images}, list["items"].([]Object)
	}
	var m Maintenance
	m.Source, m.Previous = inventory("old")
	m.Target, m.Desired = inventory("new")
	next, order, err := m.inventory("test")
	if err != nil {
		t.Fatal(err)
	}
	old, err := index("test", m.Previous)
	if err != nil {
		t.Fatal(err)
	}
	if _, _, e := applicationChanges(old, next, false); e == nil {
		t.Fatal("online rollout allowed a storage restart")
	}
	if len(order) < 4 || order[0].Kind != "StatefulSet" || priority(order[len(order)-1]) < 13 {
		t.Fatal(order)
	}
	for i := 1; i < len(order); i++ {
		if priority(order[i]) < priority(order[i-1]) {
			t.Fatal(order)
		}
	}
	next[order[0]]["spec"].(Object)["replicas"] = 42
	if _, _, err = m.inventory("test"); err == nil {
		t.Fatal("capacity update allowed storage topology change")
	}
}
