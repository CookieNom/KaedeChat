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
	var dump bytes.Buffer
	capture := func(op context.Context) error {
		if err := target.CheckQuiesced(op); err != nil {
			return err
		}
		return target.RecoveryExec(op, true, nil, &dump, "pg_dump", "-U", "kaede", "-d", "kaede", "--format=custom", "--no-owner", "--no-acl")
	}
	if os.Getenv("KAEDECTL_TEST_CNPG_WRITERS") == "1" {
		for _, stay := range []bool{false, true} {
			var prepare, handoff func(context.Context) error
			checked := false
			if stay {
				prepare = func(context.Context) error { return target.checkPrimary(ctx) }
				handoff = func(op context.Context) error {
					inventory := map[Resource]Object{{"Cluster", "kaede-pg"}: {}}
					if err := target.checkMaintenanceStopped(op, inventory); err != nil {
						return err
					}
					if c.checkMaintenanceDatabase(op, inventory) == nil {
						t.Fatal("maintenance accepted unpinned primary")
					}
					checked = true
					return nil
				}
			}
			dump.Reset()
			err = target.WithStoppedWriters(ctx, "", "rev", "hash", map[string]string{"key": "fixture"}, stay, prepare, capture, handoff)
			if err != nil {
				t.Fatal(err)
			}
			if checked != stay {
				t.Fatal("maintenance verification skipped")
			}
			for _, name := range []string{"api", "cnpg-capacity"} {
				var live deployment
				if ok, e := target.get(ctx, "deployment", name, &live); e != nil || !ok || live.Spec.Replicas != map[bool]int{true: 0, false: 1}[stay] {
					t.Fatalf("unexpected replicas for %s after stay=%t", name, stay)
				}
			}
		}
	} else if err = capture(ctx); err != nil {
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
	if target.checkMaintenanceDatabase(ctx, map[Resource]Object{{"Cluster", "kaede-pg"}: {}}) == nil || target.CheckQuiesced(ctx) == nil {
		t.Fatal("different pod accepted")
	}
}

