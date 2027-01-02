package kubernetes

import (
	"context"
	"slices"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
	"github.com/CookieNom/KaedeChat/deploy/internal/render"
)

func TestMaintenanceServiceRebuilds(t *testing.T) {
	s, err := config.New("production", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	for _, key := range []string{"LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "GRAFANA_ADMIN_PASSWORD"} {
		if err := s.SetSecret(key, "only-a-test-"+key); err != nil {
			t.Fatal(err)
		}
	}
	if err := s.Config.SetFields(map[string]string{
		"settings.KAEDE_VOICE_ENABLED": "true", "settings.KAEDE_OBSERVABILITY_ENABLED": "true",
		"settings.LIVEKIT_TURN_CERT_PATH": "/tls/fullchain.pem", "settings.LIVEKIT_TURN_KEY_PATH": "/tls/privkey.pem",
	}); err != nil {
		t.Fatal(err)
	}
	renderRelease := func(version string) (*release.Manifest, []Object) {
		images := map[string]string{"livekit": "voice:" + version, "prometheus": "metrics:" + version}
		for _, role := range []string{"backend", "frontend", "clamav", "capacity", "postgres", "garage", "dragonfly", "caddy", "loki", "grafana"} {
			images[role] = role + ":stable"
		}
		list, err := render.KubernetesWithFiles(s, render.Options{Namespace: "test", Backend: images["backend"], Frontend: images["frontend"], Images: images})
		if err != nil {
			t.Fatal(err)
		}
		return &release.Manifest{Images: images}, list["items"].([]Object)
	}
	var m Maintenance
	m.Source, m.Previous = renderRelease("old")
	m.Target, m.Desired = renderRelease("new")
	next, order, err := m.inventory("test")
	if err != nil {
		t.Fatal(err)
	}
	for _, r := range []Resource{{"Deployment", "livekit"}, {"StatefulSet", "prometheus"}} {
		if !slices.Contains(order, r) {
			t.Fatal("missing service restart", r)
		}
		spec := next[r]["spec"].(Object)
		count := spec["replicas"]
		spec["replicas"] = 2
		if _, _, err := m.inventory("test"); err == nil {
			t.Fatal("accepted topology change", r)
		}
		spec["replicas"] = count
	}
}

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
	// New releases keep the sidecar pinned while changing both application images.
	stable := func(version string) map[Resource]Object {
		images := map[string]string{"backend": "backend:" + version, "frontend": "frontend:" + version, "capacity": "reporter:stable"}
		images["clamav"] = "scanner:" + version
		for _, role := range []string{"postgres", "garage", "dragonfly", "caddy"} {
			images[role] = role + ":stable"
		}
		list, err := render.KubernetesWithFiles(s, render.Options{Namespace: "test", Backend: images["backend"], Frontend: images["frontend"], Images: images})
		if err != nil {
			t.Fatal(err)
		}
		items, err := index("test", list["items"].([]Object))
		if err != nil {
			t.Fatal(err)
		}
		return items
	}
	before, after := stable("old"), stable("new")
	scanner := Resource{"StatefulSet", "clamav"}
	updates, _, err := rolloutChanges(before, after, false, "scanner:old", "scanner:new")
	if err != nil || len(updates) < 2 || updates[0] != scanner {
		t.Fatalf("scanner must roll out before applications: %v, %v", updates, err)
	}
	if _, _, err = rolloutChanges(before, after, false, "scanner:unexpected", "scanner:new"); err == nil {
		t.Fatal("unverified scanner change")
	}
	after[scanner]["spec"].(Object)["replicas"] = 2
	if _, _, err = rolloutChanges(before, after, false, "scanner:old", "scanner:new"); err == nil {
		t.Fatal("scanner rollout allowed a topology change")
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

func TestUnreadyRollbackSource(t *testing.T) {
	c := Client{target: Target{ClusterUID: "uid", Namespace: "test"}}
	api := `{"metadata":{"generation":2},"spec":{"replicas":1},"status":{"observedGeneration":2}}`
	c.run = func(ctx context.Context, b []byte, a ...string) ([]byte, error) {
		if a[1] == "namespace" {
			return []byte("uid"), nil
		}
		return []byte(api), nil
	}
	if !c.transitionSourceReady(context.Background(), true) || c.Ready(context.Background()) {
		t.Fatal("unready source is rollback-only")
	}
	for _, api = range []string{
		`{"metadata":{"generation":2},"spec":{"replicas":0},"status":{"observedGeneration":2,"readyReplicas":1}}`,
		`{"metadata":{"generation":2},"spec":{"replicas":1},"status":{"observedGeneration":1}}`,
		"",
	} {
		if c.transitionSourceReady(context.Background(), true) {
			t.Fatal("inactive or changing source allowed", api)
		}
	}
}
