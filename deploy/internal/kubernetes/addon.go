package kubernetes

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"reflect"
	"slices"
	"strings"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/platform"
)

type ComponentPlan struct {
	Component  string   `json:"component"`
	Version    string   `json:"version"`
	ClusterUID string   `json:"cluster_uid"`
	Namespace  string   `json:"namespace"`
	Changes    []Change `json:"changes"`
	Digest     string   `json:"digest"`
	Applied    bool     `json:"applied"`
}
type componentWrite struct {
	Resource
	Action  string
	Object  Object
	migrate bool
}

// kubectl create recorded Update ownership, which conflicts even with the
// same manager applying a new version. Never displace another spec writer.
func platformUpdateOwner(meta Object) bool {
	fields, _ := meta["managedFields"].([]any)
	legacy := false
	for _, raw := range fields {
		field, ok := raw.(Object)
		if !ok {
			return false
		}
		if sub, _ := field["subresource"].(string); sub != "" {
			continue
		}
		if field["manager"] != "kaede-platform" {
			return false
		}
		switch field["operation"] {
		case "Update":
			legacy = true
		case "Apply":
		default:
			return false
		}
	}
	return legacy
}

func (w componentWrite) args(preview bool) []string {
	args := []string{w.Action, "--field-manager=kaede-platform", "-f", "-"}
	if w.Action == "apply" {
		args = append(args, "--server-side")
		if w.migrate {
			args = append(args, "--force-conflicts")
		}
	}
	if preview {
		args = append(args, "--dry-run=server", "-o", "json")
	}
	return args
}

func (c *Client) previewComponent(ctx context.Context, component platform.Component) (ComponentPlan, []componentWrite, error) {
	report := ComponentPlan{Component: component.Name, Version: component.Version, Namespace: c.target.Namespace, ClusterUID: c.target.ClusterUID}
	if err := c.verify(ctx); err != nil {
		return report, nil, err
	}
	apis, err := c.run(ctx, nil, "api-versions")
	if err != nil {
		return report, nil, err
	}
	for _, v := range component.Requires {
		if !slices.Contains(strings.Fields(string(apis)), v) {
			return report, nil, fmt.Errorf("missing prerequisite API %s", v)
		}
	}
	var writes []componentWrite
	var fingerprints []any
	for _, item := range component.Objects {
		meta := item["metadata"].(Object)
		r := Resource{Kind: item["kind"].(string), Name: meta["name"].(string)}
		if ns, ok := meta["namespace"]; ok && ns != c.target.Namespace {
			return report, nil, errors.New("component namespace mismatch")
		}
		var live Object
		currentData, err := c.run(ctx, nil, "get", r.Kind, r.Name, "--ignore-not-found", "--show-managed-fields", "-o", "json")
		found := len(currentData) > 0
		if err != nil || found && json.Unmarshal(currentData, &live) != nil {
			return report, nil, fmt.Errorf("cannot inspect field ownership for %s/%s", r.Kind, r.Name)
		}
		migrate := false
		action := "create"
		desired, err := json.Marshal(item)
		if err != nil {
			return report, nil, err
		}
		var target Object
		if json.Unmarshal(desired, &target) != nil {
			return report, nil, errors.New("invalid component object")
		}
		if found {
			current, _ := live["metadata"].(Object)
			labels, _ := current["labels"].(Object)
			if labels[platform.Owner] != component.Name || current["uid"] == nil || current["resourceVersion"] == nil {
				return report, nil, fmt.Errorf("%s/%s belongs to another installation", r.Kind, r.Name)
			}
			migrate = platformUpdateOwner(current)
			fingerprints = append(fingerprints, current["uid"], current["generation"], labels[platform.Release], migrate)
			target["metadata"].(Object)["uid"] = current["uid"]
			action = "apply"
			target["metadata"].(Object)["resourceVersion"] = current["resourceVersion"]
			if r.Kind == platform.PolicyKind && migrate {
				// validationActions is a set. Applying Deny after create
				// otherwise leaves Audit and Warn owned by the Update manager.
				// Replace only our own policy, retaining the live UID, version
				// and controller metadata. The server checks the version on PUT.
				action = "replace"
				preserved := maps.Clone(current)
				delete(preserved, "managedFields")
				preservedLabels := maps.Clone(labels)
				maps.Copy(preservedLabels, meta["labels"].(Object))
				preserved["labels"] = preservedLabels
				target["metadata"] = preserved
			}
		}
		raw, err := json.Marshal(target)
		if err != nil {
			return report, nil, err
		}
		write := componentWrite{Resource: r, Action: action, Object: target, migrate: migrate}
		data, err := c.run(ctx, raw, write.args(true)...)
		if err != nil {
			return report, nil, fmt.Errorf("server rejected %s/%s, check ownership, webhooks and API compatibility", r.Kind, r.Name)
		}
		var proposed Object
		if json.Unmarshal(data, &proposed) != nil || proposed["metadata"] == nil {
			return report, nil, errors.New("invalid preview response")
		}
		if r.Kind == platform.PolicyKind && !samePolicyActions(target, proposed) {
			return report, nil, errors.New("server preview does not match the requested image policy actions")
		}
		if found {
			if reflect.DeepEqual(normalize(live), normalize(proposed)) {
				action = "unchanged"
			} else if r.Kind == "CustomResourceDefinition" {
				// A schema migration or conversion webhook needs its own recovery rehearsal.
				if !reflect.DeepEqual(live["spec"], proposed["spec"]) {
					return report, nil, errors.New("CRD change requires an independent migration")
				}
			}
		}
		report.Changes = append(report.Changes, Change{Resource: r, Action: action})
		write.Action = action
		writes = append(writes, write)
	}
	payload, err := json.Marshal([]any{report, component.Objects, fingerprints})
	if err != nil {
		return report, nil, err
	}
	report.Digest = fmt.Sprintf("%x", sha256.Sum256(payload))
	return report, writes, nil
}

