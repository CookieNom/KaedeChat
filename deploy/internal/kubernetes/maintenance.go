package kubernetes

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"sort"
	"strconv"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/capacity"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
)

// A maintenance update can replace the read-only capacity reporter attached
// to a data PVC. Never treat that pod restart as an online application rollout.
type Maintenance struct {
	Previous, Desired []Object
	Before, After     config.Deployment
	Source, Target    *release.Manifest
	Baseline          []byte
	Rollback          bool
}

func capacityOnly(before, after Object, source, target string) bool {
	return containerImageOnly(before, after, "capacity", source, target)
}

func containerImageOnly(before, after Object, name, source, target string) bool {
	raw, err := json.Marshal([]Object{before, after})
	var normalized []Object
	if err != nil || json.Unmarshal(raw, &normalized) != nil {
		return false
	}
	spec, _ := normalized[0]["spec"].(Object)
	template, _ := spec["template"].(Object)
	pod, _ := template["spec"].(Object)
	containers, _ := pod["containers"].([]any)
	for _, item := range containers {
		container, _ := item.(Object)
		if container["name"] == name && container["image"] == source {
			container["image"] = target
			return reflect.DeepEqual(normalized[0], normalized[1])
		}
	}
	return false
}

func (m Maintenance) inventory(ns string) (map[Resource]Object, []Resource, error) {
	before, err := index(ns, m.Previous)
	if err != nil {
		return nil, nil, err
	}
	next, err := index(ns, m.Desired)
	if err != nil {
		return nil, nil, err
	}
	var order []Resource
	for r, item := range next {
		if r.Kind == "StatefulSet" && before[r] != nil && !sameResource(before[r], item) {
			rebuild := (r.Name == "clamav" || r.Name == "prometheus") && containerImageOnly(before[r], item, r.Name, m.Source.Images[r.Name], m.Target.Images[r.Name])
			if !rebuild && !capacityOnly(before[r], item, capacity.Image(m.Source.Images), capacity.Image(m.Target.Images)) {
				return nil, nil, fmt.Errorf("unsupported data changes to %s", r.Name)
			}
			before[r] = item
			order = append(order, r)
		} else if r.Kind == "Deployment" {
			if r.disruptive() && before[r] != nil && !sameResource(before[r], item) {
				role := "caddy"
				if r.Name == "livekit" {
					role = r.Name
				} else if !strings.HasSuffix(r.Name, "-bridge") {
					return nil, nil, fmt.Errorf("unsupported deployment change to %s", r.Name)
				}
				if !containerImageOnly(before[r], item, r.Name, m.Source.Images[role], m.Target.Images[role]) {
					return nil, nil, fmt.Errorf("change to %s exceeds the approved image update", r.Name)
				}
				before[r] = item
			}
			order = append(order, r)
		}
	}
	if _, _, err = applicationChanges(before, next, false); err != nil {
		return nil, nil, err
	}
	sort.Slice(order, func(i, j int) bool {
		if priority(order[i]) == priority(order[j]) {
			return order[i].Name < order[j].Name
		}
		return priority(order[i]) < priority(order[j])
	})
	return next, order, nil
}

// PrepareMaintenance runs under the same lease as the backup before stopping
// writers. Compare the installed release and admission results before downtime.
func (c *Client) PrepareMaintenance(ctx context.Context, m Maintenance) error {
	if err := release.MaintenanceTransition(m.Source, m.Target, m.Rollback); err != nil {
		return err
	}
	next, _, err := m.inventory(c.target.Namespace)
	if err != nil {
		return err
	}
	if err = c.verifyBindings(ctx, ""); err != nil {
		return err
	}
	record, err := c.Release(ctx)
	if err != nil || record["version"] != m.Before.Version || record["inventory"] != m.Before.Digest || record["revision"] != m.Before.Revision || record["migration_manifest"] != string(m.Baseline) {
		return errors.New("installed release changed before maintenance")
	}
	changes, err := c.Preview(ctx, Workloads(m.Previous), Workloads(m.Previous))
	if err != nil || len(changes) != 0 || !c.transitionSourceReady(ctx, m.Rollback) {
		return errors.New("source is unhealthy or drifted")
	}
	changes, err = c.Preview(ctx, Workloads(m.Previous), Workloads(m.Desired))
	if err != nil {
		return err
	}
	for _, change := range changes {
		if change.Drift || change.Action != "update" {
			return errors.New("unexpected maintenance inventory change")
		}
	}
	required := map[string]string{}
	for role, image := range m.Target.Images {
		if role == "backend" || role == "frontend" || m.Source.Images[role] != image {
			required[role] = image
		}
	}
	if err = c.CheckImages(ctx, m.Desired, required); err != nil {
		return err
	}
	preflight := next[Resource{"Job", "preflight"}]
	if _, err = c.oneOff(ctx, "preflight", preflight); err != nil {
		return err
	}
	if !m.Rollback {
		report, e := c.migrationReport(ctx, m.Target.Images["backend"], m.Baseline, preflight)
		if e != nil {
			return e
		}
		return m.Target.CheckMaintenance(m.Source, m.Baseline, report)
	}
	return nil
}

