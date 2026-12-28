package kubernetes

import (
	"context"
	"encoding/json"
	"os"
	"testing"
)

func TestDisposablePreview(t *testing.T) {
	file := os.Getenv("KAEDECTL_TEST_KUBECONFIG")
	if file == "" {
		t.Skip("requires a disposable cluster")
	}
	ctx := context.Background()
	c, err := Connect(ctx, Target{Kubeconfig: file, Context: os.Getenv("KAEDECTL_TEST_CONTEXT"), ClusterUID: os.Getenv("KAEDECTL_TEST_UID"), Namespace: "kaedectl-lease-test"})
	if err != nil {
		t.Fatal(err)
	}
	item := func(v string) Object {
		return Object{"apiVersion": "v1", "kind": "ConfigMap", "metadata": Object{"namespace": c.target.Namespace, "name": "kaede-preview-test"}, "data": map[string]string{"test": v}}
	}
	original := []Object{item("original")}
	data, _ := json.Marshal(original[0])
	if _, err = c.run(ctx, data, "apply", "--server-side", "--field-manager=kaede", "-f", "-"); err != nil {
		t.Fatal(err)
	}
	for _, test := range []struct {
		old, next []Object
		want      string
		drift     bool
	}{
		{original, original, "", false},
		{original, []Object{item("updated")}, "update", false},
		{[]Object{item("other")}, original, "update", true},
		{original, nil, "retain", false},
		{nil, original, "ownership-conflict", false},
		{original, original, "", false},
	} {
		changes, err := c.Preview(ctx, test.old, test.next)
		if err != nil {
			t.Fatal(err)
		}
		if test.want == "" && len(changes) == 0 {
			continue
		}
		if len(changes) != 1 || changes[0].Action != test.want || changes[0].Drift != test.drift {
			t.Fatalf("want %s drift=%t, got %+v", test.want, test.drift, changes)
		}
	}
	claim := Object{"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": Object{"namespace": c.target.Namespace, "name": "expanded"}, "spec": Object{"accessModes": []string{"ReadWriteOnce"}, "storageClassName": "local-path", "resources": Object{"requests": Object{"storage": "20Gi"}}}}
	if err = c.write(ctx, "apply", withStorage(claim, "1Ti")); err != nil {
		t.Fatal(err)
	}
	saved := []Object{claim}
	if changes, err := c.Preview(ctx, saved, saved); err != nil || len(changes) != 0 || storageRequest(claim) != "20Gi" {
		t.Fatal("expanded claim reported as drift or modified inventory", changes, err)
	}
	deployment := func(name, image string) Object {
		labels := Object{"app": name}
		return Object{"apiVersion": "apps/v1", "kind": "Deployment", "metadata": Object{"namespace": c.target.Namespace, "name": name}, "spec": Object{"replicas": 0, "selector": Object{"matchLabels": labels}, "template": Object{"metadata": Object{"labels": labels}, "spec": Object{"containers": []Object{{"name": name, "image": image}}}}}}
	}
	// Backups use the scale subresource to stop and resume writers.
	// Exercise the real field manager before applying a later settings edit.
	// Pausing prevents the test Deployment from starting any containers.
	worker := func(count int) Object {
		item := deployment("resize-worker", "example:v1")
		spec := item["spec"].(Object)
		spec["paused"] = true
		spec["replicas"] = count
		return item
	}
	if err = c.write(ctx, "apply", worker(2)); err != nil {
		t.Fatal(err)
	}
	for _, counts := range [][2]string{{"2", "0"}, {"0", "2"}} {
		if err = c.change(ctx, "scale", "deployment/resize-worker", "--current-replicas="+counts[0], "--replicas="+counts[1]); err != nil {
			t.Fatal(err)
		}
	}
	changes, err := c.Preview(ctx, []Object{worker(2)}, []Object{worker(3)})
	if err != nil || len(changes) != 1 || changes[0].Action != "update" || changes[0].Drift {
		t.Fatalf("resize preview after writer restart: %v %v", changes, err)
	}
	if err = c.write(ctx, "apply", worker(3)); err != nil {
		t.Fatal(err)
	}
	if changes, err = c.Preview(ctx, []Object{worker(3)}, []Object{worker(3)}); err != nil || len(changes) != 0 {
		t.Fatalf("resize replay: %v %v", changes, err)
	}
	previous := []Object{deployment("first", "example:v1"), deployment("second", "example:v1")}
	next, err := index(c.target.Namespace, []Object{deployment("first", "example:v2"), deployment("second", "example:v2")})
	if err != nil {
		t.Fatal(err)
	}
	updates := []Resource{{"Deployment", "first"}, {"Deployment", "second"}}
	for _, obj := range []Object{next[updates[0]], previous[1]} {
		if err = c.write(ctx, "apply", obj); err != nil {
			t.Fatal(err)
		}
	}
	// Wait for the controller to write the initial rollout revision before
	// comparing the live object with server-side apply output.
	for _, r := range updates {
		if _, err = c.run(ctx, nil, "rollout", "status", "deployment/"+r.Name, "--timeout=15s"); err != nil {
			t.Fatal(err)
		}
	}
	if _, err = c.rolloutSource(ctx, previous, next, updates, false); err == nil {
		t.Fatal("implicit resume")
	}
	if _, err = c.rolloutSource(ctx, previous, next, updates, true); err != nil {
		t.Fatal(err)
	}
	if err = c.write(ctx, "apply", deployment("second", "example:v3")); err != nil {
		t.Fatal(err)
	}
	if _, err = c.rolloutSource(ctx, previous, next, updates, true); err == nil {
		t.Fatal("unexpected third image accepted")
	}

}