// Component previews and applies share the exact signed objects. There is no
// forced adoption or removal. Repeat the entire preview under the operation
// lease and reject any stale approval before the first resource write.
func (c *Client) Component(ctx context.Context, component platform.Component, approval string) (ComponentPlan, error) {
	return c.guardedComponent(ctx, component, approval, nil)
}

func (c *Client) guardedComponent(ctx context.Context, component platform.Component, approval string, guard func(context.Context, ComponentPlan) error) (ComponentPlan, error) {
	if approval == "" {
		plan, _, err := c.previewComponent(ctx, component)
		if err == nil && guard != nil {
			err = guard(ctx, plan)
		}
		return plan, err
	}
	var result ComponentPlan
	err := c.WithLease(ctx, func(ctx context.Context) error {
		report, writes, err := c.previewComponent(ctx, component)
		if err != nil {
			return err
		}
		if approval != report.Digest {
			return errors.New("platform preview changed, review the new plan")
		}
		if guard != nil {
			if err = guard(ctx, report); err != nil {
				return err
			}
		}
		for _, change := range writes {
			if err := c.verify(ctx); err != nil {
				return err
			}
			if change.Action != "unchanged" {
				data, err := json.Marshal(change.Object)
				if err != nil {
					return err
				}
				if _, err = c.run(ctx, data, change.args(false)...); err != nil {
					return fmt.Errorf("component stopped at %s/%s, refresh preview before resuming", change.Kind, change.Name)
				}
				if change.Kind == platform.PolicyKind {
					var live Object
					if ok, err := c.get(ctx, change.Kind, change.Name, &live); err != nil || !ok || !samePolicyActions(change.Object, live) {
						return errors.New("cannot confirm the installed image policy actions")
					}
				}
			}
			if err = c.waitComponent(ctx, change.Resource); err != nil {
				return err
			}
		}
		result = report
		result.Applied = true
		return nil
	})
	return result, err
}

func (c *Client) waitComponent(ctx context.Context, r Resource) error {
	var args []string
	switch r.Kind {
	case "CustomResourceDefinition":
		args = []string{"wait", "--for=condition=Established"}
	case "Deployment", "DaemonSet", "StatefulSet":
		args = []string{"rollout", "status"}
	default:
		return nil
	}
	wait, cancel := context.WithTimeout(ctx, 10*time.Minute)
	defer cancel()
	for {
		_, err := c.run(wait, nil, append(args, r.Kind+"/"+r.Name, "--timeout=15s")...)
		if err == nil {
			return nil
		}
		select {
		case <-wait.Done():
			return fmt.Errorf("component readiness timeout for %s/%s", r.Kind, r.Name)
		case <-time.After(2 * time.Second):
		}
	}
}
