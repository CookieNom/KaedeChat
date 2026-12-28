package kubernetes

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func TestSharedModelClaim(t *testing.T) {
	client := Client{target: Target{ClusterUID: "uid", Namespace: "chat"}}
	configured, err := config.New("production", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	configured.Config.Settings["KAEDE_MEDIA_STICKER_BACKGROUND_REMOVAL_ENABLED"] = "true"
	volume := Object{"persistentVolumeClaim": Object{"claimName": "rembg-models", "readOnly": true}}
	pod := Object{"volumes": []Object{volume}}
	worker := Object{"kind": "Deployment", "metadata": Object{"name": "worker"}, "spec": Object{"template": Object{"spec": pod}}}
	for _, tc := range []struct {
		mode, phase string
		ok          bool
	}{
		{"ReadWriteOnce", "Bound", false},
		{"ReadOnlyMany", "Pending", false},
		{"ReadOnlyMany", "Bound", true},
		{"ReadWriteMany", "Bound", true},
	} {
		client.run = func(_ context.Context, _ []byte, args ...string) ([]byte, error) {
			if args[1] == "namespace" {
				return []byte("uid"), nil
			}
			return json.Marshal(Object{"spec": Object{"accessModes": []string{tc.mode}}, "status": Object{"phase": tc.phase}})
		}
		err := client.CheckWorkerCapacity(context.Background(), configured.Config, []Object{worker})
		if (err == nil) != tc.ok {
			t.Fatal(tc, err)
		}
	}
}

func TestWorkerFits(t *testing.T) {
	var node observedItem
	if err := json.Unmarshal([]byte(`{
 "metadata":{"labels":{"zone":"a","pool":"media"}},
 "spec":{"taints":[{"key":"dedicated","value":"media","effect":"NoSchedule"}]},
 "status":{"conditions":[{"type":"Ready","status":"True"}],
 "allocatable":{"cpu":"1500m","memory":"2097152Ki","ephemeral-storage":"4294967296000m"}}}`), &node); err != nil {
		t.Fatal(err)
	}
	placement := &config.WorkerPlacement{NodeSelector: map[string]string{"pool": "media"}}
	pool := config.Pool{Placement: placement, Resources: &config.WorkerResources{Requests: config.ResourceBudget{CPUMillis: 750, MemoryMiB: 1024, ScratchMiB: 2048}}}
	nodes := []observedItem{node, node}
	if workerFits(nodes, pool, 1, false, "") {
		t.Fatal("untolerated taint")
	}
	placement.Tolerations = []config.Toleration{{Key: "dedicated", Value: "media", Effect: "NoSchedule"}}
	if !workerFits(nodes, pool, 4, false, "") || workerFits(nodes, pool, 3, true, "") || workerFits(nodes, pool, 2, false, "zone") {
		t.Fatal("shared volume or zone constraint ignored")
	}
	nodes[1].Metadata.Labels = map[string]string{"zone": "b", "pool": "media"}
	if !workerFits(nodes, pool, 4, false, "zone") {
		t.Fatal("expected two eligible domains")
	}
	for _, key := range []string{"memory", "cpu", "ephemeral-storage"} {
		a := node.Status.Allocatable
		old := a[key]
		a[key] = map[string]string{"memory": "2047Mi", "cpu": "1499m", "ephemeral-storage": "4294967295"}[key]
		if workerFits(nodes, pool, 4, false, "zone") {
			t.Errorf("overcommitted %s", key)
		}
		a[key] = old
	}
	nodes[1].Spec.Unschedulable = true
	if workerFits(nodes, pool, 3, false, "") {
		t.Fatal("counted cordoned node")
	}
	placement.NodeSelector["missing"] = ""
	if workerFits(nodes, pool, 1, false, "") {
		t.Fatal("absent label matched empty selector")
	}
}
