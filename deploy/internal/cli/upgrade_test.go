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
