package kubernetes

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"
)

func TestBackupRestartsAfterCaptureError(t *testing.T) {
	for _, scenario := range []string{"capture", "cancel", "handoff-capture", "handoff-cancel", "handoff-started", "maintenance-error", "maintenance-success", "maintenance-started", "stay", "helper-stuck", "partial-stop", "stopped"} {
		t.Run(scenario, func(t *testing.T) {
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			var lock lease
			var helper bool
			var scales []string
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
					const deployments = `{"items":[{"metadata":{"name":"api","labels":{"app.kubernetes.io/part-of":"kaede"}},"spec":{"replicas":2,"template":{"spec":{"containers":[{"name":"api","image":"test"}],"volumes":[{"name":"credentials","secret":{"secretName":"inputs"}}]}}}},{"metadata":{"name":"caddy","labels":{"app.kubernetes.io/part-of":"kaede"}},"spec":{"replicas":1}}]}`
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
					return nil, nil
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
