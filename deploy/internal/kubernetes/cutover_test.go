//go:build unix

package kubernetes

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/render"
)

func TestDisposableRecoveryIsolation(t *testing.T) {
	file := os.Getenv("KAEDECTL_TEST_KUBECONFIG")
	if file == "" {
		t.Skip("requires a disposable cluster")
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	const ns = "kaedectl-isolation-test"
	c, err := Connect(ctx, Target{Kubeconfig: file, Context: os.Getenv("KAEDECTL_TEST_CONTEXT"), ClusterUID: os.Getenv("KAEDECTL_TEST_UID"), Namespace: ns})
	if err != nil {
		t.Fatal(err)
	}
	if err := c.change(ctx, "create", "namespace", ns); err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := c.change(context.Background(), "delete", "namespace", ns, "--wait=false"); err != nil {
			t.Error(err)
		}
	}()
	if err := c.write(ctx, "create", recoveryPolicy(ns)); err != nil {
		t.Fatal(err)
	}
	if err := c.checkRecoveryIsolation(ctx); err != nil {
		t.Fatal(err)
	}
	if err := c.change(ctx, "patch", "networkpolicy", "recovery-only", "--type=merge", "-p", `{"spec":{"podSelector":{"matchLabels":{"app":"postgres"}}}}`); err != nil {
		t.Fatal(err)
	}
	if err := c.checkRecoveryIsolation(ctx); err == nil {
		t.Error("accepted isolation covering only PostgreSQL")
	}

	// Paused fixtures exercise real ownership changes without starting pods.
	labels := Object{"app": "probe"}
	spec := Object{"paused": true, "replicas": 2, "selector": Object{"matchLabels": labels},
		"template": Object{"metadata": Object{"labels": labels}, "spec": Object{"containers": []Object{{"name": "probe", "image": "example:v1"}}}}}
	for _, name := range []string{"lost", "confirmed"} {
		obj := Object{"apiVersion": "apps/v1", "kind": "Deployment", "metadata": Object{"namespace": ns, "name": name}, "spec": spec}
		run := c.run
		lost := errors.New("discarded create response")
		c.run = func(op context.Context, input []byte, args ...string) ([]byte, error) {
			out, err := run(op, input, args...)
			if name == "lost" && args[0] == "create" && err == nil {
				return nil, lost
			}
			return out, err
		}
		uid, err := c.createRestored(ctx, obj)
		c.run = run
		want := 2
		if name == "lost" {
			if !errors.Is(err, lost) {
				t.Fatal(err)
			}
			want = 0
		} else if err != nil {
			t.Fatal(err)
		}
		var live deployment
		if ok, err := c.get(ctx, "deployment", name, &live); err != nil || !ok || live.Spec.Replicas != want {
			t.Errorf("%s: got %d replicas, want %d: %v", name, live.Spec.Replicas, want, err)
		}
		if name == "confirmed" {
			if err := c.WithLease(ctx, func(op context.Context) error {
				return c.fenceStarted(op, []startedDeployment{{name, uid}})
			}); err != nil {
				t.Fatal(err)
			}
			if ok, err := c.get(ctx, "deployment", name, &live); err != nil || !ok || live.Spec.Replicas != 0 {
				t.Fatal("cutover cleanup left replicas enabled", err)
			}
		}
	}
}

