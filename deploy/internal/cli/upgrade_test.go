package cli

import (
	"github.com/CookieNom/KaedeChat/deploy/internal/backup"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"testing"
	"time"
)

func TestRecoverySetBeforeReleaseChange(t *testing.T) {
	now := time.Unix(1800000000, 0)
	d := config.Deployment{Project: "test", Digest: "digest", Revision: "a"}
	m := backup.Manifest{Deployment: d, Domain: "test.example", Created: now.Add(-time.Hour)}
	if !currentBackup(m, d, m.Domain, now) {
		t.Fatal("recent matching set rejected")
	}
	if currentBackup(m, d, "elsewhere.example", now) || currentBackup(m, d, m.Domain, now.Add(24*time.Hour)) || currentBackup(m, d, m.Domain, now.Add(-2*time.Hour)) {
		t.Fatal("foreign or stale backup")
	}
	d.Digest = "new"
	if currentBackup(m, d, m.Domain, now) {
		t.Fatal("earlier deployment accepted")
	}
}

func TestRollbackRecoverySet(t *testing.T) {
	now := time.Now()
	old := config.Deployment{Project: "cluster/ns", Revision: "same", Version: "1.0.0", Digest: "old"}
	current := old
	current.Version = "1.0.1"
	current.Digest = "new"
	m := backup.Manifest{Deployment: old, Domain: "test.example", Created: now.Add(-time.Hour)}
	if !transitionBackup(m, current, old, m.Domain, now, true) || transitionBackup(m, current, old, m.Domain, now, false) || transitionBackup(m, current, old, m.Domain, now.Add(24*time.Hour), true) {
		t.Fatal("pre-upgrade recovery must be recent and rollback-only")
	}
	m.Deployment.Project = "foreign/ns"
	if transitionBackup(m, current, old, m.Domain, now, true) {
		t.Fatal("foreign deployment accepted")
	}
}
