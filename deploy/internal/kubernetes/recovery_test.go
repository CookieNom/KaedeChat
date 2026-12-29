package kubernetes

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"strings"
	"testing"
	"time"
)

func TestBackupRestartsAfterCaptureError(t *testing.T) {
	for _, scenario := range []string{"capture", "cancel", "handoff-capture", "handoff-cancel", "handoff-started", "maintenance-error", "maintenance-success", "maintenance-started", "stay", "helper-stuck", "partial-stop", "stop-response-lost", "status-update", "resume-response-lost", "scale-conflict", "replacement", "stopped"} {
		t.Run(scenario, func(t *testing.T) {
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			var lock lease
			var helper bool
			var scales []string
			version := "17"
			c := Client{target: Target{ClusterUID: "uid", Namespace: "test"}}
			c.run = func(op context.Context, b []byte, a ...string) ([]byte, error) {
				if op.Err() != nil {
					return nil, op.Err()
				}
				switch a[0] + " " + a[1] {
				case "get namespace":
					return []byte("uid"), nil
				case "get lease.coordination.k8s.io":
					if lock.Metadata.Version == "" {
						return nil, nil
					}
					return json.Marshal(lock)
				case "replace -f", "create -f":
					if err := json.Unmarshal(b, &lock); err != nil {
						return nil, err
					}
					lock.Metadata.Version = "1"
					return nil, nil
				case "get configmap":
					return []byte(`{"data":{"revision":"rev","inventory":"hash","schema":"1","infrastructure":"1","migration_manifest":"1","backend":"test","frontend":"test"}}`), nil
				case "get deployments":
					const deployments = `{"items":[{"metadata":{"name":"api","uid":"original","generation":4,"labels":{"app.kubernetes.io/part-of":"kaede"}},"spec":{"replicas":2,"template":{"spec":{"containers":[{"name":"api","image":"test"}],"volumes":[{"name":"credentials","secret":{"secretName":"inputs"}}]}}}},{"metadata":{"name":"caddy","labels":{"app.kubernetes.io/part-of":"kaede"}},"spec":{"replicas":1}}]}`
					if scenario == "stopped" {
						return []byte(strings.Replace(deployments, `"replicas":2`, `"replicas":0`, 1)), nil
					}
					return []byte(deployments), nil
				case "get secret":
					return []byte(`{"data":{"key":"eA=="}}`), nil
				case "get pods":
					return []byte(`{"items":[{"metadata":{"labels":{"app":"grafana"}},"status":{"phase":"Running"}}]}`), nil
				case "scale deployment/api", "scale deployment/caddy":
					if helper {
						t.Fatal("resumed before helper deletion")
					}
					if scenario == "partial-stop" && a[1] == "deployment/api" {
						return nil, errors.New("scale rejected")
					}
					scales = append(scales, strings.TrimPrefix(a[1], "deployment/")+"="+strings.TrimPrefix(a[3], "--replicas="))
					if a[1] == "deployment/api" {
						if a[3] == "--replicas=0" && (scenario == "stop-response-lost" || scenario == "status-update" || scenario == "replacement" || scenario == "scale-conflict") {
							cancel()
							return nil, context.Canceled
						}
						if a[3] == "--replicas=2" && (scenario == "stop-response-lost" || scenario == "status-update") && (len(a) != 5 || a[4] != "--resource-version="+version) {
							t.Fatal("unconditional restart after interrupted stop", a)
						}
						if a[3] == "--replicas=2" && scenario == "status-update" && version == "17" {
							version = "18"
							return nil, errors.New("version conflict")
						}
						if a[3] == "--replicas=2" && scenario == "resume-response-lost" {
							return nil, errors.New("response lost")
						}
					}
					return nil, nil
				case "get deployment":
					uid, replicas := "original", 0
					if scenario == "replacement" {
						uid = "new"
					}
					generation := 5
					switch scenario {
					case "partial-stop":
						replicas, generation = 2, 4
					case "resume-response-lost":
						replicas, generation = 2, 6
					case "scale-conflict":
						generation = 7
					}
					return json.Marshal(Object{"metadata": Object{"uid": uid, "generation": generation, "resourceVersion": version}, "spec": Object{"replicas": replicas}})
				case "get Deployment":
					n := 1
					if a[2] == "api" {
						n = 2
					}
					return json.Marshal(Object{"spec": Object{"replicas": n}, "status": Object{"replicas": n, "availableReplicas": n, "updatedReplicas": n, "readyReplicas": n}})
				case "create --field-manager=kaede":
					helper = true
					return nil, nil
				case "get job":
					if helper {
						return []byte(`{"status":{"ready":1}}`), nil
					}
					return nil, nil
				case "delete job":
					if scenario == "helper-stuck" {
						return nil, errors.New("cleanup failed")
					}
					helper = false
					return nil, nil
				}
				t.Fatalf("unexpected call %v", a)
				return nil, nil
			}
			failure := errors.New("archive full")
			var prepare, handoff func(context.Context) error
			maintenance := strings.HasPrefix(scenario, "maintenance-")
			if strings.HasPrefix(scenario, "handoff-") || maintenance {
				prepare = func(context.Context) error { return nil }
				handoff = func(context.Context) error {
					if scenario == "maintenance-success" {
						return nil
					}
					if scenario != "handoff-started" && scenario != "maintenance-started" {
						t.Fatal("handoff entered after failed capture")
					}
					return failure
				}
			}
			err := c.WithStoppedWriters(ctx, "rev", "hash", map[string]string{"key": "x"}, scenario == "stay" || maintenance, prepare, func(context.Context) error {
				if scenario == "handoff-started" || scenario == "maintenance-started" || scenario == "maintenance-success" {
					return nil
				}
				if scenario == "cancel" || scenario == "handoff-cancel" {
					cancel()
				}
				return failure
			}, handoff)
			want := "caddy=0 api=0 api=2 caddy=1"
			switch scenario {
			case "maintenance-success":
				if err != nil || strings.Join(scales, " ") != "caddy=0 api=0" {
					t.Fatalf("maintenance double restart %v: %v", scales, err)
				}
				return
			case "status-update":
				want = "caddy=0 api=0 api=2 api=2 caddy=1"
			case "stop-response-lost":
				if !errors.Is(err, context.Canceled) {
					t.Fatalf("lost original stop error: %v", err)
				}
			case "replacement", "scale-conflict":
				want = "caddy=0 api=0"
			case "partial-stop":
				want = "caddy=0 caddy=1"
			case "stopped":
				want = ""
			default:
				if !errors.Is(err, failure) {
					t.Fatalf("lost capture failure: %v", err)
				}
				if scenario == "stay" || scenario == "helper-stuck" || scenario == "handoff-started" || scenario == "maintenance-started" {
					want = "caddy=0 api=0"
				}
			}
			if err == nil || strings.Join(scales, " ") != want {
				t.Fatalf("scales %v, error %v", scales, err)
			}
		})
	}
}

