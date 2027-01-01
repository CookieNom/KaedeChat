package kubernetes

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"reflect"
	"slices"
	"sort"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
)

// Jobs describe one-time operations. Retain their history and run a uniquely
// named copy for each transition instead of mutating an immutable pod template.
func Workloads(items []Object) []Object {
	out := make([]Object, 0, len(items))
	for _, item := range items {
		if item["kind"] != "Job" {
			out = append(out, item)
		}
	}
	return out
}

func (c *Client) oneOff(ctx context.Context, role string, template Object, command ...string) (jobName string, result error) {
	defer func() {
		if role == "preflight" && result != nil {
			result = errors.Join(config.ErrPreflight, result)
		}
	}()
	if template == nil {
		return "", errors.New("missing upgrade job")
	}
	if err := c.verifyBindings(ctx, role); err != nil {
		return "", err
	}
	b, err := json.Marshal(template)
	if err != nil {
		return "", err
	}
	var job Object
	if err = json.Unmarshal(b, &job); err != nil {
		return "", err
	}
	if len(command) > 0 {
		pod := job["spec"].(Object)["template"].(Object)["spec"].(Object)
		containers, _ := pod["containers"].([]any)
		if len(containers) != 1 {
			return "", errors.New("unexpected job containers")
		}
		container := containers[0].(Object)
		container["command"] = command
		delete(container, "args")
	}
	var id [8]byte
	if _, err = rand.Read(id[:]); err != nil {
		return "", err
	}
	name := fmt.Sprintf("%s-%x", role, id)
	job["metadata"].(Object)["name"] = name
	if err = c.write(ctx, "create", job); err != nil {
		return "", err
	}
	return name, c.wait(ctx, Resource{"Job", name})
}

func (c *Client) migrationReport(ctx context.Context, image string, baseline []byte, preflight Object) ([]byte, error) {
	if len(baseline) > 96<<10 {
		return nil, errors.New("migration baseline too large for job")
	}
	pod := Object{"restartPolicy": "Never", "automountServiceAccountToken": false, "enableServiceLinks": false,
		"containers": []Object{{"name": "analysis", "image": image, "command": []string{"python", "-c",
			"import json,sys; from pathlib import Path; from app.core.migration_safety import migration_plan; print(json.dumps(migration_plan(sys.argv[1], Path('migrations'))))", string(baseline)},
			"securityContext": Object{"allowPrivilegeEscalation": false, "runAsNonRoot": true, "runAsUser": 10001, "readOnlyRootFilesystem": true, "capabilities": Object{"drop": []string{"ALL"}}}}}}
	if preflight != nil {
		source := preflight["spec"].(Object)["template"].(Object)["spec"].(Object)
		if pulls, ok := source["imagePullSecrets"]; ok {
			pod["imagePullSecrets"] = pulls
		}
	}
	job := Object{"kind": "Job", "apiVersion": "batch/v1", "metadata": Object{"namespace": c.target.Namespace},
		"spec": Object{"backoffLimit": 0, "template": Object{"spec": pod}}}
	name, err := c.oneOff(ctx, "analysis", job)
	if err != nil {
		return nil, err
	}
	return c.run(ctx, nil, "logs", "job/"+name)
}

// PreviousBindings keeps the rollback inputs separate from the desired ones.
func (c *Client) PreviousBindings(previous *Client) error {
	if !reflect.DeepEqual(previous.target, c.target) {
		return errors.New("credential targets differ")
	}
	c.previousBindings = previous.bindings
	return nil
}

