package kubernetes

import (
	"context"
	"slices"
	"testing"
)

func TestDeniedResourceExcludesPrivateDetails(t *testing.T) {
	got := deniedResource.FindStringSubmatch(`Error from server (Forbidden): pods "private-name" is forbidden: User "private-id" cannot create resource "pods/exec" in API group "" in the namespace "private-ns"`)
	if len(got) != 3 || got[1] != "create" || got[2] != "pods/exec" {
		t.Fatal("expected only the verb and subresource")
	}
	if deniedResource.MatchString(`is forbidden: User "private-id" cannot create resource "key=value" in API group ""`) {
		t.Fatal("unexpected field accepted as a resource")
	}
}

func TestLogTailPinsWorkloadAndCluster(t *testing.T) {
	calls := 0
	client := &Client{target: Target{ClusterUID: "expected"}}
	client.run = func(_ context.Context, _ []byte, args ...string) ([]byte, error) {
		calls++
		if args[0] == "get" {
			return []byte("expected"), nil
		}
		if !slices.Equal(args, []string{"logs", "--selector=app=worker-heavy,app.kubernetes.io/part-of=kaede", "--container=worker-heavy", "--tail=10", "--timestamps", "--limit-bytes=1048576"}) {
			t.Fatalf("unexpected log selection %v", args)
		}
		return []byte("logged"), nil
	}
	if _, err := client.LogTail(context.Background(), "worker-heavy", 10); err != nil || calls != 2 {
		t.Fatal("missing cluster or workload verification")
	}
	client.target.ClusterUID = "changed"
	if _, err := client.LogTail(context.Background(), "worker-heavy", 10); err == nil || calls != 3 {
		t.Fatal("cluster mismatch did not block logs")
	}
	if _, err := client.LogTail(context.Background(), "worker-heavy,app=api", 10); err == nil || calls != 3 {
		t.Fatal("unsafe selector reached client")
	}
}
