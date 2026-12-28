package kubernetes

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"slices"
	"strings"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/infra"
	"github.com/CookieNom/KaedeChat/deploy/internal/platform"
)

func TestDiscoverIsReadOnly(t *testing.T) {
	ctx := context.Background()
	c := Client{target: Target{Namespace: "chat", Context: "lab", ClusterUID: "uid"}}
	c.run = func(_ context.Context, data []byte, args ...string) ([]byte, error) {
		if len(data) != 0 {
			t.Fatal("sent payload in discovery")
		}
		switch args[0] {
		case "version":
			return []byte(`{"serverVersion":{"gitVersion":"v1.34.0"}}`), nil
		case "api-versions":
			return []byte("v1\ngateway.networking.k8s.io/v1\n"), nil
		case "get":
			switch args[1] {
			case "namespace":
				return []byte("uid"), nil
			case "nodes":
				return []byte(`{"items":[{"metadata":{"labels":{"topology.kubernetes.io/zone":"a"}},"spec":{"podCIDRs":["10.42.1.0/24"]},"status":{"conditions":[{"type":"Ready","status":"True"}]}},{"metadata":{"name":"not-ready"}}]}`), nil
			case "deployments":
				return []byte(`{"items":[
                {"metadata":{"labels":{"app.kubernetes.io/name":"cloudnative-pg"}},"spec":{"template":{"spec":{"containers":[{"image":"ghcr.io/cloudnative-pg/cloudnative-pg:1.31.0"}]}}},"status":{"conditions":[{"type":"Available","status":"True"}]}},
                {"metadata":{"labels":{"app":"barman-cloud"}},"spec":{"template":{"spec":{"containers":[{"image":"ghcr.io/cloudnative-pg/plugin-barman-cloud:v0.16.0"}]}}},"status":{"conditions":[{"type":"Available","status":"True"}]}}
            ]}`), nil
			case "storageclasses.storage.k8s.io":
				return []byte(`{"items":[{"metadata":{"name":"test"},"allowVolumeExpansion":true}]}`), nil
			default:
				return nil, errors.New("unavailable")
			}
		default:
			t.Fatalf("unexpected operation %s", args[0])
			return nil, nil
		}
	}
	e, err := c.Discover(ctx, "kubernetes", "lab")
	if err != nil {
		t.Fatal(err)
	}
	if e.Platform.CNPG != "1.31.0" || e.Platform.BackupPlugin != "0.16.0" {
		t.Fatalf("missing upstream operator versions: %+v", e.Platform)
	}
	if e.Cluster.Nodes != 1 || len(e.Cluster.Domains) != 1 || len(e.Storage) != 1 || e.Storage[0].Enforcement != infra.Unknown || e.Network.Policy != infra.Unknown {
		t.Fatal("inferred unverified capabilities")
	}
}
func TestComponentLifecycle(t *testing.T) {
	const yaml = `apiVersion: v1
kind: ConfigMap
metadata:
  namespace: platform
  name: controller
data:
  mode: test
`
	ctx := context.Background()
	c := Client{target: Target{Namespace: "platform", ClusterUID: "uid"}}
	var held lease
	var live Object
	writes := 0
	c.run = func(_ context.Context, raw []byte, args ...string) ([]byte, error) {
		switch args[0] {
		case "api-versions":
			return []byte("v1"), nil
		case "get":
			switch args[1] {
			case "namespace":
				return []byte("uid"), nil
			case "lease.coordination.k8s.io":
				if held.Metadata.Version == "" {
					return nil, nil
				}
				return json.Marshal(held)
			case "ConfigMap":
				if live == nil {
					return nil, nil
				}
				return json.Marshal(live)
			}
		case "replace", "create", "apply":
			var doc Object
			if err := json.Unmarshal(raw, &doc); err != nil {
				return nil, err
			}
			if doc["kind"] == "Lease" {
				if err := json.Unmarshal(raw, &held); err != nil {
					return nil, err
				}
				held.Metadata.Version += "1"
				return nil, nil
			}
			if args[0] == "apply" && (!slices.Contains(args, "--force-conflicts") || doc["metadata"].(Object)["uid"] != "resource-id" || doc["metadata"].(Object)["resourceVersion"] != "1") {
				t.Fatal("missing pinned migration of create ownership")
			}
			if slices.Contains(args, "--dry-run=server") {
				return raw, nil
			}
			if args[0] != "create" {
				t.Fatal("unexpected write")
			}
			writes++
			live = doc
			live["metadata"].(Object)["managedFields"] = []Object{{"manager": "kaede-platform", "operation": "Update"}}
			live["metadata"].(Object)["uid"] = "resource-id"
			live["metadata"].(Object)["resourceVersion"] = "1"
			return nil, nil
		}
		return nil, errors.New("unexpected operation")
	}
	component, err := platform.ParseComponent("cert-manager", "1.2.3", "platform", []byte(yaml))
	if err != nil {
		t.Fatal(err)
	}
	plan, err := c.Component(ctx, component, "")
	if err != nil || len(plan.Changes) != 1 || writes != 0 {
		t.Fatalf("unexpected plan %v", err)
	}
	if _, err = c.Component(ctx, component, strings.Repeat("0", 64)); err == nil || writes != 0 {
		t.Fatal("stale approval changed resources")
	}
	applied, err := c.Component(ctx, component, plan.Digest)
	if err != nil || !applied.Applied || writes != 1 {
		t.Fatalf("apply failed %v", err)
	}
	again, err := c.Component(ctx, component, "")
	if err != nil || again.Changes[0].Action != "unchanged" {
		t.Fatalf("no-op failed %v", err)
	}
	delete(live["metadata"].(Object), "labels")
	if _, err = c.Component(ctx, component, ""); err == nil {
		t.Fatal("adopted unmanaged object")
	}
	for _, bad := range []string{strings.Replace(yaml, "platform", "different", 1), strings.Replace(yaml, "ConfigMap", "Secret", 1), yaml + "---\n" + yaml, strings.Replace(yaml, "mode: test", "image: floating", 1)} {
		if _, err = platform.ParseComponent("cert-manager", "1.2.3", "platform", []byte(bad)); err == nil {
			t.Fatal("unsafe component accepted")
		}
	}
}
func TestManagedDatabaseOrdering(t *testing.T) {
	before := func(kind, name string) int { return priority(Resource{Kind: kind, Name: name}) }
	if !(before("Secret", "kaede-pg-owner") < before("Cluster", "kaede-pg") && before("Cluster", "kaede-pg") < before("Job", "migrate") && before("Deployment", "edge-limits") < before("HTTPRoute", "kaede")) {
		t.Fatal("unsafe rollout order")
	}
	c := Client{run: func(_ context.Context, _ []byte, args ...string) ([]byte, error) {
		if args[1] != "Cluster.postgresql.cnpg.io" {
			t.Fatal("ambiguous resource kind")
		}
		return []byte(`{"spec":{"instances":3},"status":{"readyInstances":3,"conditions":[{"type":"Ready","status":"True"}]}}`), nil
	}}
	if err := c.wait(context.Background(), Resource{Kind: "Cluster", Name: "kaede-pg"}); err != nil {
		t.Fatal(err)
	}
}

