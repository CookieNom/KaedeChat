package kubernetes

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/platform"
)

// Only publish normalized states. Operator messages may contain URLs or
// object store credentials. This does not establish that a restore works.
type ArchiveStatus struct {
	WAL       string     `json:"wal_archiving"`
	Base      string     `json:"base_backup"`
	Completed *time.Time `json:"last_completed,omitempty"`
}

const nightly = "kaede-pg-nightly"
const barmanPlugin = "barman-cloud.cloudnative-pg.io"

type backupSpec struct {
	Cluster             struct{ Name string }
	Method              string
	PluginConfiguration struct{ Name string }
	Suspend             bool
}

func (s backupSpec) valid() bool {
	return !s.Suspend && s.Cluster.Name == "kaede-pg" && s.Method == "plugin" && s.PluginConfiguration.Name == barmanPlugin
}

type baseBackup struct {
	Metadata struct {
		CreationTimestamp time.Time
		DeletionTimestamp *time.Time
		OwnerReferences   []struct {
			Kind, Name, UID string
			Controller      bool
		}
	}
	Spec   backupSpec
	Status struct {
		Phase          string
		StoppedAt      *time.Time
		PluginMetadata struct{ ClusterUID string }
	}
}

func (s *ArchiveStatus) backups(items []baseBackup, uid, clusterUID string, created, now time.Time) {
	s.Base = "pending"
	s.Completed = nil
	var newest time.Time
	for _, b := range items {
		if b.Metadata.DeletionTimestamp != nil || b.Metadata.CreationTimestamp.Before(created) {
			continue
		}
		owned := false
		for _, ref := range b.Metadata.OwnerReferences {
			if ref.Controller && ref.Kind == "ScheduledBackup" && ref.Name == nightly && ref.UID == uid {
				owned = true
			}
		}
		if !owned {
			continue
		}
		// A newer job from this schedule must not disappear behind an older
		// success if its cluster or backup plugin has changed.
		if !b.Spec.valid() {
			if b.Metadata.CreationTimestamp.After(newest) {
				newest = b.Metadata.CreationTimestamp
				s.Base = "unconfirmed"
			}
			continue
		}
		completed := b.Status.StoppedAt
		confirmed := clusterUID != "" && b.Status.PluginMetadata.ClusterUID == clusterUID &&
			completed != nil && !completed.Before(b.Metadata.CreationTimestamp) && !completed.After(now)
		if b.Metadata.CreationTimestamp.After(newest) {
			newest = b.Metadata.CreationTimestamp
			s.Base = "pending"
			switch b.Status.Phase {
			case "failed":
				s.Base = "failed"
			case "completed":
				s.Base = "unconfirmed"
				if confirmed {
					s.Base = "completed"
				}
			}
		}
		if b.Status.Phase == "completed" && confirmed && (s.Completed == nil || completed.After(*s.Completed)) {
			s.Completed = completed
		}
	}
	if s.Completed != nil && now.Sub(*s.Completed) > 26*time.Hour && s.Base != "failed" {
		s.Base = "overdue"
	}
}

// CNPG can report ContinuousArchiving=True even with no archive plugin.
type archiveCluster struct {
	Metadata struct {
		UID               string
		CreationTimestamp time.Time
		DeletionTimestamp *time.Time
	}
	Spec struct {
		Plugins []struct {
			Name          string
			Enabled       *bool
			IsWALArchiver bool
			Parameters    struct{ BarmanObjectName, ServerName string }
		}
	}
	Status struct {
		Conditions []struct{ Type, Status string }
	}
}

func (db archiveCluster) store() string {
	for _, p := range db.Spec.Plugins {
		if p.Name == barmanPlugin && p.IsWALArchiver && (p.Enabled == nil || *p.Enabled) &&
			(p.Parameters.ServerName == "" || p.Parameters.ServerName == "kaede-pg") {
			return p.Parameters.BarmanObjectName
		}
	}
	return ""
}

func (c *Client) DatabaseArchive(ctx context.Context, desired Object) (ArchiveStatus, error) {
	report := ArchiveStatus{WAL: "unknown", Base: "unknown"}
	var expected, db archiveCluster
	raw, err := json.Marshal(desired)
	if err != nil || json.Unmarshal(raw, &expected) != nil || expected.store() == "" {
		return report, errors.New("cannot verify configured Barman archive destination")
	}
	if err := c.verify(ctx); err != nil {
		return report, err
	}
	found, err := c.get(ctx, "clusters.postgresql.cnpg.io", "kaede-pg", &db)
	if err != nil || !found || db.Metadata.UID == "" || db.Metadata.CreationTimestamp.IsZero() || db.Metadata.DeletionTimestamp != nil {
		return report, errors.New("cannot verify CloudNativePG cluster")
	}
	if db.store() != expected.store() {
		return report, errors.New("CloudNativePG must archive WAL to the configured Barman ObjectStore")
	}
	for _, co := range db.Status.Conditions {
		if co.Type == "ContinuousArchiving" {
			switch co.Status {
			case "True":
				report.WAL = "healthy"
			case "False":
				report.WAL = "failed"
			}
		}
	}
	var schedule struct {
		Metadata struct {
			UID               string
			DeletionTimestamp *time.Time
		}
		Spec struct {
			backupSpec
			Schedule, BackupOwnerReference string
		}
		Status struct{ Error string }
	}
	found, err = c.get(ctx, "scheduledbackups.postgresql.cnpg.io", nightly, &schedule)
	if err != nil || !found || schedule.Metadata.UID == "" || schedule.Metadata.DeletionTimestamp != nil || !schedule.Spec.valid() || schedule.Status.Error != "" {
		return report, errors.New("cannot verify active CloudNativePG nightly backup schedule")
	}
	if schedule.Spec.Schedule != platform.NightlyBackupSchedule || schedule.Spec.BackupOwnerReference != "self" {
		return report, errors.New("CloudNativePG backup schedule changed. Restore the nightly 02:00 schedule and backupOwnerReference=self")
	}
	raw, err = c.run(ctx, nil, "get", "backups.postgresql.cnpg.io", "-l", "cnpg.io/scheduled-backup="+nightly, "-o", "json")
	var list struct{ Items []baseBackup }
	if err != nil || json.Unmarshal(raw, &list) != nil {
		return report, errors.New("cannot inspect scheduled CloudNativePG backups")
	}
	report.backups(list.Items, schedule.Metadata.UID, db.Metadata.UID, db.Metadata.CreationTimestamp, time.Now())
	return report, nil
}

func (s ArchiveStatus) Healthy() bool {
	return s.WAL == "healthy" && s.Completed != nil && (s.Base == "completed" || s.Base == "pending")
}

func (c *Client) waitArchive(ctx context.Context, desired Object) error {
	op, cancel := context.WithTimeout(ctx, 15*time.Minute)
	defer cancel()
	for {
		state, err := c.DatabaseArchive(op, desired)
		if err != nil {
			return err
		}
		if state.Healthy() {
			return nil
		}
		problem := fmt.Errorf("CloudNativePG WAL archiving %s, scheduled base backup %s. Verify Barman and the off-site store before retrying", state.WAL, state.Base)
		if state.WAL == "failed" || state.Base == "failed" || state.Base == "overdue" {
			return problem
		}
		select {
		case <-op.Done():
			return errors.Join(problem, op.Err())
		case <-time.After(5 * time.Second):
		}
	}
}
