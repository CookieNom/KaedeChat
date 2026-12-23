package kubernetes

import (
	"context"
	"encoding/json"
	"slices"
	"strings"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/legacy"
)

func TestAdoptionRequiresCurrentIdentityAndBoundVolumes(t *testing.T) {
	ns := "fixture"
	pod := Object{"containers": []Object{{"name": "api", "image": "backend:test"}}}
	app := Object{"kind": "Deployment", "metadata": Object{"namespace": ns, "name": "api"}, "spec": Object{"replicas": 1, "template": Object{"spec": pod}}}
	pvc := Object{"kind": "PersistentVolumeClaim", "metadata": Object{"namespace": ns, "name": "postgres-data"}}
	items := []Object{pvc, app}
	digest, err := legacy.Digest([]Object{pvc})
	if err != nil {
		t.Fatal(err)
	}
	record := map[string]string{"schema": strings.Repeat("b", 64), "migration_manifest": "{}", "infrastructure": digest}
	c := Client{target: Target{ClusterUID: "pin", Namespace: ns}}
	image := "backend:test"
	phase := "Bound"
	data := func(v any) []byte {
		raw, e := json.Marshal(v)
		if e != nil {
			t.Fatal(e)
		}
		return raw
	}
	live := func(kind string) []byte {
		if kind == "PersistentVolumeClaim" {
			return data(Object{"kind": kind, "metadata": Object{"namespace": ns, "name": "postgres-data", "uid": "pv-uid"}, "status": Object{"phase": phase}, "spec": Object{"volumeName": "disk"}})
		}
		return data(Object{"kind": "Deployment", "metadata": Object{"namespace": ns, "name": "api", "generation": 1}, "spec": app["spec"], "status": Object{"observedGeneration": 1, "readyReplicas": 1, "updatedReplicas": 1}})
	}
	c.run = func(ctx context.Context, b []byte, args ...string) ([]byte, error) {
		switch args[0] {
		case "exec":
			if args[len(args)-1] == identityCheck {
				return nil, nil
			}
			return data(record), nil
		case "get":
			switch args[1] {
			case "namespace":
				return []byte("pin"), nil
			case "pods":
				return data(Object{"items": []Object{{
					"metadata": Object{"labels": Object{"app": "api"}},
					"spec":     Object{"containers": []Object{{"name": "api", "image": image}}},
					"status":   Object{"phase": "Running", "containerStatuses": []Object{{"name": "api", "imageID": "immutable", "ready": true}}},
				}}}), nil
			default:
				return live(args[1]), nil
			}
		case "apply":
			if !slices.Contains(args, "--dry-run=server") {
				t.Fatal("adoption mutated a live resource")
			}
			var obj Object
			if err := json.Unmarshal(b, &obj); err != nil {
				t.Fatal(err)
			}
			return live(obj["kind"].(string)), nil
		}
		t.Fatalf("unexpected mutation %s", args[0])
		return nil, nil
	}
	actual, err := c.InspectLegacy(context.Background(), items, record)
	if err != nil || actual.Bindings["postgres-data"] != "pv-uid/disk" || actual.Images["api/api"] != "immutable" {
		t.Fatal("missing release identity", err)
	}
	phase = "Pending"
	if _, err = c.InspectLegacy(context.Background(), items, record); err == nil {
		t.Fatal("unbound storage accepted")
	}
	phase = "Bound"
	image = "unexpected"
	if _, err = c.InspectLegacy(context.Background(), items, record); err == nil {
		t.Fatal("unexpected image accepted")
	}
}
