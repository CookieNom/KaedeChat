package kubernetes

import (
	"context"
	"encoding/json"
	"os"
	"strings"
	"testing"
	"time"
)

func TestDisposableArchiveStatus(t *testing.T) {
	name := os.Getenv("KAEDE_TEST_ARCHIVE_CLUSTER")
	if !strings.HasPrefix(name, "kaede-barman-") {
		t.Skip("requires the disposable Barman recovery drill")
	}
	ctx := context.Background()
	c, err := Connect(ctx, Target{Kubeconfig: os.Getenv("KUBECONFIG"), Context: "k3d-" + name, Namespace: "chat", ClusterUID: os.Getenv("KAEDE_TEST_ARCHIVE_UID")})
	if err != nil {
		t.Fatal(err)
	}
	desired := Object{"spec": Object{"plugins": []Object{{
		"name": barmanPlugin, "isWALArchiver": true, "parameters": Object{"barmanObjectName": "offsite"},
	}}}}
	report, err := c.DatabaseArchive(ctx, desired)
	if err != nil || !report.Healthy() {
		t.Fatalf("scheduled backup was not recognized: %+v, %v", report, err)
	}
}

func TestScheduledBackupEvidence(t *testing.T) {
	now := time.Date(2026, 12, 28, 4, 0, 0, 0, time.UTC)
	const valid = `{"metadata":{"creationTimestamp":"2026-12-28T02:00:00Z","ownerReferences":[{"controller":true,"kind":"ScheduledBackup","name":"kaede-pg-nightly","uid":"current"}]},"spec":{"cluster":{"name":"kaede-pg"},"method":"plugin","pluginConfiguration":{"name":"barman-cloud.cloudnative-pg.io"}},"status":{"phase":"completed","pluginMetadata":{"clusterUID":"db-uid"},"stoppedAt":"2026-12-28T02:10:00Z"}}`
	decode := func(raw string) baseBackup {
		var b baseBackup
		if err := json.Unmarshal([]byte(raw), &b); err != nil {
			t.Fatal(err)
		}
		return b
	}
	backup := decode(valid)
	at := func(offset time.Duration, phase string) baseBackup {
		b := backup
		b.Metadata.CreationTimestamp = backup.Metadata.CreationTimestamp.Add(offset)
		b.Status.Phase = phase
		b.Status.StoppedAt = nil
		return b
	}
	failed := at(time.Hour, "failed")
	retry := at(90*time.Minute, "running")
	recovered := at(90*time.Minute, "completed")
	recovered.Status.StoppedAt = &now
	for _, tc := range []struct {
		name  string
		items []baseBackup
		wal   string
		age   time.Duration
		want  bool
	}{
		{"active", []baseBackup{backup}, "healthy", 0, true},
		{"previous schedule", []baseBackup{decode(strings.Replace(valid, "current", "previous", 1))}, "healthy", 0, false},
		{"previous database", []baseBackup{decode(strings.Replace(valid, "db-uid", "old-uid", 1))}, "healthy", 0, false},
		{"unidentified database", []baseBackup{decode(strings.Replace(valid, "db-uid", "", 1))}, "healthy", 0, false},
		{"another cluster", []baseBackup{decode(strings.Replace(valid, `"kaede-pg"`, `"other"`, 1))}, "healthy", 0, false},
		{"newer failure", []baseBackup{failed, backup}, "healthy", 0, false},
		{"routine backup", []baseBackup{retry, backup}, "healthy", 0, true},
		{"WAL failing", []baseBackup{backup, at(time.Hour, "walArchivingFailing")}, "healthy", 0, false},
		{"invalid definition", []baseBackup{at(time.Hour, "invalid backup definition"), backup}, "healthy", 0, false},
		{"unknown phase", []baseBackup{backup, at(time.Hour, "unknown")}, "healthy", 0, false},
		{"retry after failure", []baseBackup{backup, failed, retry}, "healthy", 0, false},
		{"unordered retry", []baseBackup{retry, failed, backup}, "healthy", 0, false},
		{"retry completed", []baseBackup{recovered, failed, backup}, "healthy", 0, true},
		{"same second failure", []baseBackup{backup, at(0, "failed")}, "healthy", 0, false},
		{"same second failure first", []baseBackup{at(0, "failed"), backup}, "healthy", 0, false},
		{"newer backup with wrong plugin", []baseBackup{backup, decode(strings.Replace(strings.Replace(valid, "02:00:00", "02:05:00", 1), barmanPlugin, "other", 1))}, "healthy", 0, false},
		{"completion before creation", []baseBackup{backup, decode(strings.Replace(valid, "02:00:00", "03:00:00", 1))}, "healthy", 0, false},
		{"broken archiving", []baseBackup{backup}, "failed", 0, false},
		{"missing WAL status", []baseBackup{backup}, "unknown", 0, false},
		{"overdue", []baseBackup{backup}, "healthy", 25 * time.Hour, false},
		{"first backup pending", nil, "healthy", 0, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			status := ArchiveStatus{WAL: tc.wal}
			status.backups(tc.items, "current", "db-uid", now.Add(-3*time.Hour), now.Add(tc.age))
			if status.Healthy() != tc.want {
				t.Fatal(status)
			}
		})
	}
}

