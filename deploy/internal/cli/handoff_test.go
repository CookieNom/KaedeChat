package cli

import (
	"crypto/sha256"
	"fmt"
	"strings"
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

func TestAdoptedSignedTransition(t *testing.T) {
	digest := fmt.Sprintf("%x", sha256.Sum256([]byte("baseline")))
	current := adoption.Record{Release: map[string]string{
		"legacy_job_image": "original", "migration_manifest": "baseline",
		"version": "1.0.0", "backend": "old", "frontend": "web",
	}}
	previous := release.Manifest{Version: "1.0.0", MigrationSHA256: digest, QueueProtocol: 1,
		Images: map[string]string{"backend": "old", "frontend": "web", "postgres": "db"}}
	next := release.Manifest{Version: "1.0.1", MinimumUpgrade: "1.0.0", MigrationSHA256: digest, QueueProtocol: 1, Source: "next",
		Images: map[string]string{"backend": "new", "frontend": "web2", "postgres": "db", "capacity": "reporter"},
		Paths:  []release.MigrationPath{{Baseline: digest, Target: digest, Revisions: []string{}}}}
	if err := adoptedTransition(&previous, &next, current); err != nil {
		t.Fatal(err)
	}
	var n updateNotice
	if err := n.adoptedReview(&previous, &next, current); !strings.Contains(err.Error(), "update-signed") || n.Maintenance != "required" || len(n.Reasons) != 0 {
		t.Fatal("compatible upgrade advice missing")
	}
	migration := next
	migration.MigrationSHA256 = "changed"
	if err := n.adoptedReview(&previous, &migration, current); !strings.Contains(err.Error(), "restore") || n.Reasons[0] != "database" {
		t.Fatal("missing migration warning")
	}
	for _, change := range []func(*release.Manifest){
		func(m *release.Manifest) { m.Version = previous.Version },
		func(m *release.Manifest) { m.QueueProtocol++ },
		func(m *release.Manifest) { m.Images = map[string]string{"postgres": "other"} },
		func(m *release.Manifest) {
			m.Paths = []release.MigrationPath{{Baseline: digest, Target: digest, Revisions: []string{"migration"}}}
		},
	} {
		bad := next
		change(&bad)
		if adoptedTransition(&previous, &bad, current) == nil {
			t.Fatal("unsafe adopted transition accepted")
		}
	}
	current.Release["backend"] = "different"
	if adoptedTransition(&previous, &next, current) == nil {
		t.Fatal("drifted baseline accepted")
	}
}