func TestManagedCaptureRefusesUnsafeSource(t *testing.T) {
	ctx := context.Background()
	c := Client{target: Target{ClusterUID: "uid"}}
	instances := 2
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
	reject := func(handoff bool, reason string) {
		t.Helper()
		if _, _, err := c.CaptureTarget(ctx, nil, handoff); err == nil || !strings.Contains(err.Error(), reason) {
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

func TestThreeMemberCapturePin(t *testing.T) {
	ctx := context.Background()
	primary, replicaUID, owner, ready := "kaede-pg-1", "b", "db", 3
	member := func(name, uid, controller string) Object {
		return Object{"metadata": Object{"name": name, "uid": uid, "ownerReferences": []Object{{"kind": "Cluster", "name": "kaede-pg", "controller": true, "uid": controller}}}, "status": Object{"phase": "Running"}}
	}
	quorumOwner := "db"
	quorum := Object{"method": "ANY", "primary": primary, "standbyNumber": 1, "standbyNames": []string{"kaede-pg-3", "kaede-pg-2"}}
	sync := Object{"method": "any", "number": 1, "dataDurability": "required", "failoverQuorum": true}
	client := Client{}
	client.run = func(_ context.Context, _ []byte, args ...string) ([]byte, error) {
		if args[0] == "exec" {
			return []byte("t"), nil
		}
		a, b, c := member("kaede-pg-1", "a", "db"), member("kaede-pg-2", replicaUID, owner), member("kaede-pg-3", "c", "db")
		switch args[1] {
		case "failoverquorums.postgresql.cnpg.io":
			return json.Marshal(Object{"metadata": member("kaede-pg", "", quorumOwner)["metadata"], "status": quorum})
		case "Cluster.postgresql.cnpg.io", "clusters.postgresql.cnpg.io":
			return json.Marshal(Object{"metadata": Object{"uid": "db"}, "spec": Object{"instances": 3, "postgresql": Object{"synchronous": sync}}, "status": Object{"conditions": []Object{{"type": "Ready", "status": "True"}}, "currentPrimary": primary, "targetPrimary": primary, "readyInstances": ready}})
		case "pod":
			if args[2] == "kaede-pg-2" {
				return json.Marshal(b)
			}
			return json.Marshal(a)
		case "pods":
			return json.Marshal(Object{"items": []Object{c, a, b}})
		default:
			t.Fatal(args)
			return nil, nil
		}
	}
	pin, err := client.primary(ctx)
	if err != nil || !pin.ha() {
		t.Fatal("could not pin HA cluster", err)
	}
	resource := Resource{Kind: "Cluster", Name: "kaede-pg"}
	if err = client.wait(ctx, resource); err != nil {
		t.Fatal(err)
	}
	delete(quorum, "standbyNames")
	cancelled, cancel := context.WithCancel(ctx)
	cancel()
	if err := client.wait(cancelled, resource); err == nil || !strings.Contains(err.Error(), "failover quorum") {
		t.Fatal("rolled out before quorum became ready")
	}
	quorum["standbyNames"] = []string{"kaede-pg-2", "kaede-pg-3"}
	quorumOwner = "foreign"
	if _, err = client.primary(ctx); err == nil {
		t.Fatal("foreign quorum owner accepted")
	}
	quorumOwner = "db"
	quorum["primary"] = "kaede-pg-2"
	if _, err = client.primary(ctx); err == nil {
		t.Fatal("stale quorum primary accepted")
	}
	quorum["primary"] = primary
	sync["failoverQuorum"] = false
	if _, err = client.primary(ctx); err == nil {
		t.Fatal("disabled failover quorum accepted")
	}
	sync["failoverQuorum"] = true
	client.capturePrimary = &pin
	if err = client.CheckQuiesced(ctx); err != nil {
		t.Fatal(err)
	}
	primary = "kaede-pg-2"
	quorum["primary"] = primary
	quorum["standbyNames"] = []string{"kaede-pg-1", "kaede-pg-3"}
	if client.CheckQuiesced(ctx) == nil {
		t.Fatal("switchover accepted")
	}
	primary = "kaede-pg-1"
	quorum["primary"] = primary
	quorum["standbyNames"] = []string{"kaede-pg-2", "kaede-pg-3"}
	replicaUID = "replacement"
	if client.CheckQuiesced(ctx) == nil {
		t.Fatal("replacement accepted")
	}
	replicaUID = "b"
	owner = "other"
	if client.CheckQuiesced(ctx) == nil {
		t.Fatal("foreign replica accepted")
	}
	owner = "db"
	ready = 2
	if client.CheckQuiesced(ctx) == nil {
		t.Fatal("unready replica accepted")
	}
}

func TestExternalBrokerHelper(t *testing.T) {
	var api deployment
	if err := json.Unmarshal([]byte(`{"spec":{"template":{"spec":{"containers":[{"name":"api","image":"fixture"}],"volumes":[{"name":"credentials","secret":{"secretName":"fixture"}}]}}}}`), &api); err != nil {
		t.Fatal(err)
	}
	for _, external := range []bool{true, false} {
		job, _, err := recoveryTemplate("test", api, true, external)
		if err != nil {
			t.Fatal(err)
		}
		data, err := json.Marshal(job)
		if err != nil {
			t.Fatal(err)
		}
		for _, term := range []string{"dragonfly-data", "/broker", "DAC_OVERRIDE", "podAffinity"} {
			if strings.Contains(string(data), term) == external {
				t.Fatalf("unexpected %s with external=%t", term, external)
			}
		}
	}
}

// Run only inside the opt-in worker loss drill. Exercise the same live
// readiness checks that precede migrations and backup.
func TestDisposableQuorumReadiness(t *testing.T) {
	name := os.Getenv("KAEDE_TEST_QUORUM_CLUSTER")
	if !strings.HasPrefix(name, "kaede-node-") {
		t.Skip("requires disposable worker failure test")
	}
	ctx := context.Background()
	c, err := Connect(ctx, Target{Kubeconfig: os.Getenv("KUBECONFIG"), Context: "k3d-" + name, Namespace: "chat", ClusterUID: os.Getenv("KAEDE_TEST_QUORUM_UID")})
	if err != nil {
		t.Fatal(err)
	}
	if err = c.wait(ctx, Resource{Kind: "Cluster", Name: "kaede-pg"}); err != nil {
		t.Fatal(err)
	}
	pin, err := c.primary(ctx)
	if err != nil || !pin.ha() {
		t.Fatal("could not verify live HA members", err)
	}
	c.capturePrimary = &pin
	if err = c.checkPrimary(ctx); err != nil {
		t.Fatal(err)
	}
}
