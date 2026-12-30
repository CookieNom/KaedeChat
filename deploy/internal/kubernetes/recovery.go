package kubernetes

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"os/exec"
	"slices"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/backupstream"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

const recoveryJob = "kaede-recovery"

// RecoveryExec avoids the buffered 30s management RPC path for large streams.
// The pod and container are fixed and the archive never supplies commands.
func (c *Client) RecoveryExec(ctx context.Context, database bool, in io.Reader, out io.Writer, args ...string) error {
	if err := c.verify(ctx); err != nil {
		return err
	}
	t := c.target
	base := []string{"--kubeconfig=" + t.Kubeconfig, "--context=" + t.Context, "--namespace=" + t.Namespace, "exec"}
	if in != nil {
		base = append(base, "-i")
	}
	target, container := "job/"+recoveryJob, "recovery"
	if database {
		target, container = "postgres-0", "postgres"
		if primary := c.capturePrimary; primary != nil {
			if in != nil || len(args) < 3 || args[0] != "pg_dump" || args[1] != "-U" || args[2] != "kaede" {
				return errors.New("managed recovery target permits logical capture only")
			}
			if err := c.checkPrimary(ctx); err != nil {
				return err
			}
			target = primary.Name
			args = slices.Clone(args)
			args[2] = "postgres"
		}
	}
	base = append(base, target, "-c", container, "--")
	run := func(output io.Writer) error {
		cmd := exec.CommandContext(ctx, "kubectl", append(base, args...)...)
		cmd.Stdin = in
		cmd.Stdout = output
		if err := cmd.Run(); err != nil {
			return errors.New("Kubernetes recovery stream failed")
		}
		return nil
	}
	if database && len(args) > 0 && args[0] == "pg_dump" {
		args = backupstream.Dump(args)
		if err := backupstream.Receive(out, run); err != nil {
			return err
		}
	} else if err := run(out); err != nil {
		return err
	}
	if database && c.capturePrimary != nil {
		return c.checkPrimary(ctx)
	}
	return nil
}
func (c *Client) change(ctx context.Context, args ...string) error {
	if err := c.verify(ctx); err != nil {
		return err
	}
	_, err := c.run(ctx, nil, args...)
	return err
}

type deployment struct {
	specDigest [32]byte
	Metadata   struct {
		Name                                    string
		UID, ResourceVersion, DeletionTimestamp string
		Generation                              int64
		Labels                                  map[string]string
	}
	Spec struct {
		Replicas int
		Template struct {
			Spec struct {
				Containers []struct {
					Name, Image string
					Env         []Object
					EnvFrom     []Object
				}
				Volumes []struct {
					Name   string
					Secret struct{ SecretName string }
				}
				ImagePullSecrets []Object
			}
		}
	}
}

