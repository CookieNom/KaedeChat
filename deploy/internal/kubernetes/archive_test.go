package kubernetes

import (
	"encoding/json"
	"strings"
	"testing"
	"time"
)

func TestScheduledBackupEvidence(t *testing.T) {
	now := time.Date(2026, 12, 28, 4, 0, 0, 0, time.UTC)
	const valid = `{"metadata":{"creationTimestamp":"2026-12-28T02:00:00Z","ownerReferences":[{"controller":true,"kind":"ScheduledBackup","name":"kaede-pg-nightly","uid":"current"}]},"spec":{"cluster":{"name":"kaede-pg"},"method":"plugin","pluginConfiguration":{"name":"barman-cloud.cloudnative-pg.io"}},"status":{"phase":"completed","stoppedAt":"2026-12-28T02:10:00Z"}}`
	decode := func(raw string) baseBackup {
		var b baseBackup
		if err := json.Unmarshal([]byte(raw), &b); err != nil {
			t.Fatal(err)
		}
		return b
	}
	backup := decode(valid)
	failed := decode(strings.Replace(strings.Replace(valid, "completed", "failed", 1), "02:00:00", "03:00:00", 1))
	for _, tc := range []struct {
		name  string
		items []baseBackup
		wal   string
		age   time.Duration
		want  bool
	}{
		{"active", []baseBackup{backup}, "healthy", 0, true},
		{"previous schedule", []baseBackup{decode(strings.Replace(valid, "current", "previous", 1))}, "healthy", 0, false},
		{"another cluster", []baseBackup{decode(strings.Replace(valid, `"kaede-pg"`, `"other"`, 1))}, "healthy", 0, false},
		{"newer failure", []baseBackup{failed, backup}, "healthy", 0, false},
		{"completion before creation", []baseBackup{backup, decode(strings.Replace(valid, "02:00:00", "03:00:00", 1))}, "healthy", 0, false},
		{"broken archiving", []baseBackup{backup}, "failed", 0, false},
		{"missing WAL status", []baseBackup{backup}, "unknown", 0, false},
		{"overdue", []baseBackup{backup}, "healthy", 25 * time.Hour, false},
		{"first backup pending", nil, "healthy", 0, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			status := ArchiveStatus{WAL: tc.wal}
			status.backups(tc.items, "current", now.Add(-3*time.Hour), now.Add(tc.age))
			if status.Healthy() != tc.want {
				t.Fatal(status)
			}
		})
	}
}
