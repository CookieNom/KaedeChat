package cli

import (
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/backup"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func TestOnlineBackupSurvivesInterruptedSwitch(t *testing.T) {
	start := time.Unix(1800000000, 567)
	later := start.Add(48 * time.Hour)
	for _, profile := range []string{"community", "production"} {
		t.Run(profile, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "kaede.yaml")
			s, err := config.New(profile, "chat.example.org")
			if err != nil {
				t.Fatal(err)
			}
			if err := s.Save(path); err != nil {
				t.Fatal(err)
			}
			before := config.Deployment{Profile: profile, Version: "1.0.0", Revision: s.Revision, Project: "test", Digest: "old"}
			next := before
			next.Version, next.Digest = "1.0.1", "new"
			receipt := backup.Receipt{SHA256: strings.Repeat("a", 64), Manifest: backup.Manifest{
				Deployment: before, Created: start.Add(-23 * time.Hour), Domain: s.Config.Domain,
			}}
			bind := func(r backup.Receipt, pending *config.Deployment, now time.Time) (config.Deployment, error) {
				d := next
				err := bindOnlineBackup(r, before, &d, pending, s.Config.Domain, now, false)
				d.OnlineReleaseSHA256 = strings.Repeat("c", 64)
				return d, err
			}
			if _, err := bind(receipt, nil, later); err == nil {
				t.Fatal("started with a stale backup")
			}
			legacy := next
			legacy.Phase = "application"
			if _, err := bind(receipt, &legacy, later); err == nil {
				t.Fatal("legacy checkpoint bypassed freshness")
			}
			if _, err := bind(receipt, &legacy, start); err != nil {
				t.Fatal("legacy checkpoint rejected a recent backup", err)
			}
			d, err := bind(receipt, nil, start)
			if err != nil {
				t.Fatal(err)
			}
			for _, phase := range []string{"online-migration", "application"} {
				d.Phase = phase
				if err := d.Record(path); err != nil {
					t.Fatal(err)
				}
				pending, err := config.ReadDeployment(path, true)
				if err != nil || pending == nil || pending.OnlineReleaseSHA256 != d.OnlineReleaseSHA256 {
					t.Fatal("missing checkpoint", err)
				}
				other := receipt
				other.SHA256 = strings.Repeat("b", 64)
				if _, err := bind(other, pending, later); err == nil {
					t.Fatal("accepted replacement backup")
				}
				for _, timestamp := range []int64{0, later.Add(time.Hour).UnixNano(), later.UnixNano()} {
					bad := *pending
					bad.OnlineStartedNS = timestamp
					if _, err := bind(receipt, &bad, later); err == nil {
						t.Fatal("accepted missing, future or stale admission time")
					}
				}
				d, err = bind(receipt, pending, later)
				if err != nil || d.OnlineStartedNS != start.UnixNano() {
					t.Fatal("could not continue the admitted switch", err)
				}
			}
			if err := d.Record(path); err != nil {
				t.Fatal(err)
			}
			if got, err := config.ReadDeployment(path, false); err != nil || got == nil || *got != next {
				t.Fatal("online backup binding leaked into installed release", err)
			}
		})
	}
}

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
	r := backup.Receipt{Manifest: m, SHA256: strings.Repeat("a", 64)}
	pending, target := old, old
	if err := bindOnlineBackup(r, current, &pending, nil, m.Domain, now, true); err != nil {
		t.Fatal(err)
	}
	pending.Phase = "application"
	if err := bindOnlineBackup(r, current, &target, &pending, m.Domain, now.Add(48*time.Hour), true); err != nil {
		t.Fatal("rollback retry lost its original backup", err)
	}
	m.Deployment.Project = "foreign/ns"
	if transitionBackup(m, current, old, m.Domain, now, true) {
		t.Fatal("foreign deployment accepted")
	}
}

func TestResumeRequiresExactOnlineTarget(t *testing.T) {
	target := config.Deployment{Project: "cluster/ns", Revision: "same", Version: "1.0.1", Profile: "production", Digest: "approved"}
	pending := target
	pending.Phase = "online-migration"
	if checkResume(&pending, target, false) != nil || checkResume(&pending, target, true) == nil {
		t.Fatal("migration retry must be forward only")
	}
	for _, change := range []func(*config.Deployment){
		func(d *config.Deployment) { d.Digest = "other" },
		func(d *config.Deployment) { d.Project = "other" },
		func(d *config.Deployment) { d.Revision = "other" },
		func(d *config.Deployment) { d.Version = "other" },
		func(d *config.Deployment) { d.ArchiveSHA256 = "restore" },
		func(d *config.Deployment) { d.Phase = "maintenance" },
		func(d *config.Deployment) { d.Phase = "settings" },
	} {
		altered := pending
		change(&altered)
		if checkResume(&altered, target, false) == nil {
			t.Fatal("unrelated checkpoint matched", altered)
		}
	}
	pending.Phase = "application"
	if checkResume(&pending, target, false) != nil || checkResume(&pending, target, true) != nil {
		t.Fatal("cluster switch retry rejected")
	}
	target.Profile = "community"
	pending = target
	pending.Phase = "application"
	if checkResume(&pending, target, false) != nil || checkResume(&pending, target, true) != nil {
		t.Fatal("community switch retry rejected")
	}
}