func (c *Client) checkMaintenanceDatabase(ctx context.Context, next map[Resource]Object) error {
	managed := next[Resource{"Cluster", "kaede-pg"}] != nil
	if managed != (c.capturePrimary != nil) || managed == (next[Resource{"StatefulSet", "postgres"}] != nil) {
		return errors.New("maintenance database differs from capture target")
	}
	if managed {
		return c.checkPrimary(ctx)
	}
	return nil
}

func (c *Client) checkMaintenanceStopped(ctx context.Context, next map[Resource]Object) error {
	if err := c.checkMaintenanceDatabase(ctx, next); err != nil {
		return err
	}
	return c.CheckQuiesced(ctx)
}

// ResumeMaintenance requires a freshly verified backup and stopped writers.
// On failure leave an interrupted operation and fence any resumed deployments.
func (c *Client) ResumeMaintenance(ctx context.Context, m Maintenance, path string) (result error) {
	next, order, err := m.inventory(c.target.Namespace)
	if err != nil {
		return err
	}
	if err = c.checkMaintenanceStopped(ctx, next); err != nil {
		return err
	}
	after := m.After
	after.Phase = "maintenance"
	if err = after.Record(path); err != nil {
		return err
	}
	var started []startedDeployment
	defer func() {
		if result == nil {
			return
		}
		result = errors.Join(result, c.fenceStarted(ctx, started))
	}()
	for _, r := range order {
		if r.Kind != "StatefulSet" {
			continue
		}
		if err = c.write(ctx, "apply", next[r]); err != nil {
			return err
		}
		if err = c.wait(ctx, r); err != nil {
			return err
		}
	}
	if err = c.checkMaintenanceStopped(ctx, next); err != nil {
		return err
	}
	if !m.Rollback {
		command, err := m.Target.MaintenanceCommand(m.Source, m.Baseline)
		if err != nil {
			return err
		}
		if _, err = c.oneOff(ctx, "migrate", next[Resource{"Job", "migrate"}], command...); err != nil {
			return err
		}
		if err = c.verifyStorage(ctx, next); err != nil {
			return err
		}
	}
	if err = c.checkMaintenanceStopped(ctx, next); err != nil {
		return err
	}
	checked := false
	resultRecord := map[string]string{"version": after.Version, "inventory": after.Digest, "revision": after.Revision, "backend": m.Target.Images["backend"], "frontend": m.Target.Images["frontend"]}
	verify := func() error {
		if err := c.checkMaintenanceDatabase(ctx, next); err != nil {
			return err
		}
		if !c.Ready(ctx) {
			return errors.New("API not ready after maintenance")
		}
		if err := c.applicationReady(ctx, next); err != nil {
			return err
		}
		if err := c.completeRecord(ctx, m.Desired, resultRecord); err != nil {
			return err
		}
		if fmt.Sprintf("%x", sha256.Sum256([]byte(resultRecord["migration_manifest"]))) != m.Target.MigrationSHA256 {
			return errors.New("signed migration target mismatch")
		}
		return nil
	}
	for _, r := range order {
		if r.Kind != "Deployment" {
			continue
		}
		if !checked && priority(r) >= 13 {
			if err = verify(); err != nil {
				return err
			}
			checked = true
		}
		if err = c.verifyBindings(ctx, r.Name); err != nil {
			return err
		}
		var live deployment
		if ok, e := c.get(ctx, r.Kind, r.Name, &live); e != nil || !ok || live.Metadata.UID == "" || live.Spec.Replicas != 0 {
			return errors.New("writer resumed during maintenance")
		}
		spec := next[r]["spec"].(Object)
		replicas := spec["replicas"]
		count, e := strconv.Atoi(fmt.Sprint(replicas))
		if e != nil || count < 0 {
			return errors.New("invalid deployment replica count")
		}
		spec["replicas"] = 0
		err = c.write(ctx, "apply", pinUID(next[r], live.Metadata.UID))
		spec["replicas"] = replicas
		if err != nil {
			return err
		}
		if count == 0 {
			continue
		}
		target := startedDeployment{r.Name, live.Metadata.UID}
		started = append(started, target)
		if err = c.scaleOriginal(ctx, target, strconv.Itoa(count)); err != nil {
			return err
		}
		if err = c.wait(ctx, r); err != nil {
			return err
		}
	}
	if !checked {
		if err = verify(); err != nil {
			return err
		}
	}
	if err = c.write(ctx, "apply", c.record("kaede-release", resultRecord)); err != nil {
		return err
	}
	after.Phase = ""
	return after.Record(path)
}