// A lost connection can leave a prefix of the rollout applied, or a
// partially recovered rollout. Every changed deployment must exactly pass
// the ordinary server preview against either the source or the target.
func (c *Client) rolloutSource(ctx context.Context, previous []Object, next map[Resource]Object, updates []Resource, resume bool) ([]Object, error) {
	source := Workloads(previous)
	changes, err := c.Preview(ctx, source, source)
	if err != nil {
		return nil, err
	}
	if len(changes) == 0 {
		return source, nil
	}
	if !resume {
		return nil, config.ErrRecovery
	}
	mixed, err := index(c.target.Namespace, source)
	if err != nil {
		return nil, err
	}
	for _, change := range changes {
		r := change.Resource
		if change.Action != "update" || !slices.Contains(updates, r) {
			return nil, config.ErrRecovery
		}
		mixed[r] = next[r]
	}
	source = source[:0]
	for _, item := range mixed {
		source = append(source, item)
	}
	changes, err = c.Preview(ctx, source, source)
	if err != nil || len(changes) != 0 {
		return nil, config.ErrRecovery
	}
	return source, nil
}

func (c *Client) verifyStorage(ctx context.Context, next map[Resource]Object) error {
	_, err := c.oneOff(ctx, "storage-init", next[Resource{"Job", "storage-init"}], "python", "-c", config.VerifyS3)
	return err
}

type UpgradeOptions struct {
	Baseline        []byte
	PreviousScanner string
	Rollback        bool
	CheckS3         bool
	CheckBroker     bool
}