func TestArchiveRequiresNightlySchedule(t *testing.T) {
	const cluster = `{"metadata":{"uid":"db","creationTimestamp":"2026-01-01T00:00:00Z"},
		"spec":{"plugins":[{"name":"barman-cloud.cloudnative-pg.io","isWALArchiver":true,"parameters":{"barmanObjectName":"archive"}}]},
		"status":{"conditions":[{"type":"ContinuousArchiving","status":"True"}]}}`
	const schedule = `{"metadata":{"uid":"schedule"},"spec":{"schedule":"0 0 2 * * *","backupOwnerReference":"self",
		"cluster":{"name":"kaede-pg"},"method":"plugin","pluginConfiguration":{"name":"barman-cloud.cloudnative-pg.io"}}}`
	var desired Object
	if err := json.Unmarshal([]byte(cluster), &desired); err != nil {
		t.Fatal(err)
	}
	for name, live := range map[string]string{
		"nightly":   schedule,
		"monthly":   strings.Replace(schedule, "0 0 2 * * *", "0 0 2 1 * *", 1),
		"unowned":   strings.Replace(schedule, "self", "none", 1),
		"suspended": strings.Replace(schedule, `"spec":{`, `"spec":{"suspend":true,`, 1),
	} {
		t.Run(name, func(t *testing.T) {
			c := Client{target: Target{ClusterUID: "lab"}}
			c.run = func(_ context.Context, _ []byte, args ...string) ([]byte, error) {
				switch args[1] {
				case "namespace":
					return []byte("lab"), nil
				case "clusters.postgresql.cnpg.io":
					return []byte(cluster), nil
				case "scheduledbackups.postgresql.cnpg.io":
					return []byte(live), nil
				case "backups.postgresql.cnpg.io":
					return []byte(`{"items":[]}`), nil
				}
				t.Fatalf("unexpected lookup %v", args)
				return nil, nil
			}
			report, err := c.DatabaseArchive(context.Background(), desired)
			if name == "nightly" {
				if err != nil || report.Base != "pending" {
					t.Fatal(report, err)
				}
			} else if err == nil || !strings.Contains(err.Error(), "schedule") {
				t.Fatal(report, err)
			}
		})
	}
}

func TestArchiveRequiresConfiguredWALWriter(t *testing.T) {
	const plugin = `{"name":"barman-cloud.cloudnative-pg.io","isWALArchiver":true,"parameters":{"barmanObjectName":"archive"}}`
	var desired Object
	if err := json.Unmarshal([]byte(`{"spec":{"plugins":[`+plugin+`]}}`), &desired); err != nil {
		t.Fatal(err)
	}
	for name, live := range map[string]string{
		"absent":       "",
		"disabled":     strings.Replace(plugin, `"name"`, `"enabled":false,"name"`, 1),
		"backup only":  strings.Replace(plugin, "true", "false", 1),
		"other store":  strings.Replace(plugin, "archive", "other", 1),
		"other prefix": strings.Replace(plugin, `"barmanObjectName"`, `"serverName":"other","barmanObjectName"`, 1),
	} {
		t.Run(name, func(t *testing.T) {
			c := Client{target: Target{ClusterUID: "lab"}}
			c.run = func(_ context.Context, _ []byte, args ...string) ([]byte, error) {
				switch args[1] {
				case "namespace":
					return []byte("lab"), nil
				case "clusters.postgresql.cnpg.io":
					return []byte(`{"metadata":{"creationTimestamp":"2026-12-28T01:00:00Z","uid":"db-uid"},
                    "spec":{"plugins":[` + live + `]},
                    "status":{"conditions":[{"type":"ContinuousArchiving","status":"True"}]}}`), nil
				default:
					t.Fatal("accepted mismatched archive configuration")
					return nil, nil
				}
			}
			report, err := c.DatabaseArchive(context.Background(), desired)
			if err == nil || !strings.Contains(err.Error(), "Barman ObjectStore") || report.WAL == "healthy" {
				t.Fatal(report, err)
			}
		})
	}
}