func recoveryTemplate(ns string, d deployment, readOnly, externalBroker bool) (Object, string, error) {
	spec := d.Spec.Template.Spec
	if len(spec.Containers) != 1 || spec.Containers[0].Name != "api" {
		return nil, "", errors.New("unexpected API container")
	}
	container := spec.Containers[0]
	secret := ""
	for _, v := range spec.Volumes {
		if v.Name == "credentials" {
			secret = v.Secret.SecretName
		}
	}
	if secret == "" && readOnly && len(container.EnvFrom) == 1 {
		ref, _ := container.EnvFrom[0]["secretRef"].(Object)
		secret, _ = ref["name"].(string)
	}
	if secret == "" {
		return nil, "", errors.New("API credential volume unavailable")
	}
	volumes := []Object{
		{"name": "credentials", "secret": Object{"secretName": secret, "defaultMode": 0400}},
		{"name": "tmp", "emptyDir": Object{}},
	}
	mounts := []Object{
		{"name": "credentials", "mountPath": "/run/secrets", "readOnly": true},
		{"name": "tmp", "mountPath": "/tmp"},
	}
	caps := Object{"drop": []string{"ALL"}}
	if !externalBroker {
		volumes = append(volumes, Object{"name": "broker", "persistentVolumeClaim": Object{"claimName": "dragonfly-data", "readOnly": readOnly}})
		mounts = append(mounts, Object{"name": "broker", "mountPath": "/broker", "readOnly": readOnly})
		caps["add"] = []string{"DAC_OVERRIDE"}
	}
	pod := Object{
		"restartPolicy": "Never", "terminationGracePeriodSeconds": 2, "enableServiceLinks": false, "automountServiceAccountToken": false,
		"volumes": volumes,
		"containers": []Object{{
			"name": "recovery", "image": container.Image, "imagePullPolicy": "IfNotPresent", "command": []string{"python", "-c", "import time; time.sleep(86400)"},
			"env": container.Env, "envFrom": container.EnvFrom,
			"securityContext": Object{"allowPrivilegeEscalation": false, "readOnlyRootFilesystem": true, "runAsUser": 0, "capabilities": caps},
			"volumeMounts":    mounts,
		}},
	}
	if len(spec.ImagePullSecrets) > 0 {
		pod["imagePullSecrets"] = spec.ImagePullSecrets
	}
	if readOnly && !externalBroker {
		pod["affinity"] = Object{"podAffinity": Object{"requiredDuringSchedulingIgnoredDuringExecution": []Object{{"labelSelector": Object{"matchLabels": Object{"app": "dragonfly"}}, "topologyKey": "kubernetes.io/hostname"}}}}
	}
	return Object{"apiVersion": "batch/v1", "kind": "Job", "metadata": Object{"name": recoveryJob, "namespace": ns}, "spec": Object{"backoffLimit": 0, "activeDeadlineSeconds": 86400, "template": Object{"metadata": Object{"labels": Object{"app": "api", "kaede-recovery": "true"}}, "spec": pod}}}, secret, nil
}
func (c *Client) withHelper(ctx context.Context, job Object, work func(context.Context) error) (err error) {
	if err = c.write(ctx, "create", job); err != nil {
		return err
	}
	defer func() {
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
		defer cancel()
		err = errors.Join(err, c.change(cleanup, "delete", "job", recoveryJob, "--wait=true", "--cascade=foreground", "--timeout=20s"))
	}()
	wait, cancel := context.WithTimeout(ctx, 4*time.Minute)
	defer cancel()
	for {
		var live struct{ Status struct{ Ready, Failed int } }
		if ok, e := c.get(wait, "job", recoveryJob, &live); e != nil || !ok || live.Status.Failed != 0 {
			return errors.New("recovery job unavailable")
		}
		if live.Status.Ready == 1 {
			break
		}
		select {
		case <-wait.Done():
			return errors.New("recovery job readiness timeout")
		case <-time.After(time.Second):
		}
	}
	return work(ctx)
}

func (c *Client) CheckQuiesced(ctx context.Context) error {
	data, err := c.run(ctx, nil, "get", "pods", "-o", "json")
	var pods struct {
		Items []struct {
			Metadata struct {
				Name, UID string
				Labels    map[string]string
			}
			Status struct{ Phase string }
		}
	}
	if err != nil || json.Unmarshal(data, &pods) != nil {
		return errors.New("cannot verify stopped writers")
	}
	for _, pod := range pods.Items {
		if pod.Status.Phase == "Succeeded" || pod.Status.Phase == "Failed" || pod.Metadata.Labels["kaede-recovery"] == "true" {
			continue
		}
		if c.capturePrimary.owns(pod.Metadata.Name, pod.Metadata.UID) {
			continue
		}
		if !slices.Contains([]string{"postgres", "dragonfly", "garage", "meilisearch", "clamav", "prometheus", "grafana", "loki"}, pod.Metadata.Labels["app"]) {
			return errors.New("writers have not stopped")
		}
	}
	if c.capturePrimary != nil {
		return c.checkPrimary(ctx)
	}
	return nil
}