func TestManagedDatabaseCapacityGate(t *testing.T) {
	const row = `{"device":"kaede-pg-2","measured_at":123,"total_bytes":4294967296,"state":"normal"}`
	report := `{"capacity":{"enabled":true,"resources":{"postgres":` + row + `,"wal":` + row + `}}}`
	if !databaseCapacityReady([]byte(report)) {
		t.Fatal("rejected fresh shared database and WAL report")
	}
	for _, invalid := range []string{
		strings.Replace(report, "wal", "unrelated", 1),
		strings.ReplaceAll(report, "normal", "stale"),
		strings.ReplaceAll(report, "measured_at", "sampled_at"),
		strings.Replace(report, "kaede-pg-2", "other", 1),
		strings.Replace(report, "true", "false", 1),
	} {
		if databaseCapacityReady([]byte(invalid)) {
			t.Fatalf("accepted incomplete capacity report %s", invalid)
		}
	}
}

func TestControllerVersionsRequireConsistentEvidence(t *testing.T) {
	var item observedItem
	item.Metadata.Labels = map[string]string{platform.Owner: "cloudnative-pg", platform.Release: "1.31.0"}
	item.Spec.Template.Spec.Containers = []struct{ Image string }{{"mirror:5000/path/cloudnative-pg@sha256:" + strings.Repeat("a", 64)}}
	if item.controllerVersion("cloudnative-pg", "cloudnative-pg") != "1.31.0" {
		t.Fatal("pinned package version missing")
	}
	for _, tag := range []string{"latest", "v1.30.0", "1.31.0-rc1"} {
		item.Spec.Template.Spec.Containers[0].Image = "mirror:5000/path/cloudnative-pg:" + tag
		if item.controllerVersion("cloudnative-pg", "cloudnative-pg") != "" {
			t.Fatalf("accepted conflicting image tag %s", tag)
		}
	}
}

func TestDisposableComponentUpdate(t *testing.T) {
	file := os.Getenv("KAEDECTL_TEST_KUBECONFIG")
	if file == "" {
		t.Skip("requires a disposable cluster")
	}
	ctx := context.Background()
	c, err := Connect(ctx, Target{Kubeconfig: file, Context: os.Getenv("KAEDECTL_TEST_CONTEXT"), ClusterUID: os.Getenv("KAEDECTL_TEST_UID"), Namespace: "kaedectl-lease-test"})
	if err != nil {
		t.Fatal(err)
	}
	component := func(version string) platform.Component {
		obj, err := platform.ParseComponent("cert-manager", version, c.target.Namespace, []byte("apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: component-update-check\n  namespace: kaedectl-lease-test\ndata:\n  version: "+version+"\n"))
		if err != nil {
			t.Fatal(err)
		}
		return obj
	}
	for i, action := range []string{"create", "apply", "unchanged"} {
		target := component([]string{"1.0.0", "1.1.0", "1.1.0"}[i])
		plan, err := c.Component(ctx, target, "")
		if err != nil || len(plan.Changes) != 1 || plan.Changes[0].Action != action {
			t.Fatalf("expected %s: %+v %v", action, plan, err)
		}
		if action != "unchanged" {
			if _, err = c.Component(ctx, target, plan.Digest); err != nil {
				t.Fatal(err)
			}
		}
	}
	if _, err = c.run(ctx, nil, "patch", "configmap", "component-update-check", "--field-manager=independent", "--type=merge", "-p", `{"data":{"version":"external"}}`); err != nil {
		t.Fatal(err)
	}
	if _, err = c.Component(ctx, component("1.2.0"), ""); err == nil {
		t.Fatal("would override a different field manager")
	}
}

func TestReadyNodes(t *testing.T) {
	pod := func(host, ready, deleting string) observedItem {
		var p observedItem
		p.Spec.NodeName = host
		p.Metadata.DeletionTimestamp = deleting
		p.Status.Conditions = []struct{ Type, Status string }{{"Ready", ready}}
		return p
	}
	pods := []observedItem{pod("first", "True", ""), pod("first", "True", ""), pod("second", "False", ""), pod("third", "True", "pending")}
	if readyNodes(pods) != 1 || readyNodes(append(pods, pod("second", "True", ""))) != 2 {
		t.Fatal("incorrect ready node count")
	}
}
