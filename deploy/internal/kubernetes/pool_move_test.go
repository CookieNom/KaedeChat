package kubernetes

import (
	"context"
	"errors"
	"os"
	"strings"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/render"
)

func TestPoolMoveInventory(t *testing.T) {
	s, err := config.New("production", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	inventory := func(pools map[string]config.Pool) []Object {
		pools["general"] = config.Pool{Roles: []string{"bots", "maintenance", "email", "federation", "safety", "push"}, Replicas: 1}
		s.Config.Workers = pools
		list, e := render.KubernetesWithFiles(s, render.Options{Namespace: "test"})
		if e != nil {
			t.Fatal(e)
		}
		return list["items"].([]Object)
	}
	old := inventory(map[string]config.Pool{"shared": {Roles: []string{"chat", "media", "image", "animation", "video"}, Replicas: 1}})
	next := inventory(map[string]config.Pool{"messages": {Roles: []string{"chat"}, Replicas: 1}, "files": {Roles: []string{"media", "image", "animation", "video"}, Replicas: 1}})
	m, err := newPoolMove("test", old, next)
	if err != nil || len(m.added) != 2 || len(m.removed) != 1 || len(m.overlap) == 0 {
		for r, v := range m.old {
			if !sameResource(v, m.next[r]) {
				t.Log(r)
			}
		}
		t.Fatal(err, len(m.added), len(m.removed), len(m.overlap))
	}
}

// Only the API diagnostics are simulated. Exercise actual admission,
// field ownership, foreground deletion and release journaling on K3s.
func TestDisposablePoolMove(t *testing.T) {
	file, image := os.Getenv("KAEDECTL_TEST_KUBECONFIG"), os.Getenv("KAEDECTL_TEST_IMAGE")
	if file == "" || image == "" {
		t.Skip("requires disposable cluster and image")
	}
	ctx := context.Background()
	ns := "kaedectl-pool-test"
	c, err := Connect(ctx, Target{Kubeconfig: file, Context: os.Getenv("KAEDECTL_TEST_CONTEXT"), ClusterUID: os.Getenv("KAEDECTL_TEST_UID"), Namespace: ns})
	if err != nil {
		t.Fatal(err)
	}
	deployment := func(name string) Object {
		labels := Object{"app": name}
		return Object{"apiVersion": "apps/v1", "kind": "Deployment", "metadata": Object{"name": name, "namespace": ns}, "spec": Object{"replicas": 1, "selector": Object{"matchLabels": labels}, "template": Object{"metadata": Object{"labels": labels}, "spec": Object{"terminationGracePeriodSeconds": 1, "containers": []Object{{"name": name, "image": image, "command": []string{"sleep", "600"}}}}}}}
	}
	inventory := func(names ...string) []Object {
		items := []Object{deployment("api")}
		var from []Object
		for _, name := range names {
			items = append(items, deployment("worker-"+name))
			from = append(from, Object{"podSelector": Object{"matchLabels": Object{"app": "worker-" + name}}})
		}
		return append(items, Object{"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy", "metadata": Object{"namespace": ns, "name": "pool-test"}, "spec": Object{"policyTypes": []string{"Ingress"}, "podSelector": Object{"matchLabels": Object{"app": "private-test"}}, "ingress": []Object{{"from": from}}}})
	}
	previous, desired := inventory("shared"), inventory("messages", "files")
	old := &config.Config{Workers: map[string]config.Pool{"shared": {Roles: []string{"chat", "media"}, Replicas: 1}}}
	next := &config.Config{Workers: map[string]config.Pool{"messages": {Roles: []string{"chat"}, Replicas: 1}, "files": {Roles: []string{"media"}, Replicas: 1}}}
	before := config.Deployment{Version: "local", Digest: "original", Revision: "one"}
	after := config.Deployment{Version: "local", Digest: "split", Revision: "two"}
	schema := strings.Repeat("a", 64)
	record := c.record("kaede-release", map[string]string{"backend": "test", "frontend": "test", "infrastructure": "test", "version": "local", "inventory": "original", "revision": "one", "migration_manifest": "test", "schema": schema})
	for _, obj := range append(previous, record) {
		if err = c.write(ctx, "apply", obj); err != nil {
			t.Fatal(err)
		}
	}
	for _, name := range []string{"api", "worker-shared"} {
		if err = c.wait(ctx, Resource{"Deployment", name}); err != nil {
			t.Fatal(err)
		}
	}
	run := c.run
	ready := false
	c.run = func(ctx context.Context, b []byte, args ...string) ([]byte, error) {
		if args[0] != "exec" {
			return run(ctx, b, args...)
		}
		if args[3] == "python" {
			return []byte(`{"schema":"` + schema + `","migration_manifest":"test"}`), nil
		}
		if !ready {
			return []byte(`{"ready":true,"destination_pools":{"chat,media":1}}`), nil
		}
		return []byte(`{"ready":true,"destination_pools":{"chat":1,"media":1}}`), nil
	}
	var last config.Deployment
	interrupted := errors.New("lost local record")
	journal := func(_ context.Context, d config.Deployment) error {
		if d == after && last.Phase == "application" {
			return interrupted
		}
		last = d
		return nil
	}
	if err = c.MovePools(ctx, previous, desired, old, next, before, after, journal); err == nil || last != before || !strings.Contains(err.Error(), "missing destination") {
		t.Fatalf("rollback %v %v", last, err)
	}
	verify := func(items []Object, absent ...string) {
		t.Helper()
		if changes, e := c.Preview(ctx, items, items); e != nil || len(changes) > 0 {
			t.Fatal(changes, e)
		}
		for _, name := range absent {
			var obj Object
			if found, e := c.get(ctx, "deployment", name, &obj); e != nil || found {
				t.Fatal(name, e)
			}
		}
	}
	verify(previous, "worker-messages", "worker-files")
	ready = true
	if err = c.MovePools(ctx, previous, desired, old, next, before, after, journal); !errors.Is(err, interrupted) {
		t.Fatal(err)
	}
	verify(desired, "worker-shared")
	if err = c.MovePools(ctx, previous, desired, old, next, before, last, func(_ context.Context, d config.Deployment) error { last = d; return nil }); err != nil || last != after {
		t.Fatal(last, err)
	}
}