// A lost kubectl response does not establish whether the scale was applied.
// Reconcile only the same Deployment under the still-held recovery lease.
func (c *Client) observedScale(ctx context.Context, original deployment) (deployment, error) {
	var live deployment
	name := original.Metadata.Name
	if err := c.verify(ctx); err != nil {
		return live, err
	}
	ok, err := c.get(ctx, "deployment", name, &live)
	if err != nil || !ok || original.Metadata.UID == "" || live.Metadata.UID != original.Metadata.UID ||
		original.Metadata.Generation < 1 || live.Metadata.ResourceVersion == "" || live.specDigest != original.specDigest || live.Metadata.DeletionTimestamp != "" {
		return live, fmt.Errorf("cannot confirm deployment %s after interrupted scale, check stopped workloads before resuming", name)
	}
	return live, nil
}

func (c *Client) resumeWriter(ctx context.Context, d deployment, version string) error {
	// Even a successful stop can be followed by a replacement or an edit
	// while the archive is streaming. Never scale by name alone.
	if version == "" {
		live, err := c.observedScale(ctx, d)
		if err != nil {
			return err
		}
		if live.Spec.Replicas != 0 || live.Metadata.Generation != d.Metadata.Generation+1 {
			return errors.New("stopped deployment changed during backup")
		}
		version = live.Metadata.ResourceVersion
	}
	for attempt := 0; ; attempt++ {
		args := []string{"scale", "deployment/" + d.Metadata.Name, "--current-replicas=0", "--replicas=" + strconv.Itoa(d.Spec.Replicas), "--resource-version=" + version}
		err := c.change(ctx, args...)
		if err == nil {
			break
		}
		live, check := c.observedScale(ctx, d)
		if check != nil {
			return errors.Join(err, check)
		}
		if live.Spec.Replicas == d.Spec.Replicas && live.Metadata.Generation == d.Metadata.Generation+2 {
			break
		}
		// A controller status update can invalidate the resource version.
		// Retry only while the same stopped spec is still in place.
		if version == live.Metadata.ResourceVersion || attempt >= 2 ||
			live.Spec.Replicas != 0 || live.Metadata.Generation != d.Metadata.Generation+1 {
			return err
		}
		version = live.Metadata.ResourceVersion
	}
	return c.wait(ctx, Resource{"Deployment", d.Metadata.Name})
}

