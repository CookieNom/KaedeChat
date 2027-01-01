package kubernetes

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/render"
)

func TestInfisicalScopeAndOutage(t *testing.T) {
	s, err := config.New("production", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	inventory := func() []Object {
		list, err := render.KubernetesWithFiles(s, render.Options{Namespace: "chat"})
		if err != nil {
			t.Fatal(err)
		}
		return list["items"].([]Object)
	}
	spec := Infisical{Version: 1, ClusterUID: "uid", Namespace: "chat", Auth: "kaede-auth", Project: "project", Environment: "prod", Folder: "/kaede", OperatorName: "operator", OperatorNamespace: "infisical", OperatorVersion: "0.11.0", Revisions: map[string]string{}}
	for _, item := range inventory() {
		if item["kind"] != "Secret" {
			continue
		}
		name := item["metadata"].(Object)["name"].(string)
		if role, _, ok := strings.Cut(name, "-credentials-"); ok {
			spec.Revisions[role] = "v1"
		}
	}
	_, bindings, err := spec.bind(inventory())
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	c := Client{target: Target{ClusterUID: "uid", Namespace: "chat"}}
	synced := map[string]Object{}
	secrets := map[string]Object{}
	operatorDown := false
	operatorMeta := Object{"labels": Object{"app.kubernetes.io/version": "v0.11.0"}}
	authMeta := Object{}
	var held lease
	c.run = func(_ context.Context, data []byte, args ...string) ([]byte, error) {
		switch args[0] {
		case "get":
			switch args[1] {
			case "namespace":
				return []byte("uid"), nil
			case "lease.coordination.k8s.io":
				if held.Metadata.Version != "" {
					return json.Marshal(held)
				}
			case "deployment":
				if operatorDown {
					return nil, errors.New("operator offline")
				}
				return json.Marshal(Object{"metadata": operatorMeta, "status": Object{
					"conditions": []Object{{"type": "Available", "status": "True"}},
				}})
			case "infisicalauths.secrets.infisical.com":
				return json.Marshal(Object{"metadata": authMeta})
			case syncResource:
				if obj := synced[args[2]]; obj != nil {
					return json.Marshal(obj)
				}
			case "secret":
				if obj := secrets[args[2]]; obj != nil {
					return json.Marshal(obj)
				}
			default:
				t.Fatalf("unexpected read %v", args)
			}
			return nil, nil
		case "create", "replace":
			var doc Object
			if err := json.Unmarshal(data, &doc); err != nil {
				return nil, err
			}
			if doc["kind"] == "Lease" {
				if err := json.Unmarshal(data, &held); err != nil {
					return nil, err
				}
				held.Metadata.Version += "1"
				return nil, nil
			}
			if doc["kind"] != "InfisicalStaticSecret" || args[0] != "create" {
				t.Fatal("wrote to operator-owned Secret")
			}
			sync := doc["spec"].(Object)["syncOptions"].(Object)
			if sync["refreshInterval"] != "5m" || sync["instantUpdates"] != false {
				t.Fatal("invalid folder refresh policy")
			}
			for _, value := range s.Secrets {
				if strings.Contains(string(data), value) {
					t.Fatal("credential in sync object")
				}
			}
			meta := doc["metadata"].(Object)
			name := meta["name"].(string)
			meta["uid"] = name + "-id"
			synced[name] = doc
			return nil, nil
		}
		return nil, errors.New("unexpected write")
	}
	report, err := c.Sync(ctx, spec, inventory(), false)
	if err != nil || len(report) == 0 || len(synced) != 0 {
		t.Fatal("preview mutated operator state")
	}
	const deleting = "2026-01-01T00:00:00Z"
	for kind, meta := range map[string]Object{"auth": authMeta, "deployment": operatorMeta} {
		meta["deletionTimestamp"] = deleting
		if _, err = c.Sync(ctx, spec, inventory(), true); err == nil || len(synced) != 0 {
			t.Fatalf("created sync while %s was terminating", kind)
		}
		delete(meta, "deletionTimestamp")
	}
	if _, err = c.Sync(ctx, spec, inventory(), true); err != nil || len(synced) != len(bindings) {
		t.Fatal(err)
	}
	if _, err = c.BindInfisical(ctx, spec, inventory()); err == nil {
		t.Fatal("rolled workload while waiting for sync")
	}
	for _, b := range bindings {
		secrets[b.target] = Object{"metadata": Object{"ownerReferences": []Object{{"apiVersion": syncAPI, "kind": "InfisicalStaticSecret", "controller": true, "name": b.target, "uid": b.target + "-id"}}}, "data": b.expected}
	}
	operatorDown = true
	list, err := c.BindInfisical(ctx, spec, inventory())
	if err != nil {
		t.Fatal("offline provider broke last synchronized state", err)
	}
	for _, item := range list {
		if item["kind"] == "Secret" && strings.Contains(item["metadata"].(Object)["name"].(string), "-credentials-") {
			t.Fatal("two credential writers")
		}
	}
	b := bindings[0]
	// The last synchronized data can still match after the operator policy
	// changes. A new rollout must not accept the expanded source.
	folderSource := synced[b.target]["spec"].(Object)["sources"].([]any)[0].(Object)
	folderSource["recursive"] = true
	if err := c.verifyBindings(ctx, b.status.Role); err == nil {
		t.Error("accepted recursive folder sync with matching cached credentials")
	}
	delete(folderSource, "recursive")
	for kind, resource := range map[string]Object{"sync": synced[b.target], "secret": secrets[b.target]} {
		meta := resource["metadata"].(Object)
		meta["deletionTimestamp"] = deleting
		if err := c.verifyBindings(ctx, b.status.Role); err == nil {
			t.Errorf("accepted terminating %s before rollout", kind)
		}
		delete(meta, "deletionTimestamp")
	}
	b.expected["unexpected"] = "Zm9v"
	if _, err = c.BindInfisical(ctx, spec, inventory()); err == nil {
		t.Fatal("out-of-scope secret key accepted")
	}
	delete(b.expected, "unexpected")
	spec.Revisions[b.status.Role] = "v2"
	if _, err = c.BindInfisical(ctx, spec, inventory()); err == nil {
		t.Fatal("new revision used stale sync")
	}
	if _, err = c.Sync(ctx, spec, inventory(), true); err == nil || len(synced) != len(bindings) {
		t.Fatal("created new sync during outage")
	}
	spec.Revisions[b.status.Role] = "v1"
	if _, err = c.BindInfisical(ctx, spec, inventory()); err != nil {
		t.Fatal("outage destroyed prior sync", err)
	}
	prior := c
	operatorDown = false
	spec.Revisions["api"] = "next"
	if _, err = c.Sync(ctx, spec, inventory(), true); err != nil {
		t.Fatal(err)
	}
	_, replacements, err := spec.bind(inventory())
	if err != nil {
		t.Fatal(err)
	}
	for _, replacement := range replacements {
		if replacement.status.Role == "api" {
			secrets[replacement.target] = Object{"metadata": Object{"ownerReferences": []Object{{"apiVersion": syncAPI, "kind": "InfisicalStaticSecret", "controller": true, "name": replacement.target, "uid": replacement.target + "-id"}}}, "data": replacement.expected}
		}
	}
	rotated, err := c.BindInfisical(ctx, spec, inventory())
	if err != nil {
		t.Fatal(err)
	}
	if err = c.PreviousBindings(&prior); err != nil {
		t.Fatal(err)
	}
	source, _ := index("chat", list)
	destination, _ := index("chat", rotated)
	updates, _, err := applicationChanges(source, destination, true)
	if err != nil || len(updates) != 1 || updates[0].Name != "api" {
		t.Fatal("rotation changed unrelated services", updates, err)
	}
	native, _ := index("chat", inventory())
	if _, inputs, err := applicationChanges(destination, native, true); err != nil || len(inputs) != len(bindings) {
		t.Fatal("native handover missing inputs", err)
	}
	spec.Revisions["api"] = "v1"
	secrets[b.target]["metadata"] = Object{}
	if _, err = c.BindInfisical(ctx, spec, inventory()); err == nil {
		t.Fatal("unmanaged target accepted")
	}
}
