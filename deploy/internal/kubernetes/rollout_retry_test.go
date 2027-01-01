package kubernetes

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func TestCheckRetryGuards(t *testing.T) {
	c := Client{target: Target{Namespace: "lab"}}
	for _, test := range []struct {
		name, owner, condition string
		reject                 bool
	}{
		{"preflight", "other", "Failed", true},
		{"storage-init", "kaede", "Failed", true}, // no lease
		{"migrate", "kaede", "Failed", true},
		{"preflight", "kaede", "Complete", false},
		{"preflight", "kaede", "FailureTarget", false},
	} {
		c.run = func(_ context.Context, _ []byte, args ...string) ([]byte, error) {
			if args[0] != "get" || args[1] != "job" {
				t.Fatal("unsafe job operation", args)
			}
			return json.Marshal(Object{"metadata": Object{"name": test.name, "namespace": "lab", "uid": "job", "resourceVersion": "2", "labels": Object{"app.kubernetes.io/part-of": "kaede"}, "managedFields": []Object{{"manager": test.owner, "operation": "Apply"}}}, "status": Object{"conditions": []Object{{"type": test.condition, "status": "True"}}}})
		}
		if err := c.clearFailedCheck(context.Background(), test.name); (err != nil) != test.reject {
			t.Fatal(test, err)
		}
	}
}

func TestInstallPreviewsExternalBrokerOnly(t *testing.T) {
	c := Client{target: Target{Namespace: "lab", ClusterUID: "test"}}
	c.run = func(_ context.Context, _ []byte, args ...string) ([]byte, error) {
		if args[0] != "get" {
			t.Fatal("unexpected preview operation", args)
		}
		if args[1] == "namespace" && args[2] == "kube-system" {
			return []byte("test"), nil
		}
		return nil, nil
	}
	item := func(kind, name string) Object {
		return Object{"kind": kind, "metadata": Object{"namespace": "lab", "name": name}}
	}
	items := []Object{item("Job", "preflight"), item("Cluster", "kaede-pg")}
	for _, bundled := range []bool{false, true} {
		if bundled {
			items = append(items, item("StatefulSet", "dragonfly"))
		}
		changes, err := c.PreviewInstall(t.Context(), items, "")
		if err != nil {
			t.Fatal(err)
		}
		verify := false
		for _, change := range changes {
			if change.Action == "verify-broker" {
				verify = true
			}
		}
		if verify == bundled {
			t.Fatalf("bundled=%t, unexpected broker checks: %v", bundled, changes)
		}
	}
}

func TestDisposableFailedPreflight(t *testing.T) {
	file := os.Getenv("KAEDECTL_TEST_KUBECONFIG")
	if file == "" {
		t.Skip("requires a disposable cluster")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	defer cancel()
	c, err := Connect(ctx, Target{Kubeconfig: file, Context: os.Getenv("KAEDECTL_TEST_CONTEXT"), ClusterUID: os.Getenv("KAEDECTL_TEST_UID"), Namespace: "kaedectl-lease-test"})
	if err != nil {
		t.Fatal(err)
	}
	// Use a zero-completion Job for success and a short deadline for
	// failure. Neither case pulls an image or runs application code.
	job := func(name string, success bool) Object {
		spec := Object{"activeDeadlineSeconds": 2, "backoffLimit": 0, "template": Object{"spec": Object{
			"restartPolicy": "Never", "containers": []Object{{"name": "test", "image": "invalid.local/absent:never", "imagePullPolicy": "Never"}},
		}}}
		if success {
			spec["completions"] = 0
			spec["activeDeadlineSeconds"] = 30
		}
		return Object{"apiVersion": "batch/v1", "kind": "Job", "metadata": Object{"name": name, "namespace": c.target.Namespace, "labels": Object{"app.kubernetes.io/part-of": "kaede"}}, "spec": spec}
	}
	ns := Object{"apiVersion": "v1", "kind": "Namespace", "metadata": Object{"name": c.target.Namespace}}
	// A pending claim is normal before storage starts. No provisioner exists
	// for this synthetic class, so this check allocates no persistent volume.
	claim := Object{"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": Object{"name": "test-claim", "namespace": c.target.Namespace, "labels": Object{"app.kubernetes.io/part-of": "kaede"}}, "spec": Object{"storageClassName": "absent-test-class", "accessModes": []string{"ReadWriteOnce"}, "resources": Object{"requests": Object{"storage": "1Gi"}}}}
	items := []Object{ns, job("preflight", false), job("storage-init", false), claim}
	original, _ := Fingerprint(items)
	checkpoints := 0
	save := func() error { checkpoints++; return nil }
	if err := c.Install(ctx, items, map[string]string{}, "", save); !errors.Is(err, config.ErrPreflight) {
		t.Fatal("expected failed initial check", err)
	}
	items[1] = job("preflight", true)
	corrected, _ := Fingerprint(items)
	if changes, err := c.PreviewInstall(ctx, items, original); err != nil || len(changes) == 0 || changes[len(changes)-1].Action != "retry" {
		t.Fatal("failed preflight preview", changes, err)
	}
	if err := c.Install(ctx, items, map[string]string{}, original, save); err == nil || !strings.Contains(err.Error(), "job/storage-init failed") {
		t.Fatal("expected corrected preflight to advance to storage", err)
	}
	if checkpoints != 2 {
		t.Fatal("missing local checkpoint")
	}
	items[1] = job("preflight", false)
	if _, err := c.PreviewInstall(ctx, items, corrected); err == nil {
		t.Fatal("preview allowed changed inputs after storage")
	}
	if err := c.Install(ctx, items, map[string]string{}, corrected, save); err == nil || checkpoints != 2 {
		t.Fatal("accepted correction after storage started")
	}
}
