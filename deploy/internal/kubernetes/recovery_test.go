package kubernetes

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func TestBackupRestartsAfterCaptureError(t *testing.T) {
	for _, scenario := range []string{"capture", "cancel", "handoff-capture", "handoff-cancel", "handoff-started", "maintenance-error", "maintenance-success", "maintenance-started", "stay", "helper-stuck", "orphan-pod", "prior-pod", "replaced-after-capture", "partial-stop", "stop-response-lost", "status-update", "resume-response-lost", "scale-conflict", "replacement", "stopped"} {
		t.Run(scenario, func(t *testing.T) {
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			var lock lease
			var helper, removed, resumed bool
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
					const deployments = `{"items":[{"metadata":{"name":"api","uid":"original","generation":4,"resourceVersion":"13","labels":{"app.kubernetes.io/part-of":"kaede"}},"spec":{"replicas":2,"template":{"spec":{"containers":[{"name":"api","image":"test"}],"volumes":[{"name":"credentials","secret":{"secretName":"inputs"}}]}}}},{"metadata":{"name":"caddy","uid":"edge","generation":1,"resourceVersion":"12","labels":{"app.kubernetes.io/part-of":"kaede"}},"spec":{"replicas":1}}]}`
					if scenario == "stopped" {
						return []byte(strings.Replace(deployments, `"replicas":2`, `"replicas":0`, 1)), nil
					}
					return []byte(deployments), nil
				case "get secret":
					return []byte(`{"data":{"key":"eA=="}}`), nil
				case "get pods":
					if len(a) > 2 && a[2] == "-l" {
						if scenario == "prior-pod" || scenario == "orphan-pod" && removed {
							return []byte(`{"items":[{"metadata":{"labels":{"kaede-recovery":"true"}}}]}`), nil
						}
						return []byte(`{"items":[]}`), nil
					}
					return []byte(`{"items":[{"metadata":{"labels":{"app":"grafana"}},"status":{"phase":"Running"}}]}`), nil
				case "scale deployment/api", "scale deployment/caddy":
					if len(a) != 5 || !strings.HasPrefix(a[4], "--resource-version=") || a[4] == "--resource-version=" {
						t.Fatal("scale without resource version", a)
					}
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
							resumed = true
							return nil, errors.New("response lost")
						}
					}
					return nil, nil
				case "get deployment":
					if a[2] == "caddy" {
						return []byte(`{"metadata":{"uid":"edge","generation":2,"resourceVersion":"18"},"spec":{"replicas":0}}`), nil
					}
					uid, replicas := "original", 0
					if scenario == "replacement" || scenario == "replaced-after-capture" && removed {
						uid = "new"
					}
					generation := 5
					switch scenario {
					case "partial-stop":
						replicas, generation = 2, 4
					case "resume-response-lost":
						if resumed {
							replicas, generation = 2, 6
						}
					case "scale-conflict":
						generation = 7
					}
					return json.Marshal(Object{"metadata": Object{"uid": uid, "generation": generation, "resourceVersion": version}, "spec": Object{"replicas": replicas, "template": Object{"spec": Object{"containers": []Object{{"name": "api", "image": "test"}}, "volumes": []Object{{"name": "credentials", "secret": Object{"secretName": "inputs"}}}}}}})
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
					removed = true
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
			err := c.WithStoppedWriters(ctx, "", "rev", "hash", map[string]string{"key": "x"}, scenario == "stay" || maintenance, prepare, func(context.Context) error {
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
			case "orphan-pod", "replaced-after-capture":
				if !errors.Is(err, failure) || !removed {
					t.Fatal("lost original capture failure", err)
				}
				want = "caddy=0 api=0"
			case "stopped", "prior-pod":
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
	ctx, cancel := context.WithTimeout(context.Background(), 150*time.Second)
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
	path := filepath.Join(t.TempDir(), "kaede.yaml")
	s, err := config.New("production", "scale.example.org")
	if err != nil {
		t.Fatal(err)
	}
	if err = s.Save(path); err != nil {
		t.Fatal(err)
	}
	d := config.Deployment{Profile: "production", Project: c.Identity(), Version: "local", Revision: s.Revision, Digest: "hash"}
	if err = d.Record(path); err != nil {
		t.Fatal(err)
	}
	capture := func(work func(context.Context) error) error {
		return config.WithDeployedSnapshot(path, func(*config.Snapshot) error {
			return c.WithStoppedWriters(ctx, path, "rev", "hash", map[string]string{"key": "fixture"}, false, nil, work, nil)
		})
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
	err = capture(func(context.Context) error { t.Fatal("captured after lost stop response"); return nil })
	if !errors.Is(err, lost) || dropped != 2 || strings.Contains(err.Error(), "resume api") {
		t.Fatal(dropped, err)
	}
	var live deployment
	if ok, err := c.get(ctx, "deployment", "api", &live); err != nil || !ok || live.Spec.Replicas != 1 {
		t.Fatal("API not restored", err)
	}

	// Leave a real helper Job behind as if the operator process had died
	// during capture. Use a sleeping container in place of the data volumes.
	interruptDelete := true
	c.run = func(op context.Context, input []byte, args ...string) ([]byte, error) {
		if args[0] == "create" && args[1] == "--field-manager=kaede" {
			var job Object
			if err := json.Unmarshal(input, &job); err != nil {
				return nil, err
			}
			pod["restartPolicy"] = "Never"
			job["spec"].(Object)["template"].(Object)["spec"] = pod
			fixture, e := json.Marshal(job)
			if e != nil {
				return nil, e
			}
			input = fixture
		}
		if interruptDelete && args[0] == "delete" && args[1] == "job" {
			return nil, lost
		}
		return run(op, input, args...)
	}
	if err = capture(func(context.Context) error { return nil }); !errors.Is(err, lost) {
		t.Fatal("did not leave interrupted helper", err)
	}
	if pending, err := config.ReadDeployment(path, true); err != nil || pending == nil || pending.Phase != "backup" {
		t.Fatal("missing restart checkpoint", err)
	}
	if err = capture(func(context.Context) error { return nil }); !errors.Is(err, config.ErrRecovery) {
		t.Fatal("new backup overwrote interrupted capture", err)
	}
	fresh, err := Connect(ctx, c.Target())
	if err != nil {
		t.Fatal(err)
	}
	if err = fresh.ResumeBackup(ctx, path); err != nil {
		t.Fatal(err)
	}
	if ok, err := fresh.get(ctx, "deployment", "api", &live); err != nil || !ok || live.Spec.Replicas != 1 {
		t.Fatal("fresh client did not restore original replicas", err)
	}
	if ok, err := fresh.get(ctx, "job", recoveryJob, &Object{}); err != nil || ok {
		t.Fatal("helper leaked", err)
	}
	if err = fresh.ResumeBackup(ctx, path); err == nil {
		t.Fatal("replayed restart record")
	}

	// A spec edit after a successful stop must not be started automatically
	// or by replaying the pending journal against the changed deployment.
	interruptDelete = false
	edited := false
	err = capture(func(op context.Context) error {
		if err := c.change(op, "patch", "deployment", "api", "--type=merge", "-p",
			`{"spec":{"template":{"metadata":{"annotations":{"drill":"changed"}}}}}`); err != nil {
			return err
		}
		edited = true
		return nil
	})
	if !edited || err == nil || !strings.Contains(err.Error(), "resume api") {
		t.Fatal("changed API was not fenced", err)
	}
	if pending, err := config.ReadDeployment(path, true); err != nil || pending == nil || pending.Phase != "backup" {
		t.Fatal("restart record discarded after spec edit", err)
	}
	if err := fresh.ResumeBackup(ctx, path); err == nil || !strings.Contains(err.Error(), "changed since backup") {
		t.Fatal("manual recovery accepted changed API", err)
	}
	if ok, err := fresh.get(ctx, "deployment", "api", &live); err != nil || !ok || live.Spec.Replicas != 0 {
		t.Fatal("changed API was restarted", err)
	}
}

func TestBackupRestartIdentity(t *testing.T) {
	workload := func(uid string, generation, count int, image string) deployment {
		t.Helper()
		var d deployment
		raw, err := json.Marshal(Object{
			"metadata": Object{"uid": uid, "generation": generation, "labels": Object{"app.kubernetes.io/part-of": "kaede"}},
			"spec":     Object{"replicas": count, "template": Object{"spec": Object{"containers": []Object{{"image": image}}}}},
		})
		if err != nil || json.Unmarshal(raw, &d) != nil {
			t.Fatal("invalid test deployment")
		}
		return d
	}
	first := workload("api-id", 4, 2, "original")
	r := replicaRecord{Name: "api", UID: "api-id", Generation: 4, Replicas: 2, SpecDigest: first.specDigest}
	for _, d := range []deployment{first, workload("api-id", 5, 0, "original"), workload("api-id", 6, 2, "original")} {
		if !r.matches(d) {
			t.Fatal("unmodified workload rejected")
		}
	}
	for _, d := range []deployment{
		workload("replaced", 5, 0, "original"), workload("api-id", 6, 2, "changed"),
		workload("api-id", 6, 1, "original"), workload("api-id", 7, 0, "original"),
	} {
		if r.matches(d) {
			t.Fatal("accepted deployment drift")
		}
	}
	for _, scenario := range []string{"foreign job", "orphaned pod"} {
		t.Run(scenario, func(t *testing.T) {
			c := Client{run: func(ctx context.Context, b []byte, args ...string) ([]byte, error) {
				if args[0] != "get" {
					t.Fatalf("unexpected mutation %v", args)
				}
				if args[1] == "job" {
					if scenario == "foreign job" {
						return []byte(`{"metadata":{"labels":{"kaede-backup-id":"other"}}}`), nil
					}
					return nil, nil
				}
				return []byte(`{"items":[{}]}`), nil
			}}
			if c.checkBackupHelper(context.Background(), "expected") == nil {
				t.Fatal("accepted unrelated recovery work")
			}
		})
	}
}
