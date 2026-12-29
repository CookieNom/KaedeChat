package kubernetes

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"sort"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

const backupOwner = "kaede-backup-id"

// Two spec edits can mimic a stop and restart in the generation counter.
// Pin the complete spec except the one field the backup intentionally edits.
// Pod environment values must never be copied into the local journal.
func (d *deployment) UnmarshalJSON(raw []byte) error {
	type fields deployment
	var obj struct{ Spec Object }
	if err := json.Unmarshal(raw, &obj); err != nil {
		return err
	}
	delete(obj.Spec, "replicas")
	data, err := json.Marshal(obj.Spec)
	if err != nil {
		return err
	}
	d.specDigest = sha256.Sum256(data)
	return json.Unmarshal(raw, (*fields)(d))
}

type replicaRecord struct {
	SpecDigest [32]byte
	Name, UID  string
	Generation int64
	Replicas   int
}

type backupRestart struct {
	NamespaceUID, Revision, Inventory, Owner string
	Deployments                              []replicaRecord
}

func (c *Client) checkpointBackup(ctx context.Context, path, revision, digest string, items []deployment, job Object) error {
	uid, err := c.NamespaceUID(ctx)
	if err != nil {
		return err
	}
	owner, _ := ctx.Value(leaseOwnerKey{}).(string)
	if owner == "" || digest == "" {
		return errors.New("missing backup identity")
	}
	// An unrelated recovery Job must never cause a new backup to stop
	// traffic and then leave the site fenced.
	if err := c.checkBackupHelper(ctx, ""); err != nil {
		return err
	}
	record := backupRestart{NamespaceUID: uid, Revision: revision, Inventory: digest, Owner: owner}
	for _, d := range items {
		if d.Metadata.UID == "" || d.Metadata.Generation < 1 || d.Metadata.DeletionTimestamp != "" {
			return errors.New("cannot pin backup workload identity")
		}
		record.Deployments = append(record.Deployments, replicaRecord{d.specDigest, d.Metadata.Name, d.Metadata.UID, d.Metadata.Generation, d.Spec.Replicas})
	}
	job["metadata"].(Object)["labels"] = Object{backupOwner: owner}
	raw, err := json.Marshal(record)
	if err != nil {
		return err
	}
	return config.BeginBackupRestart(path, c.Identity(), raw)
}

// Only an unchanged deployment, a single stop, or a stop followed by
// restoration to the saved count can belong to this backup.
func (r replicaRecord) matches(d deployment) bool {
	if d.specDigest != r.SpecDigest || d.Metadata.UID != r.UID || r.UID == "" || r.Generation < 1 || r.Replicas < 0 ||
		d.Metadata.DeletionTimestamp != "" || d.Metadata.Labels["app.kubernetes.io/part-of"] != "kaede" {
		return false
	}
	switch d.Metadata.Generation - r.Generation {
	case 0:
		return d.Spec.Replicas == r.Replicas
	case 1:
		return r.Replicas > 0 && d.Spec.Replicas == 0
	case 2:
		return r.Replicas > 0 && d.Spec.Replicas == r.Replicas
	}
	return false
}

func (c *Client) ResumeBackup(ctx context.Context, path string) error {
	return config.WithBackupRestart(path, c.Identity(), func(raw json.RawMessage) error {
		var record backupRestart
		if json.Unmarshal(raw, &record) != nil || record.Owner == "" || record.Revision == "" || record.Inventory == "" {
			return errors.New("invalid backup restart record")
		}
		return c.WithLease(ctx, func(held context.Context) error {
			ns, err := c.NamespaceUID(held)
			if err != nil || ns != record.NamespaceUID {
				return errors.New("backup namespace changed")
			}
			release, err := c.Release(held)
			if err != nil || release["revision"] != record.Revision || release["inventory"] != record.Inventory {
				return errors.New("backup release changed")
			}
			data, err := c.run(held, nil, "get", "deployments", "-o", "json")
			var list struct{ Items []deployment }
			if err != nil || json.Unmarshal(data, &list) != nil || len(list.Items) != len(record.Deployments) {
				return errors.New("cannot verify deployment set before restart")
			}
			remaining := map[string]deployment{}
			for _, d := range list.Items {
				remaining[d.Metadata.Name] = d
			}
			api := false
			for _, r := range record.Deployments {
				if !r.matches(remaining[r.Name]) {
					return fmt.Errorf("deployment %s changed since backup, keep traffic closed", r.Name)
				}
				delete(remaining, r.Name)
				if r.Name == "api" && r.Replicas > 0 {
					api = true
				}
			}
			if !api || len(remaining) > 0 {
				return errors.New("missing original API or unexpected deployments")
			}
			if err := c.checkBackupHelper(held, record.Owner); err != nil {
				return err
			}
			sort.Slice(record.Deployments, func(i, j int) bool {
				return priority(Resource{"Deployment", record.Deployments[i].Name}) < priority(Resource{"Deployment", record.Deployments[j].Name})
			})
			for _, r := range record.Deployments {
				if r.Replicas == 0 {
					continue
				}
				var original deployment
				original.Metadata.Name, original.Metadata.UID, original.Metadata.Generation = r.Name, r.UID, r.Generation
				original.Spec.Replicas = r.Replicas
				original.specDigest = r.SpecDigest
				live, err := c.observedScale(held, original)
				if err != nil || !r.matches(live) {
					return fmt.Errorf("cannot confirm deployment %s during restart", r.Name)
				}
				if live.Spec.Replicas == 0 {
					err = c.resumeWriter(held, original, live.Metadata.ResourceVersion)
				} else {
					err = c.wait(held, Resource{"Deployment", r.Name})
				}
				if err != nil {
					return fmt.Errorf("resume %s: %w", r.Name, err)
				}
			}
			return nil
		})
	})
}

// An empty owner is a read-only preflight. On explicit resume, remove
// only a helper created under the saved backup lease.
func (c *Client) checkBackupHelper(ctx context.Context, owner string) error {
	var job struct {
		Metadata struct{ Labels map[string]string }
	}
	found, err := c.get(ctx, "job", recoveryJob, &job)
	if err != nil {
		return err
	}
	if found {
		if owner == "" || job.Metadata.Labels[backupOwner] != owner {
			return errors.New("recovery helper belongs to another operation")
		}
		if err := c.change(ctx, "delete", "job", recoveryJob, "--wait=true", "--cascade=foreground", "--timeout=20s"); err != nil {
			return err
		}
	}
	data, err := c.run(ctx, nil, "get", "pods", "-l", "kaede-recovery=true", "-o", "json")
	var pods struct{ Items []json.RawMessage }
	if err != nil || json.Unmarshal(data, &pods) != nil || pods.Items == nil || len(pods.Items) > 0 {
		return errors.New("cannot confirm recovery pods have stopped")
	}
	return nil
}
