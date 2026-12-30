package kubernetes

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"slices"
	"strings"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

// A handover uses the union of the two exact ingress rule lists only
// while both generations of workers can claim work. No new selectors,
// ports or namespace permissions are inferred.
type poolMove struct {
	bridge                 Object
	publishers             []Resource
	old, next              map[Resource]Object
	overlap                map[Resource]Object
	added, removed, inputs []Resource
}

func poolInventory(ns string, items []Object) (map[Resource]Object, error) {
	raw, err := json.Marshal(Workloads(items))
	if err != nil {
		return nil, err
	}
	var normalized []Object
	if err = json.Unmarshal(raw, &normalized); err != nil {
		return nil, err
	}
	return index(ns, normalized)
}

func newPoolMove(ns string, previous, desired []Object) (poolMove, error) {
	m := poolMove{overlap: map[Resource]Object{}}
	var err error
	if m.old, err = poolInventory(ns, previous); err != nil {
		return m, err
	}
	if m.next, err = poolInventory(ns, desired); err != nil {
		return m, err
	}
	if m.old[combined] != nil && m.next[combined] == nil {
		m.bridge = drainingWorker(m.old[combined])
		if m.bridge == nil {
			return m, config.ErrMaintenance
		}
		m.publishers = []Resource{{"Deployment", "api"}, {"Deployment", "gateway"}, {"Deployment", "scheduler"}}
		for _, r := range m.publishers {
			if !routingOnly(m.old[r], m.next[r]) {
				return m, config.ErrMaintenance
			}
		}
	}
	for r, obj := range m.old {
		next := m.next[r]
		if sameResource(obj, next) || slices.Contains(m.publishers, r) {
			continue
		}
		if next == nil {
			switch {
			case r == combined || r.Kind == "Deployment" && strings.HasPrefix(r.Name, "worker-"):
				m.removed = append(m.removed, r)
			case (r.Kind == "Secret" || r.Kind == "ConfigMap") && versionedInput.MatchString(r.Name): // retain versioned inputs for rollback
			default:
				return m, config.ErrMaintenance
			}
			continue
		}
		if r.Kind != "NetworkPolicy" {
			return m, config.ErrMaintenance
		}
		prior := maps.Clone(obj["spec"].(Object))
		future := maps.Clone(next["spec"].(Object))
		a, _ := prior["ingress"].([]any)
		b, _ := future["ingress"].([]any)
		delete(prior, "ingress")
		delete(future, "ingress")
		if len(a) == 0 || len(b) == 0 || !sameResource(prior, future) {
			return m, config.ErrMaintenance
		}
		prior["ingress"] = slices.Concat(a, b)
		union := maps.Clone(obj)
		union["spec"] = prior
		m.overlap[r] = union
	}
	for r := range m.next {
		if m.old[r] != nil {
			continue
		}
		switch {
		case r.Kind == "Deployment" && strings.HasPrefix(r.Name, "worker-"):
			m.added = append(m.added, r)
		case (r.Kind == "Secret" || r.Kind == "ConfigMap") && versionedInput.MatchString(r.Name):
			m.inputs = append(m.inputs, r)
		default:
			return m, config.ErrMaintenance
		}
	}
	if len(m.added) == 0 || len(m.removed) == 0 {
		return m, config.ErrMaintenance
	}
	return m, nil
}

func (c *Client) retirePool(ctx context.Context, r Resource, expected Object) error {
	if r != combined && (r.Kind != "Deployment" || !strings.HasPrefix(r.Name, "worker-")) {
		return config.ErrMaintenance
	}
	owner, _ := ctx.Value(leaseOwnerKey{}).(string)
	if owner == "" {
		return errLeaseLost
	}
	if err := c.changeLease(ctx, owner, false, false); err != nil {
		return err
	}
	raw, err := c.run(ctx, nil, "get", "deployment", r.Name, "--ignore-not-found", "--show-managed-fields", "-o", "json")
	if err != nil || len(raw) == 0 {
		return err
	}
	var live Object
	if json.Unmarshal(raw, &live) != nil || !projected(expected, live) {
		return config.ErrRecovery
	}
	meta, _ := live["metadata"].(Object)
	uid, _ := meta["uid"].(string)
	version, _ := meta["resourceVersion"].(string)
	fields, _ := meta["managedFields"].([]any)
	owned := slices.ContainsFunc(fields, func(v any) bool {
		f, _ := v.(Object)
		return f["manager"] == "kaede" && f["operation"] == "Apply" && f["subresource"] == nil
	})
	if uid == "" || version == "" || !owned || meta["deletionTimestamp"] != nil {
		return config.ErrRecovery
	}
	body, err := json.Marshal(Object{"apiVersion": "v1", "kind": "DeleteOptions", "propagationPolicy": "Foreground", "preconditions": Object{"uid": uid, "resourceVersion": version}})
	if err != nil {
		return err
	}
	path := "/apis/apps/v1/namespaces/" + c.target.Namespace + "/deployments/" + r.Name
	if _, err = c.run(ctx, body, "delete", "--raw", path, "-f", "-"); err != nil {
		return err
	}
	wait, cancel := context.WithTimeout(ctx, 4*time.Minute)
	defer cancel()
	for {
		var current struct{ Metadata struct{ UID string } }
		found, err := c.get(wait, "deployment", r.Name, &current)
		if err != nil || !found {
			return err
		}
		if current.Metadata.UID != uid {
			return errors.New("worker replaced during retirement")
		}
		select {
		case <-wait.Done():
			return fmt.Errorf("waiting for worker %s: %w", r.Name, wait.Err())
		case <-time.After(time.Second):
		}
	}
}