func (c *Client) Upgrade(ctx context.Context, previous, desired []Object, before, after config.Deployment, target *release.Manifest, options UpgradeOptions, journal func(context.Context, config.Deployment) error) error {
	baseline, rollback := options.Baseline, options.Rollback
	old, err := index(c.target.Namespace, previous)
	if err != nil {
		return err
	}
	next, err := index(c.target.Namespace, desired)
	if err != nil {
		return err
	}
	settings := before.Version == after.Version && (before.Revision != after.Revision || before.Infisical != after.Infisical)
	updates, inputs, err := rolloutChanges(old, next, settings, options.PreviousScanner, target.Images["clamav"])
	if err != nil {
		return err
	}
	return c.WithLease(ctx, func(op context.Context) error {
		source := *c
		if settings {
			source.bindings = c.previousBindings
			if err := source.verifyBindings(op, ""); err != nil {
				return err
			}
		}
		if err := c.verifyBindings(op, ""); err != nil {
			return err
		}
		resume := after.Phase == "application"
		record, err := c.Release(op)
		// The release write may have succeeded before the local journal write.
		if err == nil && resume && record["inventory"] == after.Digest && record["version"] == after.Version && record["revision"] == after.Revision {
			changes, e := c.Preview(op, Workloads(desired), Workloads(desired))
			if e != nil || len(changes) != 0 || !c.Ready(op) || c.applicationReady(op, next) != nil {
				return config.ErrRecovery
			}
			live := map[string]string{}
			if c.completeRecord(op, desired, live) != nil || live["migration_manifest"] != record["migration_manifest"] || live["schema"] != record["schema"] || (!settings && fmt.Sprintf("%x", sha256.Sum256([]byte(live["migration_manifest"]))) != target.MigrationSHA256) {
				return config.ErrRecovery
			}
			after.Phase = ""
			return journal(op, after)
		}
		if err != nil || record["inventory"] != before.Digest || record["version"] != before.Version || record["revision"] != before.Revision || record["migration_manifest"] == "" || (!settings && record["migration_manifest"] != string(baseline)) {
			return errors.New("release record changed or does not match migration baseline")
		}
		current, err := c.rolloutSource(op, previous, next, updates, resume)
		if err != nil || !c.transitionSourceReady(op, rollback || resume) {
			return errors.New("source is unhealthy or drifted")
		}
		changes, err := c.Preview(op, current, Workloads(desired))
		if err != nil {
			return err
		}
		reuse := map[Resource]bool{}
		for _, change := range changes {
			if change.Action == "reuse" {
				reuse[change.Resource] = true
			}
			if change.Drift || change.Action == "ownership-conflict" {
				return errors.New("target drift or existing unmanaged resource")
			}
		}
		// The migration Job may run on a different node from dedicated workers.
		required := map[string]string{"frontend": target.Images["frontend"], "backend": target.Images["backend"]}
		if slices.Contains(updates, Resource{"StatefulSet", "clamav"}) {
			required["clamav"] = target.Images["clamav"]
		}
		if err = c.CheckImages(op, desired, required); err != nil {
			return err
		}
		// Only create new versioned inputs. Keep old revisions for rollback.
		for _, r := range inputs {
			if reuse[r] {
				continue
			}
			if err = c.write(op, "create", next[r]); err != nil {
				return err
			}
		}
		preflight := next[Resource{"Job", "preflight"}]
		if _, err = c.oneOff(op, "preflight", preflight); err != nil {
			return err
		}
		if options.CheckBroker {
			if _, err = c.oneOff(op, "preflight", preflight, "python", "-c", config.VerifyBroker); err != nil {
				return err
			}
		}
		if !rollback && !settings && !resume {
			report, err := c.migrationReport(op, target.Images["backend"], baseline, preflight)
			if err != nil {
				return err
			}
			if err = target.UpgradePath(before.Version, baseline, report); err != nil {
				return err
			}
			after.Phase = "online-migration"
			if err = journal(op, after); err != nil {
				return err
			}
			command, err := target.MigrationCommand(baseline)
			if err != nil {
				return err
			}
			if _, err = c.oneOff(op, "migrate", next[Resource{"Job", "migrate"}], command...); err != nil {
				return err
			}
			if !c.Ready(op) {
				return errors.New("source lost readiness after migration")
			}
		}
		if options.CheckS3 || (!rollback && !settings) {
			if err = c.verifyStorage(op, next); err != nil {
				if settings {
					return errors.Join(config.ErrPreflight, err)
				}
				return fmt.Errorf("media bucket access check before application switch: %w", err)
			}
		}
		after.Phase = "application"
		if err = journal(op, after); err != nil {
			return err
		}
		apply := func(bindingClient *Client, r Resource, item Object) error {
			if err := bindingClient.verifyBindings(op, r.Name); err != nil {
				return err
			}
			if err := c.write(op, "apply", item); err != nil {
				return err
			}
			return c.wait(op, r)
		}
		recoverApp := func(applied []Resource, cause error) error {
			for i := len(applied) - 1; i >= 0; i-- {
				r := applied[i]
				if e := apply(&source, r, old[r]); e != nil {
					return errors.Join(cause, e)
				}
			}
			if !c.Ready(op) {
				return errors.Join(cause, errors.New("application recovery incomplete"))
			}
			return config.Restored(cause, journal(op, before))
		}
		for i, r := range updates {
			if err = apply(c, r, next[r]); err != nil {
				if resume {
					return recoverApp(updates, err)
				}
				return recoverApp(updates[:i+1], err)
			}
		}
		result := map[string]string{"revision": after.Revision, "version": after.Version, "inventory": after.Digest, "backend": target.Images["backend"], "frontend": target.Images["frontend"]}
		if err = c.completeRecord(op, desired, result); err != nil {
			return recoverApp(updates, err)
		}
		expected := target.MigrationSHA256
		if settings {
			expected = fmt.Sprintf("%x", sha256.Sum256([]byte(record["migration_manifest"])))
		}
		if fmt.Sprintf("%x", sha256.Sum256([]byte(result["migration_manifest"]))) != expected {
			return recoverApp(updates, errors.New("running schema differs from signed release"))
		}
		if !c.Ready(op) {
			return recoverApp(updates, errors.New("application readiness failed"))
		}
		if err = c.applicationReady(op, next); err != nil {
			return recoverApp(updates, err)
		}
		if err = c.write(op, "apply", c.record("kaede-release", result)); err != nil {
			return err
		}
		after.Phase = ""
		return journal(op, after)
	})
}