// Simulate the API, including server dry runs, without a kubeconfig or daemon.
func TestVerifiedCutover(t *testing.T) {
	for _, failure := range []string{"namespace", "data", "scanner", "ownership", ""} {
		t.Run("failure-"+failure, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "kaede.yaml")
			s, e := config.New("production", "chat.example.org")
			if e != nil {
				t.Fatal(e)
			}
			if e = s.Save(path); e != nil {
				t.Fatal(e)
			}
			images := map[string]string{"backend": "test-backend", "frontend": "test-frontend"}
			list, e := render.KubernetesWithFiles(s, render.Options{Namespace: "test", Backend: images["backend"], Frontend: images["frontend"]})
			if e != nil {
				t.Fatal(e)
			}
			items := list["items"].([]Object)
			hash, e := Fingerprint(items)
			if e != nil {
				t.Fatal(e)
			}
			c := &Client{target: Target{Namespace: "test", ClusterUID: "cluster"}}
			d := config.Deployment{Profile: "production", Project: c.Identity(), Revision: s.Revision, Version: "1.0.0", Digest: hash, Phase: "isolated-verified", ArchiveSHA256: "archive", RecoverySHA256: "proof", NamespaceUID: "original"}
			if e = d.Record(path); e != nil {
				t.Fatal(e)
			}
			existing, _ := cutoverPlan(items)
			clone, _ := json.Marshal(existing)
			existing = nil
			if e = json.Unmarshal(clone, &existing); e != nil {
				t.Fatal(e)
			}
			resources, e := index("test", existing)
			if e != nil {
				t.Fatal(e)
			}
			resources[Resource{"Namespace", "test"}]["metadata"].(Object)["uid"] = "original"
			if failure == "namespace" {
				d.NamespaceUID = "replaced"
			}
			var lock lease
			var events []string
			c.run = func(ctx context.Context, raw []byte, args ...string) ([]byte, error) {

				switch args[0] {
				case "get":
					switch args[1] {
					case "namespace":
						if args[2] == "kube-system" {
							return []byte("cluster"), nil
						}
						return json.Marshal(resources[Resource{"Namespace", "test"}])
					case "networkpolicies,deployments,ingresses":
						return json.Marshal(Object{"items": []Object{recoveryPolicy("test")}})
					case "pods":
						return []byte(`{"items":[]}`), nil
					case "deployment":
						return json.Marshal(resources[Resource{"Deployment", args[2]}])
					case "job":
						return []byte(`{"status":{"ready":1}}`), nil
					case "lease.coordination.k8s.io":
						if lock.Metadata.Name == "" {
							return nil, nil
						}
						return json.Marshal(lock)
					}
					if obj := resources[Resource{args[1], args[2]}]; obj != nil {
						return json.Marshal(obj)
					}
					return nil, nil
				case "apply":
					if !slices.Contains(args, "--dry-run=server") {
						var obj Object
						if json.Unmarshal(raw, &obj) != nil {
							t.Fatal("invalid apply")
						}
						meta := obj["metadata"].(Object)
						r := Resource{obj["kind"].(string), meta["name"].(string)}
						if resources[r] == nil || meta["uid"] != "created-"+r.Name || slices.Contains(args, "--force-conflicts") {
							t.Fatal("unprotected recovery write", r)
						}
						op := "Apply"
						if failure == "ownership" && r.Name == "api" {
							op = "Update"
						}
						meta["resourceVersion"] = "42"
						meta["managedFields"] = []Object{{"operation": op, "manager": "kaede"}}
						resources[r]["metadata"] = meta
						if r.Kind == "Deployment" {
							resources[r]["spec"] = obj["spec"]
							n := obj["spec"].(Object)["replicas"]
							resources[r]["status"] = Object{"readyReplicas": n, "availableReplicas": n, "updatedReplicas": n, "replicas": n}
						}
					}
					return raw, nil
				case "create", "replace":
					var obj Object
					if e := json.Unmarshal(raw, &obj); e != nil {
						t.Fatal(e)
					}
					if obj["kind"] == "Lease" {
						if e := json.Unmarshal(raw, &lock); e != nil {
							t.Fatal(e)
						}
						lock.Metadata.Version = "1"
						return nil, nil
					}
					name := obj["metadata"].(Object)["name"].(string)
					r := Resource{obj["kind"].(string), name}
					if resources[r] != nil || name == "migrate" || name == "storage-init" {
						t.Fatalf("reinitialized %v", r)
					}
					if failure == "scanner" && r == (Resource{"StatefulSet", "clamav"}) {
						return nil, errors.New("scanner failure")
					}
					events = append(events, "create "+r.Kind+"/"+name)
					spec, _ := obj["spec"].(Object)
					n := spec["replicas"]
					obj["status"] = Object{"readyReplicas": n, "availableReplicas": n, "updatedReplicas": n, "replicas": n, "conditions": []Object{{"type": "Complete", "status": "True"}}}
					resources[r] = obj
					if slices.Contains(args, "--save-config") {
						if r.Kind == "Secret" {
							t.Fatal("copied secret data into annotation")
						}
						return []byte("created-" + name), nil
					}
					return nil, nil
				case "delete":
					events = append(events, "delete "+args[2])
					return nil, nil
				case "exec":
					if args[3] == "kaede" {
						return []byte("{}"), nil
					}
					return json.Marshal(map[string]string{"schema": strings.Repeat("0", 64), "migration_manifest": "{}"})
				case "scale":
					events = append(events, "stop "+args[1])
					return nil, nil
				}
				return nil, errors.New("unexpected request")
			}
			err := c.Cutover(context.Background(), path, d, items, images, func(context.Context) error {
				events = append(events, "proof")
				if failure == "data" {
					return errors.New("data changed")
				}
				return nil
			})
			if failure != "" {
				if err == nil || slices.Contains(events, "create Deployment/caddy") || slices.Contains(events, "create ConfigMap/kaede-release") {
					t.Fatal(err, events)
				}
				if failure == "scanner" && !errors.Is(err, config.ErrRecovery) {
					t.Fatal(err)
				}
				if failure == "ownership" && (!errors.Is(err, config.ErrRecovery) || !slices.Contains(events, "stop deployment/api")) {
					t.Fatal("unfenced workload", err, events)
				}
				if failure != "scanner" && failure != "ownership" && slices.Contains(events, "delete recovery-only") {
					t.Fatal("opened before verification")
				}
				return
			}
			if err != nil {
				t.Fatal(err, events)
			}
			last := -1
			for _, event := range []string{"proof", "delete kaede-recovery", "delete recovery-only", "create Deployment/api", "create Deployment/caddy", "create ConfigMap/kaede-release"} {
				i := slices.Index(events, event)
				if i <= last {
					t.Fatal(event, events)
				}
				last = i
			}
			deployed, e := config.ReadDeployment(path, false)
			if e != nil || deployed == nil || deployed.ArchiveSHA256 != "" || deployed.Digest != hash {
				t.Fatal(deployed, e)
			}
		})
	}
}
