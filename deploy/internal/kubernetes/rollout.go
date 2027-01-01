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

type gatewayRef struct{ Name, Namespace, SectionName string }

type routeParent struct {
	ParentRef  gatewayRef
	Conditions []struct {
		Type, Status       string
		ObservedGeneration int64
	}
}

func routeReady(generation int64, parents []gatewayRef, statuses []routeParent) bool {
	if generation < 1 || len(parents) != 1 {
		return false
	}
	for _, status := range statuses {
		if status.ParentRef != parents[0] {
			continue
		}
		accepted, resolved := false, false
		for _, condition := range status.Conditions {
			if condition.Status == "True" && condition.ObservedGeneration == generation {
				accepted = accepted || condition.Type == "Accepted"
				resolved = resolved || condition.Type == "ResolvedRefs"
			}
		}
		if accepted && resolved {
			return true
		}
	}
	return false
}

func (c *Client) wait(ctx context.Context, r Resource) error {
	wait, cancel := context.WithTimeout(ctx, 10*time.Minute)
	defer cancel()
	var quorumErr error
	for {
		var live struct {
			Metadata struct{ Generation int64 }
			Spec     struct {
				Replicas, Instances int
				ParentRefs          []gatewayRef
			}
			Status struct {
				Parents                                                     []routeParent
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
		if r.Kind == "PodDisruptionBudget" {
			if live.Metadata.Generation > 0 && s.ObservedGeneration >= live.Metadata.Generation {
				return nil
			}
		} else if r.Kind == "HTTPRoute" {
			if routeReady(live.Metadata.Generation, live.Spec.ParentRefs, s.Parents) {
				return nil
			}
		} else if r.Kind == "Cluster" {
			quorumErr = nil
			for _, condition := range s.Conditions {
				if condition.Type != "Ready" || condition.Status != "True" || s.ReadyInstances != live.Spec.Instances {
					continue
				}
				switch live.Spec.Instances {
				case 1:
					return nil
				case 3:
					pin, err := c.primary(wait)
					if err == nil && pin.ha() {
						return nil
					}
					quorumErr = err
				default:
					return fmt.Errorf("unsupported CloudNativePG instance count %d", live.Spec.Instances)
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
			return errors.Join(fmt.Errorf("readiness timeout for %s/%s", r.Kind, r.Name), quorumErr)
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
	case r.Name == "cnpg-capacity":
		return 4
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

// A terminal failed Job will never retry on apply. Replace only the two
// repeatable install checks, never a migration or a running Job.
func (c *Client) clearFailedCheck(ctx context.Context, name string) error {
	if name != "preflight" && name != "storage-init" {
		return errors.New("job is not a retryable install check")
	}
	var job struct {
		Metadata struct {
			UID, ResourceVersion, Name, Namespace, DeletionTimestamp string
			Labels                                                   map[string]string
			ManagedFields                                            []struct{ Manager, Operation string }
		}
		Status struct {
			Active, Succeeded int
			Conditions        []struct{ Type, Status string }
		}
	}
	raw, err := c.run(ctx, nil, "get", "job", name, "--ignore-not-found", "--show-managed-fields", "-o", "json")
	if err != nil || len(raw) == 0 {
		return err
	}
	if err := json.Unmarshal(raw, &job); err != nil {
		return errors.New("invalid install job response")
	}
	failed := false
	for _, condition := range job.Status.Conditions {
		if condition.Type == "Failed" && condition.Status == "True" {
			failed = true
		}
	}
	if !failed {
		return nil
	}
	meta := job.Metadata
	owned := false
	for _, field := range meta.ManagedFields {
		if field.Manager == "kaede" && field.Operation == "Apply" {
			owned = true
		}
	}
	if !owned || meta.Labels["app.kubernetes.io/part-of"] != "kaede" || meta.Name != name || meta.Namespace != c.target.Namespace || meta.UID == "" || meta.ResourceVersion == "" || meta.DeletionTimestamp != "" || job.Status.Active != 0 || job.Status.Succeeded != 0 {
		return fmt.Errorf("cannot safely retry job/%s, verify ownership and completion", name)
	}
	owner, _ := ctx.Value(leaseOwnerKey{}).(string)
	if owner == "" {
		return errLeaseLost
	}
	if err := c.changeLease(ctx, owner, false, false); err != nil {
		return err
	}
	body, err := json.Marshal(Object{"apiVersion": "v1", "kind": "DeleteOptions", "propagationPolicy": "Foreground", "preconditions": Object{"uid": meta.UID, "resourceVersion": meta.ResourceVersion}})
	if err != nil {
		return err
	}
	path := "/apis/batch/v1/namespaces/" + c.target.Namespace + "/jobs/" + name
	if _, err = c.run(ctx, body, "delete", "--raw", path, "-f", "-"); err != nil {
		return err
	}
	wait, cancel := context.WithTimeout(ctx, time.Minute)
	defer cancel()
	for {
		var current struct{ Metadata struct{ UID string } }
		present, err := c.get(wait, "job", name, &current)
		if err != nil || !present {
			return err
		}
		if current.Metadata.UID != meta.UID {
			return errors.New("job replaced during cleanup")
		}
		select {
		case <-wait.Done():
			return wait.Err()
		case <-time.After(time.Second):
		}
	}
}

// Install takes ownership only of a new target. The progress record identifies
// the exact interrupted render. No object outside the inventory is pruned.
func (c *Client) Install(ctx context.Context, items []Object, record map[string]string, oldHash string, checkpoint func() error) error {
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
			if desired[Resource{"ScheduledBackup", nightly}] != nil {
				if err = c.waitArchive(op, desired[Resource{"Cluster", "kaede-pg"}]); err != nil {
					return err
				}
			}
			return c.applicationReady(op, desired)
		}
		progress, found, err := c.installProgress(op, oldHash, hash)
		if err != nil {
			return err
		}
		if found && progress.Data["inventory"] != hash {
			if err := c.checkInitialResources(op, desired, true); err != nil {
				return err
			}
			if err := c.clearFailedCheck(op, "preflight"); err != nil {
				return err
			}
			if exists, err := c.get(op, "job", "preflight", new(Object)); err != nil || exists {
				return errors.New("wait for the original preflight or retry its exact revision")
			}
			if err := c.replaceProgress(op, progress, hash, "preflight"); err != nil {
				return err
			}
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
			if err = c.write(op, "create", c.record("kaede-operation", map[string]string{"inventory": hash, "phase": "preflight"})); err != nil {
				return err
			}
		}
		if err := checkpoint(); err != nil {
			return err
		}
		preflight := !found || progress.Data["phase"] == "preflight"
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
			if preflight && priority(r) > 2 {
				current, exists, err := c.installProgress(op, "", hash)
				if err != nil || !exists || current.Data["phase"] != "preflight" {
					return errors.New("preflight checkpoint changed")
				}
				if err := c.replaceProgress(op, current, hash, "storage"); err != nil {
					return err
				}
				preflight = false
			}
			if !checked && priority(r) >= 13 {
				if err := c.applicationReady(op, desired); err != nil {
					return err
				}
				checked = true
			}
			if r.Kind == "Job" || r.Kind == "Deployment" {
				if err := c.verifyBindings(op, r.Name); err != nil {
					return err
				}
			}
			if found && r.Kind == "Job" && (r.Name == "preflight" || r.Name == "storage-init") {
				if err := c.clearFailedCheck(op, r.Name); err != nil {
					return err
				}
			}
			if preflight && r == (Resource{"Job", "preflight"}) && externalBroker(desired) {
				if _, err := c.oneOff(op, r.Name, desired[r], "python", "-c", config.VerifyBroker); err != nil {
					return err
				}
			}
			if err := c.write(op, "apply", desired[r]); err != nil {
				return err
			}
			switch r.Kind {
			case "ScheduledBackup":
				if err := c.waitArchive(op, desired[Resource{"Cluster", "kaede-pg"}]); err != nil {
					return err
				}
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
			if err := c.applicationReady(op, desired); err != nil {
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
func (c *Client) applicationReady(ctx context.Context, desired map[Resource]Object) error {
	wait, cancel := context.WithTimeout(ctx, 2*time.Minute)
	defer cancel()
	checks := []string{"worker-status", "scanner-status"}
	if desired[Resource{"StatefulSet", "prometheus"}] != nil {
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
	if desired[Resource{"Cluster", "kaede-pg"}] != nil {
		data, err := c.Probe(wait, "replica-usage")
		if err != nil || !databaseCapacityReady(data) {
			return errors.New("API cannot confirm fresh CNPG data and WAL capacity, check cnpg-capacity and kubelet volume statistics")
		}
	}
	return nil
}

// Check the consumer as well as the reporter. Broker or credential mismatch
// must not leave a successful installation with all remote growth disabled.
func databaseCapacityReady(raw []byte) bool {
	type reading struct {
		Device, State string
		Measured      int64 `json:"measured_at"`
		Total         int64 `json:"total_bytes"`
	}
	var report struct {
		Capacity struct {
			Enabled   bool
			Resources map[string]reading
		}
	}
	if json.Unmarshal(raw, &report) != nil || !report.Capacity.Enabled {
		return false
	}
	rows := report.Capacity.Resources
	data := rows["postgres"]
	return data == rows["wal"] && data.Device != "" && data.Total > 0 && data.Measured > 0 && (data.State == "normal" || data.State == "low" || data.State == "critical")
}
