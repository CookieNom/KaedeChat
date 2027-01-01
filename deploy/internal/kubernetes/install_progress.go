package kubernetes

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
)

type installMarker struct {
	Metadata struct{ UID, ResourceVersion string }
	Data     map[string]string
}

// HA omits bundled Dragonfly. Its external endpoint is available before
// storage starts, while the operator can still correct the credentials.
func externalBroker(desired map[Resource]Object) bool {
	return desired[Resource{"Cluster", "kaede-pg"}] != nil && desired[Resource{"StatefulSet", "dragonfly"}] == nil
}

// PreviewInstall checks the same cluster checkpoint as Install without
// changing it. A failed immutable preflight Job must be replaced, so it
// cannot participate in the server-side apply dry run.
func (c *Client) PreviewInstall(ctx context.Context, items []Object, oldHash string) ([]Change, error) {
	hash, err := Fingerprint(items)
	if err != nil {
		return nil, err
	}
	progress, found, err := c.installProgress(ctx, oldHash, hash)
	if err != nil {
		return nil, err
	}
	if found && progress.Data["phase"] != "preflight" {
		return c.Preview(ctx, Workloads(items), Workloads(items))
	}
	desired, err := index(c.target.Namespace, items)
	if err != nil {
		return nil, err
	}
	preview := func(previous, target []Object) ([]Change, error) {
		changes, err := c.Preview(ctx, previous, target)
		if err == nil && externalBroker(desired) {
			changes = append(changes, Change{Resource: Resource{"Job", "preflight"}, Action: "verify-broker"})
		}
		return changes, err
	}
	if !found {
		return preview(nil, items)
	}
	if err := c.checkInitialResources(ctx, desired, progress.Data["inventory"] != hash); err != nil {
		return nil, err
	}
	var previous, target []Object
	for _, item := range items {
		meta := item["metadata"].(Object)
		if item["kind"] == "Job" && meta["name"] == "preflight" {
			continue
		}
		target = append(target, item)
		if priority(Resource{item["kind"].(string), meta["name"].(string)}) < 2 {
			previous = append(previous, item)
		}
	}
	changes, err := preview(previous, target)
	if err != nil {
		return nil, err
	}
	return append(changes, Change{Resource: Resource{"Job", "preflight"}, Action: "retry"}), nil
}

func (c *Client) installProgress(ctx context.Context, oldHash, hash string) (installMarker, bool, error) {
	var progress installMarker
	found, err := c.get(ctx, "configmap", "kaede-operation", &progress)
	if err != nil || !found {
		return progress, found, err
	}
	if progress.Data["inventory"] != hash && (oldHash == "" || oldHash != progress.Data["inventory"] || progress.Data["phase"] != "preflight") {
		return progress, true, errors.New("an interrupted deployment requires its original inventory after storage starts")
	}
	return progress, true, nil
}

// Advance the checkpoint before any storage controller can be created.
// A concurrent replace or loss of ownership must stop the rollout.
func (c *Client) replaceProgress(ctx context.Context, progress installMarker, hash, phase string) error {
	owner, _ := ctx.Value(leaseOwnerKey{}).(string)
	if owner == "" || progress.Metadata.ResourceVersion == "" || progress.Metadata.UID == "" || progress.Data["phase"] != "preflight" {
		return errors.New("invalid initial deployment checkpoint")
	}
	if err := c.changeLease(ctx, owner, false, false); err != nil {
		return err
	}
	item := c.record("kaede-operation", map[string]string{"inventory": hash, "phase": phase})
	meta := item["metadata"].(Object)
	meta["uid"], meta["resourceVersion"] = progress.Metadata.UID, progress.Metadata.ResourceVersion
	return c.write(ctx, "replace", item)
}

// An edited render may introduce new names. Never claim unrelated resources
// or rewrite an existing volume claim during preflight correction.
func (c *Client) checkInitialResources(ctx context.Context, desired map[Resource]Object, correcting bool) error {
	for r, item := range desired {
		if r.Kind == "Namespace" {
			continue
		}
		raw, err := c.run(ctx, nil, "get", r.qualifiedKind(), r.Name, "--ignore-not-found", "--show-managed-fields", "-o", "json")
		if err != nil {
			return err
		}
		if len(raw) == 0 {
			continue
		}
		var live Object
		if json.Unmarshal(raw, &live) != nil {
			return errors.New("invalid Kubernetes object")
		}
		meta, _ := live["metadata"].(Object)
		labels, _ := meta["labels"].(Object)
		fields, _ := meta["managedFields"].([]any)
		owned := false
		for _, entry := range fields {
			field, _ := entry.(Object)
			if field["manager"] == "kaede" && field["operation"] == "Apply" {
				owned = true
			}
		}
		if !owned || labels["app.kubernetes.io/part-of"] != "kaede" || meta["deletionTimestamp"] != nil || meta["ownerReferences"] != nil || priority(r) > 2 {
			return fmt.Errorf("cannot correct initial deployment over existing %s/%s", r.Kind, r.Name)
		}
		if correcting && r.Kind == "Job" {
			status, _ := live["status"].(Object)
			conditions, _ := status["conditions"].([]any)
			failed := false
			for _, v := range conditions {
				condition, _ := v.(Object)
				if condition["type"] == "Failed" && condition["status"] == "True" {
					failed = true
				}
			}
			if !failed {
				return errors.New("wait for the original preflight or retry its exact revision")
			}
		}
		if r.Kind == "PersistentVolumeClaim" {
			data, err := json.Marshal(item)
			var want Object
			if err != nil || json.Unmarshal(data, &want) != nil || !projected(want, live) {
				return fmt.Errorf("existing claim %s differs from the requested storage", r.Name)
			}
		}
	}
	return nil
}