func TestRejectCrossNamespace(t *testing.T) {
	obj := Object{"kind": "Deployment", "metadata": Object{"name": "api", "namespace": "elsewhere"}}
	if _, err := index("example", []Object{obj}); err == nil {
		t.Fatal("cross-namespace workload accepted")
	}
}

func TestEmptyIngressIsOmittedByAPI(t *testing.T) {
	empty := Object{"podSelector": Object{}, "ingress": []any{}}
	live := Object{"podSelector": Object{}}
	if !projected(empty, live) {
		t.Fatal("empty ingress reported as drift")
	}
	live["ingress"] = []any{Object{}}
	if projected(empty, live) {
		t.Fatal("unexpected allow rule ignored")
	}
}

func TestAddedContainerConfigurationIsDrift(t *testing.T) {
	requested := Object{"name": "clamav", "image": "scanner"}
	live := Object{"name": "clamav", "image": "scanner", "terminationMessagePolicy": "File"}
	if !projected(requested, live) {
		t.Fatal("server default reported as drift")
	}
	live["env"] = []any{Object{"name": "CLAMAV_NO_FRESHCLAMD", "value": "true"}}
	if projected(requested, live) {
		t.Fatal("disabled signature updater was not detected")
	}
}

func TestRetainedInputRetry(t *testing.T) {
	r := Resource{"Secret", "api-0123456789abcdef"}
	meta := Object{"name": r.Name, "labels": Object{"app.kubernetes.io/part-of": "kaede"}}
	want := Object{"kind": r.Kind, "metadata": meta, "data": map[string]string{"key": "value"}}
	data := Object{"key": "value"}
	live := Object{"kind": r.Kind, "metadata": meta, "data": data}
	if !reusableInput(r, want, live) {
		t.Fatal("unchanged retained secret prevents retry")
	}
	data["extra"] = "another"
	if reusableInput(r, want, live) {
		t.Fatal("unexpected secret key accepted")
	}
	delete(data, "extra")
	meta["ownerReferences"] = []any{Object{}}
	if reusableInput(r, want, live) {
		t.Fatal("controller-managed secret accepted")
	}
}
