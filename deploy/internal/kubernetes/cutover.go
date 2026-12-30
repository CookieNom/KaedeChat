package kubernetes

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"slices"
	"sort"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func (c *Client) NamespaceUID(ctx context.Context) (string, error) {
	if err := c.verify(ctx); err != nil {
		return "", err
	}
	var ns struct {
		Metadata struct{ UID, DeletionTimestamp string }
	}
	ok, err := c.get(ctx, "namespace", c.target.Namespace, &ns)
	if err != nil || !ok || ns.Metadata.UID == "" || ns.Metadata.DeletionTimestamp != "" {
		return "", errors.New("cannot confirm recovery namespace identity")
	}
	return ns.Metadata.UID, nil
}

func cutoverPlan(items []Object) (existing []Object, order []Resource) {
	for _, obj := range items {
		r := Resource{obj["kind"].(string), obj["metadata"].(Object)["name"].(string)}
		if r.Kind == "Job" {
			continue
		}
		if r.Kind == "Namespace" || recoveryInput(r) || r.Kind == "StatefulSet" && slices.Contains([]string{"postgres", "garage", "dragonfly"}, r.Name) {
			existing = append(existing, obj)
		} else {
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
	return existing, order
}

// Check the original namespace and isolation before trusting any restored
// object or admitting a verification job. Unexpected policies can bypass the
// recovery policy because Kubernetes allow rules are additive.
func (c *Client) checkRecovery(ctx context.Context, uid string, existing []Object) error {
	if live, e := c.NamespaceUID(ctx); e != nil || live != uid {
		return errors.New("recovery namespace changed")
	}
	if release, e := c.Release(ctx); e != nil || release != nil {
		return errors.New("unexpected release in recovery namespace")
	}
	if err := c.CheckQuiesced(ctx); err != nil {
		return err
	}
	if err := c.checkRecoveryIsolation(ctx); err != nil {
		return err
	}
	changes, err := c.Preview(ctx, existing, existing)
	if err != nil || len(changes) > 0 {
		return errors.New("restored resources have drifted")
	}
	return nil
}

func (c *Client) checkRecoveryIsolation(ctx context.Context) error {
	raw, err := c.run(ctx, nil, "get", "networkpolicies,deployments,ingresses", "-o", "json")
	var resources struct{ Items []Object }
	if err != nil || json.Unmarshal(raw, &resources) != nil || len(resources.Items) != 1 {
		return errors.New("unexpected workloads or policies in recovery namespace")
	}
	policy := recoveryPolicy(c.target.Namespace)
	b, _ := json.Marshal(policy)
	var expected Object
	live := resources.Items[0]
	meta, _ := live["metadata"].(Object)
	// A selector added to an empty podSelector can leave most pods unprotected.
	// Compare the entire spec while allowing server-generated metadata.
	if json.Unmarshal(b, &expected) != nil || !projected(expected, live) ||
		!reflect.DeepEqual(expected["spec"], live["spec"]) || meta["deletionTimestamp"] != nil {
		return errors.New("recovery policy changed")
	}
	return nil
}

func (c *Client) Cutover(ctx context.Context, path string, d config.Deployment, items []Object, images map[string]string, verify func(context.Context) error) error {
	digest, err := Fingerprint(items)
	if err != nil || digest != d.Digest || d.Phase != "isolated-verified" || d.Project != c.Identity() || d.NamespaceUID == "" || d.RecoverySHA256 == "" || verify == nil {
		return errors.New("verified recovery checkpoint does not match the selected cluster")
	}
	desired, err := index(c.target.Namespace, items)
	if err != nil {
		return err
	}
	existing, order := cutoverPlan(items)
	var api deployment
	raw, err := json.Marshal(desired[Resource{"Deployment", "api"}])
	if err != nil || json.Unmarshal(raw, &api) != nil {
		return errors.New("invalid verification template")
	}
	helper, _, err := recoveryTemplate(c.target.Namespace, api, true, false)
	if err != nil {
		return err
	}
	return c.WithLease(ctx, func(op context.Context) error {
		if err := c.checkRecovery(op, d.NamespaceUID, existing); err != nil {
			return err
		}
		if err := c.withHelper(op, helper, verify); err != nil {
			return err
		}
		if err := c.checkRecovery(op, d.NamespaceUID, existing); err != nil {
			return err
		}
		changes, err := c.Preview(op, existing, Workloads(items))
		if err != nil {
			return err
		}
		if len(changes) != len(order) {
			return errors.New("unexpected target inventory")
		}
		for _, ch := range changes {
			if ch.Drift || ch.Action != "create" {
				return fmt.Errorf("unexpected existing %s/%s", ch.Kind, ch.Name)
			}
		}
		if err = c.CheckImages(op, items, images); err != nil {
			return err
		}
		if err = c.checkRecovery(op, d.NamespaceUID, existing); err != nil {
			return err
		}
		d.Phase = "cutover"
		if err = d.Record(path); err != nil {
			return err
		}
		var started []startedDeployment
		finish := func() error {
			for _, r := range order {
				if priority(r) > 1 {
					continue
				}
				if err := c.write(op, "create", desired[r]); err != nil {
					return err
				}
			}
			if _, err := c.oneOff(op, "preflight", desired[Resource{"Job", "preflight"}]); err != nil {
				return err
			}
			if err := c.CheckQuiesced(op); err != nil {
				return err
			}
			if live, e := c.NamespaceUID(op); e != nil || live != d.NamespaceUID {
				return errors.New("recovery namespace changed")
			}
			if err := c.change(op, "delete", "networkpolicy", "recovery-only", "--wait=true"); err != nil {
				return err
			}
			record := map[string]string{"revision": d.Revision, "version": d.Version, "inventory": digest, "backend": images["backend"], "frontend": images["frontend"]}
			checked := false
			for _, r := range order {
				if priority(r) <= 1 {
					continue
				}
				if !checked && priority(r) >= 13 {
					if !c.Ready(op) {
						return errors.New("recovered API unavailable")
					}
					if err := c.applicationReady(op, desired); err != nil {
						return err
					}
					if err := c.completeRecord(op, items, record); err != nil {
						return err
					}
					checked = true
				}
				uid, err := c.createRestored(op, desired[r])
				if uid != "" && r.Kind == "Deployment" {
					started = append(started, startedDeployment{r.Name, uid})
				}
				if err != nil {
					return err
				}
				if r.Kind == "Deployment" || r.Kind == "StatefulSet" {
					if err := c.wait(op, r); err != nil {
						return err
					}
				}
			}
			if !checked {
				return errors.New("missing recovered application edge")
			}
			if _, err := c.createRestored(op, c.record("kaede-release", record)); err != nil {
				return err
			}
			d.Phase, d.NamespaceUID, d.ArchiveSHA256, d.RecoverySHA256 = "", "", "", ""
			return d.Record(path)
		}
		if cause := finish(); cause != nil {
			cause = errors.Join(cause, c.fenceStarted(op, started))
			return errors.Join(cause, config.ErrRecovery)
		}
		return nil
	})
}
