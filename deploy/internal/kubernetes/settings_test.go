package kubernetes

import (
	"encoding/json"
	"os"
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
	if err = s.Config.Set("settings.KAEDE_KLIPY_ENABLED", "true"); err != nil {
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
	t.Run("external S3 session credentials", func(t *testing.T) {
		s, err := s.Copy()
		if err != nil {
			t.Fatal(err)
		}
		if e := s.Config.SetFields(map[string]string{
			"settings.KAEDE_MEDIA_STORAGE_BACKEND": "s3",
			"settings.KAEDE_MEDIA_S3_ENDPOINT":     "https://storage.example.org",
			"settings.KAEDE_MEDIA_PUBLIC_BASE_URL": "https://media.example.org",
		}); e != nil {
			t.Fatal(e)
		}
		keys := filepath.Join(t.TempDir(), "keys")
		if e := os.WriteFile(keys, []byte("KAEDE_MEDIA_S3_ACCESS_KEY=replacement-access-key\nKAEDE_MEDIA_S3_SECRET_KEY=replacement-secret-key\nKAEDE_MEDIA_S3_SESSION_TOKEN=temporary-session-token\n"), 0600); e != nil {
			t.Fatal(e)
		}
		next, _, e := s.PrepareSecret("media-s3", keys, true)
		if e != nil {
			t.Fatal(e)
		}
		if e = config.CompatibleSettings(s, next); e != nil {
			t.Fatal(e)
		}
		a, b := inventory(s), inventory(next)
		updates, _, e := applicationChanges(a, b, true)
		if e != nil {
			t.Fatal(e)
		}
		job := Resource{"Job", "storage-init"}
		if a[job] == nil || b[job] == nil || sameResource(a[job], b[job]) {
			t.Fatal("storage probe retained old credentials")
		}
		for _, role := range []string{"api", "public", "worker"} {
			if !slices.Contains(updates, Resource{"Deployment", role}) {
				t.Fatalf("missing %s rollout: %v", role, updates)
			}
		}
		if slices.Contains(updates, Resource{"Deployment", "gateway"}) {
			t.Fatal("gateway should not receive storage credentials")
		}
	})
	before, after := inventory(old), inventory(s)
	updates, inputs, err := applicationChanges(before, after, true)
	if err != nil {
		t.Fatal(err)
	}
	if !slices.Contains(updates, Resource{"Deployment", "api"}) || len(inputs) == 0 {
		t.Fatalf("missing API rollout or mounted input: %v %v", updates, inputs)
	}
	if slices.Contains(updates, Resource{"Deployment", "worker"}) {
		t.Fatal("enabling GIF search restarted the worker")
	}
	if _, _, err = applicationChanges(before, after, false); err == nil {
		t.Fatal("allowed a settings change during a release upgrade")
	}
	delete(after, Resource{"Deployment", "api"})
	if _, _, err = applicationChanges(before, after, true); err == nil {
		t.Fatal("allowed workload deletion")
	}
}

func TestStoredInventoryAcrossRendererChange(t *testing.T) {
	path := filepath.Join(t.TempDir(), "kaede.yaml")
	s, err := config.New("production", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	if err = s.Save(path); err != nil {
		t.Fatal(err)
	}
	renderList := func(backend string) []Object {
		list, e := render.KubernetesWithFiles(s, render.Options{Namespace: "test", Backend: backend})
		if e != nil {
			t.Fatal(e)
		}
		return list["items"].([]Object)
	}
	original := renderList("backend:v1")
	candidate := renderList("backend:v2")
	hash, err := Fingerprint(original)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = config.InstalledInventory(path, hash, original); err != nil {
		t.Fatal(err)
	}
	if _, err = config.InstalledInventory(path, hash, candidate); err == nil {
		t.Fatal("unverified fallback accepted")
	}
	if err = config.SaveInventory(path, hash, original); err != nil {
		t.Fatal(err)
	}
	saved, err := config.InstalledInventory(path, hash, candidate)
	if err != nil {
		t.Fatal(err)
	}
	if actual, e := Fingerprint(saved); e != nil || actual != hash {
		t.Fatal("inventory changed during reload")
	}
	if err = config.SaveInventory(path, hash, candidate); err == nil {
		t.Fatal("overwrote saved release")
	}
	before, _ := index("test", saved)
	after, _ := index("test", original)
	updates, inputs, err := applicationChanges(before, after, false)
	if err != nil || len(updates)+len(inputs) != 0 {
		t.Fatal("JSON round trip introduced drift", err)
	}
	file := filepath.Join(filepath.Dir(path), ".kaede", "state", "inventory-"+hash+".json")
	if err = os.WriteFile(file, []byte("[]"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err = config.InstalledInventory(path, hash, original); err == nil {
		t.Fatal("tampering hidden by fallback")
	}
	if err = config.SaveInventory(path, hash, original); err == nil {
		t.Fatal("replay hid damaged inventory")
	}
}

func TestManagedSettingsRollout(t *testing.T) {
	gate := Resource{"Deployment", "gateway"}
	pdb := Resource{"PodDisruptionBudget", "gateway"}
	route := Resource{"HTTPRoute", "kaede"}
	inv := func(count int, hosts ...string) map[Resource]Object {
		return map[Resource]Object{
			gate:  {"spec": Object{"replicas": count}},
			pdb:   {"spec": Object{"minAvailable": count - 1, "selector": Object{"matchLabels": Object{"app": "gateway"}}}},
			route: {"spec": Object{"hostnames": hosts, "rules": []Object{{"name": "edge"}}}},
		}
	}
	old := inv(2, "chat.example.org")
	next := inv(3, "chat.example.org", "push.chat.example.org")
	for _, pair := range [][2]map[Resource]Object{{old, next}, {next, old}} {
		updates, _, err := applicationChanges(pair[0], pair[1], true)
		if err != nil || !slices.Equal(updates, []Resource{gate, pdb, route}) {
			t.Fatal("unexpected rollout order", updates, err)
		}
	}
	for _, bad := range []struct {
		resource Resource
		key      string
		value    any
	}{
		{route, "hostnames", []string{"chat.example.org", "other.example.org"}},
		{route, "rules", []Object{{"name": "different"}}},
		{pdb, "minAvailable", 0},
		{pdb, "selector", Object{}},
	} {
		changed := inv(3, "chat.example.org", "push.chat.example.org")
		changed[bad.resource]["spec"].(Object)[bad.key] = bad.value
		if _, _, err := applicationChanges(old, changed, true); err == nil {
			t.Fatal("unreviewed change", bad.key)
		}
	}
}

func TestRouteReadinessRequiresCurrentListener(t *testing.T) {
	refs := []gatewayRef{{Name: "gw", Namespace: "gateway", SectionName: "tls"}}
	var statuses []routeParent
	if err := json.Unmarshal([]byte(`[{"parentRef":{"name":"gw","namespace":"gateway","sectionName":"tls"},"conditions":[{"type":"Accepted","status":"True","observedGeneration":3},{"type":"ResolvedRefs","status":"True","observedGeneration":2}]}]`), &statuses); err != nil {
		t.Fatal(err)
	}
	if routeReady(3, refs, statuses) {
		t.Fatal("accepted stale resolution")
	}
	statuses[0].Conditions[1].ObservedGeneration = 3
	if !routeReady(3, refs, statuses) {
		t.Fatal("current route not recognized")
	}
	refs[0].SectionName = "other"
	if routeReady(3, refs, statuses) {
		t.Fatal("wrong listener accepted")
	}
}
