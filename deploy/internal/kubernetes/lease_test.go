package kubernetes

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"slices"
	"strings"
	"testing"
	"time"
)

func TestLeaseOwnership(t *testing.T) {
	ctx := context.Background()
	var stored lease
	c := Client{target: Target{Namespace: "example", ClusterUID: "uid"}}
	c.run = func(_ context.Context, data []byte, args ...string) ([]byte, error) {
		switch args[0] {
		case "get":
			if args[1] == "namespace" {
				return []byte("uid"), nil
			}
			if stored.Metadata.Version == "" {
				return nil, nil
			}
			return json.Marshal(stored)
		case "replace", "create":
			var incoming lease
			if err := json.Unmarshal(data, &incoming); err != nil {
				return nil, err
			}
			if incoming.Metadata.Version != stored.Metadata.Version {
				t.Fatal("lost resource version")
			}
			stored = incoming
			stored.Metadata.Version += "1"
			return nil, nil
		}
		return nil, errors.New("unexpected request")
	}
	if err := c.changeLease(ctx, "first", true, false); err != nil {
		t.Fatal(err)
	}
	if err := c.changeLease(ctx, "second", true, false); err == nil {
		t.Fatal("competing acquisition")
	}
	stored.Spec.Renew = time.Now().Add(-2 * lifetime).Format(microTime)
	if err := c.changeLease(ctx, "second", true, false); err != nil {
		t.Fatal(err)
	}
	if err := c.changeLease(ctx, "first", false, true); err == nil {
		t.Fatal("stale owner released lock")
	}
	normal := c.run
	var stopped []string
	failOnce := true
	c.run = func(op context.Context, data []byte, args ...string) ([]byte, error) {
		if err := op.Err(); err != nil {
			return nil, err
		}
		if args[0] == "get" && args[1] == "deployment" {
			return json.Marshal(Object{"metadata": Object{"uid": "uid-" + args[2], "resourceVersion": "42"}})
		}
		if args[0] == "scale" {
			if !slices.Contains(args, "--resource-version=42") {
				t.Fatal("unconditional cleanup", args)
			}
			stopped = append(stopped, args[1])
			return nil, nil
		}
		if args[0] == "replace" && failOnce {
			failOnce = false
			return nil, errors.New("temporary outage")
		}
		return normal(op, data, args...)
	}
	started := []startedDeployment{{"api", "uid-api"}, {"worker", "uid-worker"}}
	cancelled := func(holder string) context.Context {
		op, cancel := context.WithCancel(context.WithValue(ctx, leaseOwnerKey{}, holder))
		cancel()
		return op
	}
	if err := c.fenceStarted(cancelled("first"), started); !errors.Is(err, errLeaseLost) || len(stopped) != 0 || !strings.Contains(err.Error(), "deployment/worker") || !strings.Contains(err.Error(), "deployment/api") {
		t.Fatal("lost owner did not report both unfenced services", err, stopped)
	}
	if err := c.fenceStarted(cancelled("second"), started); err != nil || failOnce || !slices.Equal(stopped, []string{"deployment/worker", "deployment/api"}) {
		t.Fatal("failed to renew and fence under cancellation", err, stopped)
	}
	stopped = nil
	if err := c.fenceStarted(cancelled("second"), []startedDeployment{{"api", "old-uid"}}); err == nil || len(stopped) != 0 {
		t.Fatal("fenced replacement deployment", err, stopped)
	}
	c.target.ClusterUID = "wrong"
	if err := c.changeLease(ctx, "second", false, false); err == nil {
		t.Fatal("renewed in different cluster")
	}
}

// Opt-in only. The test requires an explicitly named disposable namespace.
func TestDisposableLease(t *testing.T) {
	file := os.Getenv("KAEDECTL_TEST_KUBECONFIG")
	if file == "" {
		t.Skip("requires a disposable cluster")
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	c, err := Connect(ctx, Target{Kubeconfig: file, Context: os.Getenv("KAEDECTL_TEST_CONTEXT"), ClusterUID: os.Getenv("KAEDECTL_TEST_UID"), Namespace: "kaedectl-lease-test"})
	if err != nil {
		t.Fatal(err)
	}
	for range 2 {
		if err := c.WithLease(ctx, func(op context.Context) error {
			var held lease
			exists, err := c.get(op, "lease", leaseName, &held)
			if err != nil || !exists || held.Spec.Holder == "" {
				return errors.New("missing active lease")
			}
			if err := c.changeLease(op, "competing", true, false); err == nil {
				return errors.New("concurrent acquisition")
			}
			return c.changeLease(op, held.Spec.Holder, false, false)
		}); err != nil {
			t.Fatal(err)
		}
	}
}

func TestReadinessRetriesAfterTemporaryReadFailure(t *testing.T) {
	t.Parallel()
	var c Client
	reads := 0
	c.run = func(_ context.Context, _ []byte, args ...string) ([]byte, error) {
		reads++
		if reads == 1 {
			return nil, errors.New("temporary read failure")
		}
		return []byte(`{"status":{"conditions":[{"type":"Complete","status":"True"}]}}`), nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
	defer cancel()
	if err := c.wait(ctx, Resource{"Job", "migrate"}); err != nil || reads != 2 {
		t.Fatal(err, reads)
	}
}
