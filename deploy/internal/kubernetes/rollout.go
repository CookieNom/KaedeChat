package kubernetes

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strings"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/legacy"
)

func (c *Client) write(ctx context.Context, verb string, item Object) error {
	if err := c.verify(ctx); err != nil {
		return err
	}
	b, err := json.Marshal(item)
	if err != nil {
		return err
	}
	args := []string{verb, "--field-manager=kaede", "-f", "-"}
	if verb == "apply" {
		args = append(args, "--server-side")
	}
	_, err = c.run(ctx, b, args...)
	if err != nil {
		return fmt.Errorf("%s %s/%s failed, inspect events and field ownership", verb, item["kind"], item["metadata"].(Object)["name"])
	}
	return nil
}

func (c *Client) wait(ctx context.Context, r Resource) error {
	wait, cancel := context.WithTimeout(ctx, 10*time.Minute)
	defer cancel()
	for {
		var live struct {
			Metadata struct{ Generation int64 }
			Spec     struct{ Replicas, Instances int }
			Status   struct {
				ReadyInstances                                              int
				ObservedGeneration                                          int64
				ReadyReplicas, UpdatedReplicas, AvailableReplicas, Replicas int
				Conditions                                                  []struct{ Type, Status string }
			}
		}
		if ok, err := c.get(wait, r.qualifiedKind(), r.Name, &live); err != nil {
			select {
			case <-wait.Done():
				return fmt.Errorf("cannot check %s/%s: %w", r.Kind, r.Name, wait.Err())
			case <-time.After(3 * time.Second):
				continue
			}
		} else if !ok {
			return fmt.Errorf("cannot check %s/%s", r.Kind, r.Name)
		}
		s := live.Status
		if r.Kind == "Cluster" {
			for _, condition := range s.Conditions {
				if condition.Type == "Ready" && condition.Status == "True" && live.Spec.Instances > 0 && s.ReadyInstances == live.Spec.Instances {
					return nil
				}
			}
		} else if r.Kind == "Job" {
			for _, condition := range s.Conditions {
				if condition.Status != "True" {
					continue
				}
				switch condition.Type {
				case "Complete":
					return nil
				case "Failed":
					return fmt.Errorf("job/%s failed, review the job before retrying", r.Name)
				}
			}
		} else if n := live.Spec.Replicas; n > 0 && s.ObservedGeneration >= live.Metadata.Generation && s.ReadyReplicas == n && s.UpdatedReplicas == n && s.Replicas == n && s.AvailableReplicas == n {
			return nil
		}
		select {
		case <-wait.Done():
			return fmt.Errorf("readiness timeout for %s/%s", r.Kind, r.Name)
		case <-time.After(3 * time.Second):
		}
	}
}

func priority(r Resource) int {
	switch r.Kind {
	case "Namespace":
		return 0
	case "ConfigMap", "Secret", "NetworkPolicy", "Service", "PersistentVolumeClaim":
		return 1
	case "Job":
		switch r.Name {
		case "preflight":
			return 2
		case "migrate":
			return 4
		default:
			return 5
		}
	case "ScheduledBackup":
		return 5
	case "HTTPRoute":
		return 15
	case "StatefulSet", "Cluster":
		return 3
	}
	switch {
	case r.Name == "photodna":
		return 6
	case strings.HasPrefix(r.Name, "worker"):
		return 7
	case r.Name == "api":
		return 8
	case r.Name == "gateway":
		return 9
	case r.Name == "scheduler":
		return 10
	case r.Name == "edge-limits":
		return 14
	case r.Name == "frontend":
		return 12
	case strings.Contains(r.Name, "bridge") || r.Name == "caddy":
		return 13
	default:
		return 11
	}
}

func (c *Client) record(name string, data map[string]string) Object {
	return Object{"apiVersion": "v1", "kind": "ConfigMap", "metadata": Object{"namespace": c.target.Namespace, "name": name}, "data": data}
}

func Fingerprint(items []Object) (string, error) {
	data, err := json.Marshal(items)
	if err != nil {
		return "", err
	}
	return fmt.Sprintf("%x", sha256.Sum256(data)), nil
}

