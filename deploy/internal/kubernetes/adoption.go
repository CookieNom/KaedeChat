package kubernetes

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
)

const identityCheck = `
import asyncio
from pathlib import Path
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import select, text
from app.bootstrap import verify_stored_identity
from app.db.models import Instance
from app.core.settings import get_settings
from app.db.session import create_engine_and_sessionmaker
async def verify():
    settings = get_settings()
    engine,factory=create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with factory() as session:
            row=(await session.scalars(select(Instance).where(Instance.is_self.is_(True)))).one()
            if row.domain != settings.domain:
                raise ValueError("domain mismatch")
            await verify_stored_identity(session,settings,row)
            heads=set(ScriptDirectory.from_config(Config("alembic.ini")).get_heads())
            if not heads or heads!=set(await session.scalars(text("select version_num from alembic_version"))):
                raise ValueError("schema mismatch")
    finally:
        await engine.dispose()
asyncio.run(verify())
`

type Baseline struct {
	Bindings map[string]string `json:"bindings"`
	Images   map[string]string `json:"images"`
}

// Adoption checks are read-only apart from the API server's non-persisting
// dry-run. Never infer a baseline just from the files in a checkout.
func (c *Client) InspectLegacy(ctx context.Context, items []Object, release map[string]string) (Baseline, error) {
	var b Baseline
	if err := c.verify(ctx); err != nil {
		return b, err
	}
	computed := map[string]string{}
	if err := c.completeRecord(ctx, items, computed); err != nil {
		return b, err
	}
	for _, k := range []string{"infrastructure", "schema", "migration_manifest"} {
		if computed[k] != release[k] {
			return b, fmt.Errorf("legacy %s differs from the running release", k)
		}
	}
	if _, err := c.run(ctx, nil, "exec", "deployment/api", "--", "python", "-c", identityCheck); err != nil {
		return b, errors.New("stored identity or database revision does not match running release")
	}
	changes, err := c.Preview(ctx, items, items)
	if err != nil {
		return b, err
	}
	if len(changes) > 0 {
		return b, fmt.Errorf("adoption would change %s/%s, reconcile drift first", changes[0].Kind, changes[0].Name)
	}
	b.Bindings = map[string]string{}
	b.Images = map[string]string{}
	expected := map[string]string{}
	for _, item := range items {
		kind := item["kind"].(string)
		name := item["metadata"].(Object)["name"].(string)
		switch kind {
		case "PersistentVolumeClaim":
			var live struct {
				Metadata struct{ UID string }
				Spec     struct{ VolumeName string }
				Status   struct{ Phase string }
			}
			if ok, e := c.get(ctx, kind, name, &live); e != nil || !ok || live.Status.Phase != "Bound" || live.Spec.VolumeName == "" || live.Metadata.UID == "" {
				return b, fmt.Errorf("unbound claim %s", name)
			}
			b.Bindings[name] = live.Metadata.UID + "/" + live.Spec.VolumeName
		case "Deployment", "StatefulSet":
			var live struct {
				Metadata struct{ Generation int64 }
				Spec     struct{ Replicas int }
				Status   struct {
					ReadyReplicas, UpdatedReplicas int
					ObservedGeneration             int64
				}
			}
			if ok, e := c.get(ctx, kind, name, &live); e != nil || !ok || live.Spec.Replicas == 0 || live.Status.ObservedGeneration < live.Metadata.Generation || live.Status.ReadyReplicas != live.Spec.Replicas || live.Status.UpdatedReplicas != live.Spec.Replicas {
				return b, fmt.Errorf("workload %s is not current and ready", name)
			}
			spec := item["spec"].(Object)["template"].(Object)["spec"].(Object)
			for _, ctr := range spec["containers"].([]Object) {
				expected[name+"/"+ctr["name"].(string)] = ctr["image"].(string)
			}
		}
	}
	raw, err := c.run(ctx, nil, "get", "pods", "-l", "app.kubernetes.io/part-of=kaede", "-o", "json")
	var pods struct {
		Items []struct {
			Metadata struct{ Labels map[string]string }
			Status   struct {
				Phase             string
				ContainerStatuses []struct {
					Name, ImageID string
					Ready         bool
				}
			}
			Spec struct {
				Containers []struct{ Name, Image string }
			}
		}
	}
	if err != nil || json.Unmarshal(raw, &pods) != nil {
		return b, errors.New("cannot check running image identities")
	}
	for _, pod := range pods.Items {
		if pod.Status.Phase != "Running" {
			continue
		}
		app := pod.Metadata.Labels["app"]
		for _, ctr := range pod.Spec.Containers {
			key := app + "/" + ctr.Name
			if expected[key] != ctr.Image {
				return b, fmt.Errorf("unexpected running image in %s", app)
			}
		}
		for _, status := range pod.Status.ContainerStatuses {
			key := app + "/" + status.Name
			if !status.Ready || status.ImageID == "" || b.Images[key] != "" && b.Images[key] != status.ImageID {
				return b, fmt.Errorf("inconsistent image for %s", key)
			}
			b.Images[key] = status.ImageID
		}
	}
	for key := range expected {
		if b.Images[key] == "" {
			return b, fmt.Errorf("missing running container %s", key)
		}
	}
	return b, nil
}