// Stored JSON uses generic maps, lists and numbers. Compare the exact
// serialized resources, independent of the renderer's Go container types.
func sameResource(a, b Object) bool {
	left, e := json.Marshal(a)
	right, err := json.Marshal(b)
	return err == nil && e == nil && bytes.Equal(left, right)
}

// A settings edit may resize an existing HA budget or toggle the push
// hostname. Never change selectors, Gateway listeners or backends here.
func managedSetting(r Resource, old, next map[Resource]Object) bool {
	a, ok := old[r]["spec"].(Object)
	b, valid := next[r]["spec"].(Object)
	if !ok || !valid {
		return false
	}
	expected := maps.Clone(old[r])
	spec := maps.Clone(a)
	expected["spec"] = spec
	switch {
	case r.Kind == "PodDisruptionBudget":
		for _, inventory := range []map[Resource]Object{old, next} {
			deployment, _ := inventory[Resource{"Deployment", r.Name}]["spec"].(Object)
			budget, _ := inventory[r]["spec"].(Object)
			count, err := json.Marshal([]any{deployment["replicas"], budget["minAvailable"]})
			var sizes [2]int
			if err != nil || json.Unmarshal(count, &sizes) != nil || sizes[0] < 2 || sizes[1] != sizes[0]-1 {
				return false
			}
		}
		spec["minAvailable"] = b["minAvailable"]
	case r == (Resource{"HTTPRoute", "kaede"}):
		hosts := func(item Object) []string {
			raw, _ := json.Marshal(item["hostnames"])
			var names []string
			if json.Unmarshal(raw, &names) != nil {
				return nil
			}
			return names
		}
		short, long := hosts(a), hosts(b)
		if len(short) > len(long) {
			short, long = long, short
		}
		if len(short) == 0 || !slices.Equal(long, append(short, "push."+short[0])) {
			return false
		}
		spec["hostnames"] = b["hostnames"]
	default:
		return false
	}
	return sameResource(expected, next[r])
}

// The scanner StatefulSet stores replaceable antivirus signatures. Roll it
// out before application pods only when both pins match the signed releases
// and claims, privileges and all other settings remain exactly as installed.
func rolloutChanges(old, next map[Resource]Object, settings bool, source, target string) ([]Resource, []Resource, error) {
	scanner := Resource{"StatefulSet", "clamav"}
	if settings || source == "" || target == "" || source == target || !containerImageOnly(old[scanner], next[scanner], scanner.Name, source, target) {
		return applicationChanges(old, next, settings)
	}
	before := maps.Clone(old)
	before[scanner] = next[scanner]
	updates, inputs, err := applicationChanges(before, next, false)
	return append([]Resource{scanner}, updates...), inputs, err
}

func applicationChanges(old, next map[Resource]Object, settings bool) (updates, inputs []Resource, err error) {
	versioned := func(r Resource) bool { return settings && (r.Kind == "ConfigMap" || r.Kind == "Secret") }
	for r := range old {
		if next[r] == nil && !versioned(r) {
			return nil, nil, errors.New("resource removal requires maintenance")
		}
	}
	for r, item := range next {
		if old[r] == nil {
			if !versioned(r) {
				return nil, nil, errors.New("resource addition requires maintenance")
			}
			inputs = append(inputs, r)
			continue
		}
		if sameResource(old[r], item) || r.Kind == "Job" {
			continue
		}
		if (r.Kind != "Deployment" || r.disruptive()) && !(settings && managedSetting(r, old, next)) {
			return nil, nil, fmt.Errorf("%s/%s requires maintenance", r.Kind, r.Name)
		}
		updates = append(updates, r)
	}
	order := func(r Resource) int {
		if r.Kind == "PodDisruptionBudget" {
			return 12
		}
		return priority(r)
	}
	sort.Slice(updates, func(i, j int) bool {
		if order(updates[i]) != order(updates[j]) {
			return order(updates[i]) < order(updates[j])
		}
		return updates[i].Name < updates[j].Name
	})
	return updates, inputs, nil
}