func (c *Client) WithStoppedWriters(ctx context.Context, installation, revision, digest string, secrets map[string]string, stay bool, prepare, work, handoff func(context.Context) error) error {
	// Maintenance and adopted image switches can recover from a failed capture.
	// Never restart the prior release once the image switch may have begun.
	ordinary := !stay && handoff == nil && prepare == nil
	recoverCapture := ordinary || handoff != nil
	leaseCtx := ctx
	if recoverCapture {
		if err := ctx.Err(); err != nil {
			return err
		}
		leaseCtx = context.WithoutCancel(ctx)
	}
	return c.WithLease(leaseCtx, func(held context.Context) (result error) {
		op, cancelWork := context.WithCancel(held)
		defer cancelWork()
		stop := context.AfterFunc(ctx, cancelWork)
		defer stop()
		release, err := c.Release(op)
		if err != nil || release["revision"] != revision || release["inventory"] != digest || revision == "" {
			return errors.New("cluster release differs from deployed snapshot")
		}
		// Check every capture path before stopping traffic, including moves
		// and maintenance captures which do not create a backup journal.
		if err := c.checkBackupHelper(op, ""); err != nil {
			return err
		}
		if prepare != nil {
			if err = prepare(op); err != nil {
				return err
			}
		}
		data, err := c.run(op, nil, "get", "deployments", "-o", "json")
		var list struct{ Items []deployment }
		if err != nil || json.Unmarshal(data, &list) != nil {
			return errors.New("cannot enumerate writers")
		}
		var api deployment
		managed := false
		var writers []deployment
		for _, d := range list.Items {
			if d.Metadata.Labels["app.kubernetes.io/part-of"] != "kaede" {
				return errors.New("recovery needs a dedicated namespace")
			}
			if d.Metadata.Name == "cnpg-capacity" {
				managed = true
			}
			if d.Metadata.Name == "api" {
				api = d
			}
			if d.Spec.Replicas > 0 {
				if d.Metadata.ResourceVersion == "" || d.Metadata.UID == "" || d.Metadata.Generation < 1 || d.Metadata.DeletionTimestamp != "" {
					return errors.New("cannot pin active deployment for backup")
				}
				writers = append(writers, d)
			}
		}
		if managed != (c.capturePrimary != nil) {
			return errors.New("database topology differs from installed capacity reporter")
		}
		if recoverCapture && api.Spec.Replicas == 0 {
			return errors.New("API already stopped, recover the installation before retrying or explicitly use --stay-stopped")
		}
		job, secret, err := recoveryTemplate(c.target.Namespace, api, true, c.capturePrimary.ha())
		if err != nil || api.Spec.Template.Spec.Containers[0].Image != release["backend"] {
			return errors.New("unexpected live API deployment")
		}
		var live struct{ Data map[string]string }
		if ok, err := c.get(op, "secret", secret, &live); err != nil || !ok || len(live.Data) == 0 {
			return errors.New("cannot inspect mounted credentials")
		}
		for ref, raw := range live.Data {
			if raw != base64.StdEncoding.EncodeToString([]byte(secrets[ref])) {
				return errors.New("mounted credentials differ from saved revision")
			}
		}
		if c.capturePrimary != nil {
			if (prepare != nil || handoff != nil) && !(stay && prepare != nil && handoff != nil) {
				return errors.New("managed database requires a stopped maintenance transition")
			}
			if err = c.checkPrimary(op); err != nil {
				return err
			}
		}
		sort.Slice(writers, func(i, j int) bool {
			return priority(Resource{"Deployment", writers[i].Metadata.Name}) > priority(Resource{"Deployment", writers[j].Metadata.Name})
		})
		journal := ordinary && installation != ""
		if journal {
			if err := c.checkpointBackup(held, installation, revision, digest, list.Items, job); err != nil {
				return err
			}
		}
		var stopped []deployment
		var uncertain *deployment
		defer func() {
			if (len(stopped) == 0 && uncertain == nil) || (result == nil && stay) || (result != nil && !recoverCapture) {
				return
			}
			// The helper uses the API label. Never start services while its
			// deletion is outstanding or the lease is no longer valid.
			if held.Err() != nil {
				result = errors.Join(result, errors.New("deployment lease lost before restart"))
				return
			}
			if err := c.checkBackupHelper(held, ""); err != nil {
				result = errors.Join(result, err)
				return
			}
			var version string
			if uncertain != nil {
				live, err := c.observedScale(held, *uncertain)
				if err != nil {
					result = errors.Join(result, err)
					return
				}
				switch {
				case live.Spec.Replicas == 0 && live.Metadata.Generation == uncertain.Metadata.Generation+1:
					stopped = append(stopped, *uncertain)
					version = live.Metadata.ResourceVersion
				case live.Spec.Replicas == uncertain.Spec.Replicas && live.Metadata.Generation == uncertain.Metadata.Generation:
					// The failed stop did not change the workload.
				default:
					result = errors.Join(result, fmt.Errorf("deployment %s changed during stop, inspect stopped workloads", uncertain.Metadata.Name))
					return
				}
			}
			for i := len(stopped) - 1; i >= 0; i-- {
				d := stopped[i]
				if err := c.resumeWriter(held, d, version); err != nil {
					result = errors.Join(result, fmt.Errorf("resume %s: %w", d.Metadata.Name, err))
					return
				}
				version = ""
			}
			if journal {
				result = errors.Join(result, config.FinishBackupRestart(installation))
			}
		}()
		for _, d := range writers {
			if err := c.change(op, "scale", "deployment/"+d.Metadata.Name, "--current-replicas="+strconv.Itoa(d.Spec.Replicas), "--replicas=0", "--resource-version="+d.Metadata.ResourceVersion); err != nil {
				uncertain = &d
				return err
			}
			stopped = append(stopped, d)
		}
		wait, cancel := context.WithTimeout(op, 5*time.Minute)
		defer cancel()
		for c.CheckQuiesced(wait) != nil {
			select {
			case <-wait.Done():
				return errors.New("not all writers stopped")
			case <-time.After(2 * time.Second):
			}
		}
		if err = c.withHelper(op, job, work); err != nil {
			return err
		}
		if stay || handoff != nil {
			if err := c.checkBackupHelper(op, ""); err != nil {
				return err
			}
		}
		if handoff != nil {
			if err := op.Err(); err != nil {
				return err
			}
			recoverCapture = false
			return handoff(op)
		}
		return nil
	})
}

