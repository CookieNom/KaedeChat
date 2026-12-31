package kubernetes

import (
	"context"
	"errors"
	"strings"
	"testing"
)

func TestScannerProbeChecksIndependentDatabases(t *testing.T) {
	const fresh = `{"ready":true,"signatures":"fresh"}`
	const stale = `{"ready":true,"signatures":"stale"}`
	for _, scenario := range []string{"healthy", "stale", "foreign"} {
		t.Run(scenario, func(t *testing.T) {
			probes := 0
			c := Client{target: Target{ClusterUID: "cluster"}}
			c.run = func(_ context.Context, _ []byte, args ...string) ([]byte, error) {
				switch strings.Join(args, " ") {
				case "get namespace kube-system -o jsonpath={.metadata.uid}":
					return []byte("cluster"), nil
				case "exec deployment/api -- kaede scanner-status":
					return []byte(fresh), nil
				case "get statefulset clamav --ignore-not-found -o json":
					return []byte(`{"metadata":{"uid":"scanner"},"spec":{"replicas":2}}`), nil
				case "get pod clamav-0 --ignore-not-found -o json", "get pod clamav-1 --ignore-not-found -o json":
					uid := "scanner"
					if scenario == "foreign" {
						uid = "other"
					}
					return []byte(`{"metadata":{"ownerReferences":[{"uid":"` + uid + `","controller":true}]},"status":{"podIP":"10.42.0.1` + strings.TrimPrefix(args[2], "clamav-") + `"}}`), nil
				case "exec deployment/api -- env KAEDE_MEDIA_CLAMAV_HOST=10.42.0.10 kaede scanner-status":
					probes++
					return []byte(fresh), nil
				case "exec deployment/api -- env KAEDE_MEDIA_CLAMAV_HOST=10.42.0.11 kaede scanner-status":
					probes++
					if scenario == "stale" {
						return []byte(stale), errors.New("exit 1")
					}
					return []byte(fresh), nil
				}
				t.Fatalf("unexpected %v", args)
				return nil, nil
			}
			data, err := c.Probe(context.Background(), "scanner-status")
			if scenario == "foreign" {
				if err == nil || probes != 0 || data != nil {
					t.Fatal("probed unowned scanner")
				}
				return
			}
			if probes != 2 || scenario == "healthy" && (err != nil || string(data) != fresh) || scenario == "stale" && (err == nil || string(data) != stale) {
				t.Fatalf("probes=%d result=%s error=%v", probes, data, err)
			}
		})
	}
}