// SignLegacy changes the application images only. The caller owns the lease,
// a just-completed recovery set, and exclusive writer shutdown until return.
func (c *Client) SignLegacy(ctx context.Context, items []Object, record map[string]string) error {
	if err := c.CheckQuiesced(ctx); err != nil {
		return err
	}
	desired, err := index(c.target.Namespace, items)
	if err != nil {
		return err
	}
	api := desired[Resource{"Deployment", "api"}]
	if api == nil {
		return errors.New("missing signed API specification")
	}
	// The identity probe executes in the new signed image and never invokes
	// bootstrap or migrations. Abort before touching any Deployment on error.
	spec := api["spec"].(Object)["template"].(Object)["spec"].(Object)
	ctr := spec["containers"].([]Object)[0]
	checks := Object{
		"name": "identity", "image": record["backend"], "command": []string{"python", "-c", schemaReport + identityCheck},
		"envFrom": ctr["envFrom"], "volumeMounts": ctr["volumeMounts"], "securityContext": ctr["securityContext"],
	}
	jobName := "kaede-check-" + record["inventory"][:16]
	job := Object{"apiVersion": "batch/v1", "kind": "Job", "metadata": Object{"namespace": c.target.Namespace, "name": jobName}, "spec": Object{
		"activeDeadlineSeconds": 180, "backoffLimit": 0, "template": Object{"metadata": Object{"labels": Object{"app": "api", "kaede-recovery": "true"}}, "spec": Object{
			"restartPolicy": "Never", "automountServiceAccountToken": false, "enableServiceLinks": false, "containers": []Object{checks},
			"imagePullSecrets": spec["imagePullSecrets"], "securityContext": spec["securityContext"], "volumes": spec["volumes"],
		}},
	}}
	if err = c.write(ctx, "create", job); err != nil {
		return err
	}
	defer c.change(context.WithoutCancel(ctx), "delete", "job", jobName, "--wait=false")
	if err = c.wait(ctx, Resource{"Job", jobName}); err != nil {
		return err
	}
	output, err := c.run(ctx, nil, "logs", "job/"+jobName)
	var verified map[string]string
	if err != nil || json.Unmarshal(output, &verified) != nil || verified["migration_manifest"] != record["migration_manifest"] || verified["schema"] != record["schema"] {
		return errors.New("signed backend does not reproduce the stored migration baseline")
	}
	if err = c.CheckQuiesced(ctx); err != nil {
		return err
	}
	for r, obj := range desired {
		if r.Kind != "Deployment" || r.disruptive() {
			continue
		}
		containers := obj["spec"].(Object)["template"].(Object)["spec"].(Object)["containers"].([]Object)
		if len(containers) != 1 {
			return errors.New("unsupported multi-container legacy workload")
		}
		image := containers[0]["image"].(string)
		if image != record["backend"] && image != record["frontend"] {
			continue
		}
		var live deployment
		if ok, e := c.get(ctx, r.Kind, r.Name, &live); e != nil || !ok || live.Spec.Replicas != 0 {
			return errors.New("writer resumed during signed upgrade")
		}
		// Keep the shape, legacy Secret references and field manager. Reapplying
		// with zero replicas also prevents image changes from starting live work.
		copySpec := obj["spec"].(Object)
		replicas := copySpec["replicas"]
		copySpec["replicas"] = 0
		err = c.write(ctx, "apply", obj)
		copySpec["replicas"] = replicas
		if err != nil {
			return err
		}
	}
	if err = c.CheckQuiesced(ctx); err != nil {
		return err
	}
	return c.write(ctx, "apply", c.record("kaede-release", record))
}
