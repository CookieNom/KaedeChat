package cli

import (
	"crypto/sha256"
	"fmt"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/adoption"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
)

func TestFirstSignedReleaseRejectsUnverifiedMigration(t *testing.T) {
	r := adoption.Record{Release: map[string]string{"revision": "commit", "migration_manifest": "baseline"}}
	m := release.Manifest{Source: "commit"}
	if compatibleHandoff(&m, r) {
		t.Fatal("unverified migrations allowed")
	}
	m.MigrationSHA256 = fmt.Sprintf("%x", sha256.Sum256([]byte("baseline")))
	if !compatibleHandoff(&m, r) {
		t.Fatal("same source and schema rejected")
	}
	m.Source = "different"
	if compatibleHandoff(&m, r) {
		t.Fatal("absent path accepted")
	}
	m.Paths = []release.MigrationPath{{Baseline: m.MigrationSHA256, Target: m.MigrationSHA256, Revisions: []string{"new"}}}
	if compatibleHandoff(&m, r) {
		t.Fatal("incompatible path accepted")
	}
	m.Paths[0].Revisions = []string{}
	if !compatibleHandoff(&m, r) {
		t.Fatal("signed compatible path refused")
	}
}