func (c *Client) CheckPoolMove(previous, desired []Object, oldMapping, newMapping string) error {
	if oldMapping != "" || newMapping != "" {
		return config.ErrMaintenance
	}
	_, err := newPoolMove(c.target.Namespace, previous, desired)
	return err
}

// An interrupted run may have applied only part of the overlap or retired
// only some of the old consumers. Only accept those exact intermediate states.
func (c *Client) poolSource(ctx context.Context, m poolMove, resume bool) (map[Resource]Object, error) {
	current := maps.Clone(m.old)
	if resume {
		resources := slices.Concat(m.added, m.removed, m.publishers)
		for r := range m.overlap {
			resources = append(resources, r)
		}
		for _, r := range resources {
			var live Object
			found, err := c.get(ctx, r.Kind, r.Name, &live)
			if err != nil {
				return nil, err
			}
			if !found && m.overlap[r] == nil && !slices.Contains(m.publishers, r) {
				delete(current, r)
				continue
			}
			delete(current, r)
			candidates := []Object{m.old[r], m.next[r], m.overlap[r]}
			if r == combined {
				candidates = append(candidates, m.bridge)
			}
			for _, expected := range candidates {
				if expected != nil && projected(expected, live) {
					current[r] = expected
					break
				}
			}
			if current[r] == nil {
				return nil, config.ErrRecovery
			}
		}
	}
	items := poolItems(current)
	changes, err := c.Preview(ctx, items, items)
	if err != nil || len(changes) != 0 {
		return nil, errors.Join(err, config.ErrRecovery)
	}
	return current, nil
}

func (c *Client) poolReady(ctx context.Context, cfg *config.Config, target map[Resource]Object) error {
	pools := maps.Clone(cfg.Workers)
	for name, p := range pools {
		spec, _ := target[Resource{"Deployment", "worker-" + name}]["spec"].(Object)
		count, _ := spec["replicas"].(float64)
		if count < 1 {
			return config.ErrMaintenance
		}
		p.Replicas = int(count)
		pools[name] = p
	}
	raw, err := c.Probe(ctx, "worker-status")
	if err != nil {
		return err
	}
	return config.VerifyPoolLeases(pools, raw)
}

func (c *Client) switchPools(ctx context.Context, m poolMove, current map[Resource]Object, check func() error) error {
	for _, policy := range m.overlap {
		if err := c.write(ctx, "apply", policy); err != nil {
			return err
		}
	}
	for _, r := range m.added {
		if current[r] == nil {
			if _, err := c.createRestored(ctx, m.next[r]); err != nil {
				return err
			}
			current[r] = m.next[r]
		}
	}
	// Restore a failed drain rollout before waiting for its replacement.
	if m.next[combined] != nil && !sameResource(current[combined], m.next[combined]) {
		if err := c.write(ctx, "apply", m.next[combined]); err != nil {
			return err
		}
		current[combined] = m.next[combined]
	}
	// Each process waits for its worker ID to be safe to reuse. Let
	// those waits overlap while the original consumers remain active.
	for _, r := range m.added {
		if err := c.wait(ctx, r); err != nil {
			return err
		}
	}
	if err := check(); err != nil {
		return err
	}
	if len(m.publishers) > 0 {
		// The combined worker drains pending legacy work but publishes
		// retries and follow-up tasks only to verified role consumers.
		if m.bridge != nil && current[combined] != nil {
			if !sameResource(m.bridge, current[combined]) {
				if err := c.write(ctx, "apply", m.bridge); err != nil {
					return err
				}
				current[combined] = m.bridge
			}
			if err := c.wait(ctx, combined); err != nil {
				return err
			}
		}
		if err := c.switchPublishers(ctx, m); err != nil {
			return err
		}
		if err := check(); err != nil {
			return err
		}
	}
	for _, r := range m.removed {
		if current[r] != nil {
			if err := c.retirePool(ctx, r, current[r]); err != nil {
				return err
			}
		}
	}
	if len(m.publishers) > 0 {
		if err := config.ConfirmDrain(ctx, c.Probe, m.next[combined] != nil); err != nil {
			// A late retry during recovery still needs its role consumer.
			// Keep both generations accessible until the next exact resume.
			if m.next[combined] != nil && ctx.Err() == nil {
				for _, r := range m.removed {
					if current[r] != nil {
						if _, e := c.createRestored(ctx, current[r]); e != nil {
							err = errors.Join(err, e)
						}
					}
				}
			}
			return err
		}
	}
	for r := range m.overlap {
		if err := c.write(ctx, "apply", m.next[r]); err != nil {
			return err
		}
	}
	return check()
}