// Discard real scale responses after the server commits both changes. The
// backup must abort, restore the API and wait for readiness under the lease.
func TestDisposableInterruptedScale(t *testing.T) {
	file, image := os.Getenv("KAEDECTL_TEST_KUBECONFIG"), os.Getenv("KAEDECTL_TEST_IMAGE")
	if file == "" || image == "" {
		t.Skip("requires a disposable cluster and local fixture image")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	defer cancel()
	const ns = "kaedectl-scale-test"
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
	for _, args := range [][]string{
		{"create", "configmap", "kaede-release", "--from-literal=revision=rev", "--from-literal=inventory=hash", "--from-literal=schema=1", "--from-literal=infrastructure=1", "--from-literal=migration_manifest=1", "--from-literal=backend=" + image, "--from-literal=frontend=" + image},
		{"create", "secret", "generic", "inputs", "--from-literal=key=fixture"},
	} {
		if err := c.change(ctx, args...); err != nil {
			t.Fatal(err)
		}
	}
	labels := Object{"app": "api"}
	pod := Object{"terminationGracePeriodSeconds": 1, "automountServiceAccountToken": false, "containers": []Object{{"name": "api", "image": image, "imagePullPolicy": "Never", "command": []string{"sleep", "300"}, "envFrom": []Object{{"secretRef": Object{"name": "inputs"}}}}}}
	api := Object{"apiVersion": "apps/v1", "kind": "Deployment", "metadata": Object{"name": "api", "namespace": ns, "labels": Object{"app.kubernetes.io/part-of": "kaede"}}, "spec": Object{"replicas": 1, "selector": Object{"matchLabels": labels}, "template": Object{"metadata": Object{"labels": labels}, "spec": pod}}}
	if err := c.write(ctx, "create", api); err != nil {
		t.Fatal(err)
	}
	if err := c.wait(ctx, Resource{"Deployment", "api"}); err != nil {
		t.Fatal(err)
	}
	run := c.run
	lost := errors.New("discarded response")
	var dropped int
	c.run = func(op context.Context, input []byte, args ...string) ([]byte, error) {
		out, err := run(op, input, args...)
		if err == nil && args[0] == "scale" {
			dropped++
			return nil, lost
		}
		return out, err
	}
	err = c.WithStoppedWriters(ctx, "rev", "hash", map[string]string{"key": "fixture"}, false, nil, func(context.Context) error { t.Fatal("captured after lost stop response"); return nil }, nil)
	if !errors.Is(err, lost) || dropped != 2 || strings.Contains(err.Error(), "resume api") {
		t.Fatal(dropped, err)
	}
	var live deployment
	if ok, err := c.get(ctx, "deployment", "api", &live); err != nil || !ok || live.Spec.Replicas != 1 {
		t.Fatal("API not restored", err)
	}
}
