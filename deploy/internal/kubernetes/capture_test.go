package kubernetes

import (
	"bytes"
	"context"
	"encoding/json"
	"os"
	"strings"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func TestDisposableManagedCapture(t *testing.T) {
	if os.Getenv("KAEDECTL_TEST_CNPG") != "1" {
		t.Skip("requires disposable managed PostgreSQL fixture")
	}
	ctx := context.Background()
	c, err := Connect(ctx, Target{Kubeconfig: os.Getenv("KAEDECTL_TEST_KUBECONFIG"), Context: os.Getenv("KAEDECTL_TEST_CONTEXT"), ClusterUID: os.Getenv("KAEDECTL_TEST_UID"), Namespace: "kaedectl-lease-test"})
	if err != nil {
		t.Fatal(err)
	}
	s, err := config.New("production", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	target, _, err := c.CaptureTarget(ctx, s, false)
	if err != nil {
		t.Fatal(err)
	}
	if target.capturePrimary == nil || c.capturePrimary != nil {
		t.Fatal("primary pin scope")
	}
	if err = target.CheckQuiesced(ctx); err != nil {
		t.Fatal(err)
	}
	var dump bytes.Buffer
	if err = target.RecoveryExec(ctx, true, nil, &dump, "pg_dump", "-U", "kaede", "-d", "kaede", "--format=custom", "--no-owner", "--no-acl"); err != nil {
		t.Fatal(err)
	}
	if !bytes.HasPrefix(dump.Bytes(), []byte("PGDMP")) || !bytes.Contains(dump.Bytes(), []byte("drill")) {
		t.Fatal("did not find fixture table in custom dump")
	}
	destination := c.Target()
	destination.Namespace = "kaedectl-restore-test"
	restored, err := Connect(ctx, destination)
	if err != nil {
		t.Fatal(err)
	}
	if err = restored.RecoveryExec(ctx, true, &dump, nil, "pg_restore", "--single-transaction", "--exit-on-error", "--no-owner", "--no-acl", "-U", "kaede", "-d", "kaede"); err != nil {
		t.Fatal(err)
	}
	var row bytes.Buffer
	if err = restored.RecoveryExec(ctx, true, nil, &row, "psql", "-XAtw", "-U", "kaede", "-d", "kaede", "-c", "SELECT sample,pg_get_userbyid(relowner) FROM drill JOIN pg_class ON oid='drill'::regclass"); err != nil || strings.TrimSpace(row.String()) != "123|kaede" {
		t.Fatal("restored row or owner mismatch", err)
	}
	target.capturePrimary.PodUID = "replaced"
	if target.checkPrimary(ctx) == nil || target.CheckQuiesced(ctx) == nil {
		t.Fatal("different pod accepted")
	}
}

func TestManagedCaptureRefusesUnsafeSource(t *testing.T) {
	ctx := context.Background()
	c := Client{target: Target{ClusterUID: "uid"}}
	instances := 3
	next := "kaede-pg-1"
	owner := "other"
	c.run = func(_ context.Context, _ []byte, args ...string) ([]byte, error) {
		switch args[1] {
		case "namespace":
			return []byte("uid"), nil
		case "statefulset":
			return nil, nil
		case "clusters.postgresql.cnpg.io":
			return json.Marshal(Object{"metadata": Object{"uid": "db"}, "spec": Object{"instances": instances}, "status": Object{"currentPrimary": "kaede-pg-1", "targetPrimary": next, "readyInstances": instances}})
		case "pod":
			return json.Marshal(Object{"metadata": Object{"uid": "p", "ownerReferences": []Object{{"kind": "Cluster", "name": "kaede-pg", "controller": true, "uid": owner}}}, "status": Object{"phase": "Running"}})
		case "pvc":
			return nil, nil
		default:
			t.Fatalf("unexpected operation %v", args)
			return nil, nil
		}
	}
	reject := func(stopped bool, reason string) {
		t.Helper()
		if _, _, err := c.CaptureTarget(ctx, nil, stopped); err == nil || !strings.Contains(err.Error(), reason) {
			t.Fatalf("expected %s refusal, got %v", reason, err)
		}
	}
	reject(true, "handoff")
	reject(false, "one ready")
	instances = 1
	next = "kaede-pg-2"
	reject(false, "switchover")
	next = "kaede-pg-1"
	reject(false, "primary pod")
	owner = "db"
	reject(false, "Dragonfly")
}