func (c *Client) MovePools(ctx context.Context, previous, desired []Object, old, next *config.Config, before, after config.Deployment, journal func(context.Context, config.Deployment) error) error {
	if before.Infisical != "" || after.Infisical != "" || before.Version != after.Version {
		return config.ErrMaintenance
	}
	m, err := newPoolMove(c.target.Namespace, previous, desired)
	if err != nil {
		return err
	}
	return c.WithLease(ctx, func(op context.Context) error {
		resume := after.Phase == "application"
		record, err := c.Release(op)
		if err != nil || record["version"] != before.Version || record["migration_manifest"] == "" || !c.Ready(op) {
			return config.ErrRecovery
		}
		committed := resume && record["inventory"] == after.Digest && record["revision"] == after.Revision
		if !committed && (record["inventory"] != before.Digest || record["revision"] != before.Revision) {
			return config.ErrRecovery
		}
		current, err := c.poolSource(op, m, resume)
		if err != nil {
			return err
		}
		changes, err := c.Preview(op, poolItems(current), Workloads(desired))
		if err != nil {
			return err
		}
		for _, ch := range changes {
			if ch.Drift || ch.Action == "ownership-conflict" {
				return config.ErrRecovery
			}
			if committed && ch.Action != "retain" && ch.Action != "reuse" {
				return config.ErrRecovery
			}
		}
		check := func() error { return c.poolReady(op, next, m.next) }
		if !resume && len(m.publishers) > 0 {
			if err = config.CheckRouteActivity(op, c.Probe); err != nil {
				return errors.Join(config.ErrPreflight, err)
			}
		}
		if !committed {
			if err = c.CheckImages(op, desired, map[string]string{"backend": record["backend"]}); err != nil {
				return err
			}
			for _, ch := range changes {
				if ch.Action == "create" && slices.Contains(m.inputs, ch.Resource) {
					if err = c.write(op, "create", m.next[ch.Resource]); err != nil {
						return err
					}
				}
			}
			after.Phase = "application"
			if err = journal(op, after); err != nil {
				return err
			}
			if err = c.switchPools(op, m, current, check); err != nil {
				// Recheck the actual prefix before reversing. A changed or unowned
				// resource leaves the journal open for supervised recovery.
				live, e := c.poolSource(op, m, true)
				if e != nil {
					return errors.Join(err, e)
				}
				// Never roll back a conflicting create by deleting the winner.
				for _, r := range m.added {
					if live[r] != nil && current[r] == nil {
						return errors.Join(err, config.ErrRecovery)
					}
				}
				reverse := poolMove{old: m.next, next: m.old, added: m.removed, removed: m.added, overlap: m.overlap, publishers: m.publishers}
				if e = c.switchPools(op, reverse, live, func() error { return c.poolReady(op, old, m.old) }); e != nil {
					return errors.Join(err, e)
				}
				if e = c.checkPoolResult(op, m.old, m.added); e != nil {
					return errors.Join(err, e)
				}
				return config.Restored(err, journal(op, before))
			}
		}
		if err = c.checkPoolResult(op, m.next, m.removed); err != nil {
			return err
		}
		if committed && len(m.publishers) > 0 {
			if err = config.AwaitDrain(op, c.Probe, false); err != nil {
				return err
			}
		}
		if err = check(); err != nil {
			return err
		}
		if !c.Ready(op) {
			return config.ErrRecovery
		}
		if err = c.applicationReady(op, m.next); err != nil {
			return err
		}
		result := maps.Clone(record)
		result["revision"], result["inventory"] = after.Revision, after.Digest
		if err = c.completeRecord(op, desired, result); err != nil {
			return err
		}
		if result["migration_manifest"] != record["migration_manifest"] || result["schema"] != record["schema"] {
			return config.ErrRecovery
		}
		if !committed {
			if err = c.write(op, "apply", c.record("kaede-release", result)); err != nil {
				return err
			}
		}
		after.Phase = ""
		return journal(op, after)
	})
}

func poolItems(index map[Resource]Object) []Object {
	items := make([]Object, 0, len(index))
	for _, obj := range index {
		items = append(items, obj)
	}
	return items
}

func (c *Client) checkPoolResult(ctx context.Context, target map[Resource]Object, retired []Resource) error {
	for _, r := range retired {
		var obj Object
		if found, err := c.get(ctx, r.Kind, r.Name, &obj); err != nil || found {
			return errors.Join(err, config.ErrRecovery)
		}
	}
	items := poolItems(target)
	if changes, err := c.Preview(ctx, items, items); err != nil || len(changes) > 0 {
		return errors.Join(err, config.ErrRecovery)
	}
	return nil
}