func pinUID(obj Object, uid string) Object {
	pinned := maps.Clone(obj)
	pinned["metadata"] = maps.Clone(obj["metadata"].(Object))
	pinned["metadata"].(Object)["uid"] = uid
	return pinned
}

// createRestored preserves create-only semantics even if another resource
// appears after the preview. For mutable workloads, kubectl migrates the
// saved create configuration to server-side apply on the first apply.
// Without that migration, the Update manager conflicts on future upgrades
// even if both operations use the same manager name. Never annotate Secrets.
// Return the created UID even on subsequent failures so cleanup can target it.
func (c *Client) createRestored(ctx context.Context, obj Object) (string, error) {
	kind, _ := obj["kind"].(string)
	meta, _ := obj["metadata"].(Object)
	name, _ := meta["name"].(string)
	if kind != "Deployment" && kind != "StatefulSet" && !(kind == "ConfigMap" && name == "kaede-release") {
		err := c.write(ctx, "create", obj)
		return "", err
	}
	if err := c.verify(ctx); err != nil {
		return "", err
	}
	initial := obj
	if kind == "Deployment" {
		// If the create response is lost we cannot identify or fence the
		// new workload. Start writers only on the UID-pinned apply below.
		spec, ok := obj["spec"].(Object)
		if !ok {
			return "", errors.New("missing recovery deployment spec")
		}
		staged := maps.Clone(spec)
		staged["replicas"] = 0
		initial = maps.Clone(obj)
		initial["spec"] = staged
	}
	raw, err := json.Marshal(initial)
	if err != nil {
		return "", err
	}
	result, err := c.run(ctx, raw, "create", "--field-manager=kaede", "--save-config", "-f", "-", "-o", "jsonpath={.metadata.uid}")
	if err != nil {
		return "", fmt.Errorf("create restored %s/%s: %w", kind, name, err)
	}
	uid := string(result)
	if uid == "" {
		return "", errors.New("cannot identify created recovery object")
	}
	pinned := pinUID(initial, uid)
	if err := c.write(ctx, "apply", pinned); err != nil {
		return uid, err
	}
	// Older clients can return success while retaining the conflicting owner.
	fields, err := c.run(ctx, nil, "get", kind, name, "--show-managed-fields", "-o", "json")
	var live struct {
		Metadata struct {
			UID           string
			ManagedFields []struct{ Manager, Operation, Subresource string }
		}
	}
	if err != nil || json.Unmarshal(fields, &live) != nil || live.Metadata.UID != uid {
		return uid, errors.New("cannot verify recovered field ownership")
	}
	applied := false
	for _, entry := range live.Metadata.ManagedFields {
		if entry.Manager != "kaede" || entry.Subresource != "" {
			continue
		}
		if entry.Operation != "Apply" {
			return uid, fmt.Errorf("kubectl did not migrate %s/%s ownership", kind, name)
		}
		applied = true
	}
	if !applied {
		return uid, fmt.Errorf("missing field ownership on %s/%s", kind, name)
	}
	// The first apply must match the saved configuration to transfer
	// ownership. Only the verified manager may change the replica count.
	if kind == "Deployment" {
		pinned["spec"] = obj["spec"]
		return uid, c.write(ctx, "apply", pinned)
	}
	return uid, nil
}

