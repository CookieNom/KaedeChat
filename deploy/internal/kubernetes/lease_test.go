package kubernetes

import (
	"context"
	"encoding/json"
	"errors"
	"os"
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