// Install takes ownership only of a new target. The progress record identifies
// the exact interrupted render. No object outside the inventory is pruned.
func (c *Client) Install(ctx context.Context, items []Object, record map[string]string) error {
	desired, err := index(c.target.Namespace, items)
	if err != nil {
		return err
	}
	hash, err := Fingerprint(items)
	if err != nil {
		return err
	}
	record["inventory"] = hash
	ns := Resource{"Namespace", c.target.Namespace}
	if desired[ns] == nil {
		return errors.New("missing namespace")
	}
	var existing Object
	ok, err := c.get(ctx, "namespace", ns.Name, &existing)
	if err != nil {
		return err
	}
	if !ok {
		if err = c.write(ctx, "create", desired[ns]); err != nil {
			return err
		}
	}
	return c.WithLease(ctx, func(op context.Context) error {
		if err := c.verifyBindings(op, ""); err != nil {
			return err
		}
		previous, err := c.Release(op)
		if err != nil {
			return err
		}
		if previous != nil {
			if previous["inventory"] != hash {
				return errors.New("existing release requires an upgrade plan")
			}
			changes, err := c.Preview(op, Workloads(items), Workloads(items))
			if err != nil {
				return err
			}
			if len(changes) > 0 {
				return errors.New("deployed resources changed, inspect the plan before continuing")
			}
			for r := range desired {
				switch r.Kind {
				case "Deployment", "StatefulSet", "Cluster":
					if err := c.wait(op, r); err != nil {
						return err
					}
				}
			}
			return c.applicationReady(op, desired[Resource{"StatefulSet", "prometheus"}] != nil)
		}
		var progress struct{ Data map[string]string }
		found, err := c.get(op, "configmap", "kaede-operation", &progress)
		if err != nil {
			return err
		}
		if found && progress.Data["inventory"] != hash {
			return errors.New("an interrupted deployment requires reconciliation")
		}
		if !found {
			changes, err := c.Preview(op, nil, items)
			if err != nil {
				return err
			}
			for _, ch := range changes {
				if ch.Action == "ownership-conflict" {
					return fmt.Errorf("existing %s/%s requires adoption", ch.Kind, ch.Name)
				}
			}
			if err = c.write(op, "create", c.record("kaede-operation", map[string]string{"inventory": hash})); err != nil {
				return err
			}
		}
		order := make([]Resource, 0, len(desired))
		for r := range desired {
			if r != ns {
				order = append(order, r)
			}
		}
		sort.Slice(order, func(i, j int) bool {
			a, b := order[i], order[j]
			if priority(a) != priority(b) {
				return priority(a) < priority(b)
			}
			if a.Kind != b.Kind {
				return a.Kind < b.Kind
			}
			return a.Name < b.Name
		})
		checked := false
		for _, r := range order {
			if !checked && priority(r) >= 13 {
				if err := c.applicationReady(op, desired[Resource{"StatefulSet", "prometheus"}] != nil); err != nil {
					return err
				}
				checked = true
			}
			if r.Kind == "Job" || r.Kind == "Deployment" {
				if err := c.verifyBindings(op, r.Name); err != nil {
					return err
				}
			}
			if err := c.write(op, "apply", desired[r]); err != nil {
				return err
			}
			switch r.Kind {
			case "Job", "Deployment", "StatefulSet", "Cluster":
				if err := c.wait(op, r); err != nil {
					if r.Kind == "Job" && r.Name == "preflight" {
						return errors.Join(config.ErrPreflight, err)
					}
					return err
				}
			}
		}
		if !checked {
			if err := c.applicationReady(op, desired[Resource{"StatefulSet", "prometheus"}] != nil); err != nil {
				return err
			}
		}
		if err = c.completeRecord(op, items, record); err != nil {
			return err
		}
		if err = c.write(op, "apply", c.record("kaede-release", record)); err != nil {
			return err
		}
		return nil
	})
}

// Read the migration baseline from the running backend, independent of where
// the operator unpacked the installer.
const schemaReport = `
from pathlib import Path
import json, hashlib
root = Path("migrations")
files = {}
h = hashlib.sha256()
for p in sorted(root.rglob("*.py")):
    name = "backend/" + p.as_posix()
    h.update(name.encode())
    h.update(p.read_bytes())
    files[name] = hashlib.sha256(p.read_text().encode()).hexdigest()
assert files
print(json.dumps({"schema": h.hexdigest(), "migration_manifest": json.dumps(files, sort_keys=True)}))
`

func (c *Client) completeRecord(ctx context.Context, items []Object, record map[string]string) error {
	data, err := c.run(ctx, nil, "exec", "deployment/api", "--", "python", "-c", schemaReport)
	var baseline struct {
		Schema   string `json:"schema"`
		Manifest string `json:"migration_manifest"`
	}
	if err != nil || json.Unmarshal(data, &baseline) != nil || len(baseline.Schema) != 64 || baseline.Manifest == "" {
		return errors.New("cannot verify the running migration baseline")
	}
	record["schema"] = baseline.Schema
	record["migration_manifest"] = baseline.Manifest
	var infra []Object
	for _, item := range items {
		kind := item["kind"].(string)
		name := item["metadata"].(Object)["name"].(string)
		if kind == "StatefulSet" || kind == "PersistentVolumeClaim" || kind == "Deployment" && (Resource{kind, name}).disruptive() {
			infra = append(infra, item)
		}
	}
	record["infrastructure"], err = legacy.Digest(infra)
	return err
}

// A listening scanner port does not prove the API can reach it. Exercise the
// application network path and worker heartbeats before exposing the edge.
func (c *Client) applicationReady(ctx context.Context, monitor bool) error {
	wait, cancel := context.WithTimeout(ctx, 2*time.Minute)
	defer cancel()
	checks := []string{"worker-status", "scanner-status"}
	if monitor {
		checks = append(checks, "monitoring-status")
	}
	for _, name := range checks {
		for {
			if _, err := c.Probe(wait, name); err == nil {
				break
			}
			select {
			case <-wait.Done():
				return fmt.Errorf("%s failed through the API, verify network policies and dependencies", name)
			case <-time.After(5 * time.Second):
			}
		}
	}
	return nil
}