func (c *Client) NewRecoveryNamespace(ctx context.Context, items []Object, load func(context.Context, func() error) error) error {
	objects, err := index(c.target.Namespace, items)
	if err != nil {
		return err
	}
	ns := Resource{"Namespace", c.target.Namespace}
	if objects[ns] == nil {
		return errors.New("missing recovery namespace")
	}
	var api deployment
	raw, err := json.Marshal(objects[Resource{"Deployment", "api"}])
	if err != nil || json.Unmarshal(raw, &api) != nil {
		return errors.New("missing recovery template")
	}
	job, _, err := recoveryTemplate(ns.Name, api, false, false)
	if err != nil {
		return err
	}
	// Create, never apply. An existing namespace is never a restore target.
	if err = c.write(ctx, "create", objects[ns]); err != nil {
		return err
	}
	return c.WithLease(ctx, func(op context.Context) error {
		policy := recoveryPolicy(ns.Name)
		if err := c.write(op, "create", policy); err != nil {
			return err
		}
		if err := c.checkRecoveryIsolation(op); err != nil {
			return err
		}
		for r, obj := range objects {
			if !recoveryInput(r) {
				continue
			}
			if r.Kind == "Service" && obj["spec"].(Object)["type"] != nil {
				return errors.New("refusing exposed recovery service")
			}
			if err = c.write(op, "create", obj); err != nil {
				return err
			}
		}
		start := func(kind, name string) error {
			r := Resource{kind, name}
			if objects[r] == nil {
				return fmt.Errorf("missing %s", name)
			}
			if _, err := c.createRestored(op, objects[r]); err != nil {
				return err
			}
			return c.wait(op, r)
		}
		if err = start("StatefulSet", "postgres"); err != nil {
			return err
		}
		if err = start("StatefulSet", "garage"); err != nil {
			return err
		}
		if err = start("Job", "storage-init"); err != nil {
			return err
		}
		return c.withHelper(op, job, func(helper context.Context) error {
			if err := c.checkRecoveryIsolation(helper); err != nil {
				return err
			}
			if err := load(helper, func() error { return start("StatefulSet", "dragonfly") }); err != nil {
				return err
			}
			return c.checkRecoveryIsolation(helper)
		})
	})
}
func recoveryConfig(name string) bool {
	for _, prefix := range []string{"postgres-", "dragonfly-", "garage-", "capacity-postgres-", "capacity-garage-", "api-credentials-", "storage-init-credentials-"} {
		if strings.HasPrefix(name, prefix) {
			return true
		}
	}
	return false
}

func (c *Client) RequireNewNamespace(ctx context.Context) error {
	if err := c.verify(ctx); err != nil {
		return err
	}
	var current Object
	if found, e := c.get(ctx, "namespace", c.target.Namespace, &current); e != nil || found {
		return errors.New("restore needs a confirmed absent Kubernetes namespace")
	}
	return nil
}

func recoveryPolicy(namespace string) Object {
	return Object{"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy", "metadata": Object{"name": "recovery-only", "namespace": namespace}, "spec": Object{
		"podSelector": Object{}, "policyTypes": []string{"Ingress", "Egress"},
		"ingress": []Object{{"from": []Object{{"podSelector": Object{}}}}},
		"egress":  []Object{{"to": []Object{{"podSelector": Object{}}}}, {"to": []Object{{"namespaceSelector": Object{"matchLabels": Object{"kubernetes.io/metadata.name": "kube-system"}}, "podSelector": Object{"matchLabels": Object{"k8s-app": "kube-dns"}}}}, "ports": []Object{{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}}}},
	}}

}
func recoveryInput(r Resource) bool {
	switch r.Kind {
	case "Secret", "ConfigMap":
		return recoveryConfig(r.Name)
	case "Service":
		return slices.Contains([]string{"postgres", "dragonfly", "garage"}, r.Name)
	case "PersistentVolumeClaim":
		return slices.Contains([]string{"postgres-data", "dragonfly-data", "garage-data", "garage-meta"}, r.Name)
	}
	return false
}
