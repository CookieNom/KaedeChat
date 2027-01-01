package release

import (
	"errors"
	"strings"
)

// A maintenance exception names the exact prior signed release, not merely
// a version or a schema shared with another installation. Never authorize a
// database downgrade, storage format change or queue protocol conversion.
func MaintenanceTransition(source, target *Manifest, rollback bool) error {
	path, ok := target.MaintenancePaths[source.Digest]
	if !ok {
		return TransitionWithReporterChange(source, target, rollback)
	}
	if rollback || source.QueueProtocol < 1 || source.QueueProtocol != target.QueueProtocol || atLeast(source.Version, target.Version) || target.installedOnly || target.Withdrawn(source.Revoked) || target.Withdrawn(target.Revoked) {
		return errors.New("unsupported maintenance source, queue protocol or target")
	}
	if !sha256hex.MatchString(source.Digest) || path.Baseline != source.MigrationSHA256 || path.Target != target.MigrationSHA256 || path.Revisions == nil {
		return errors.New("maintenance baseline differs from reviewed release")
	}
	for _, pair := range [][2]*Manifest{{source, target}, {target, source}} {
		for role, image := range pair[0].Images {
			switch role {
			case "backend", "frontend", "clamav", "capacity", "caddy", "nginx":
				if pair[1].Images[role] == "" {
					return errors.New("missing maintenance image")
				}
			default:
				if pair[1].Images[role] != image {
					return errors.New("storage or service change needs separate migration")
				}
			}
		}
	}
	return nil
}

func (m Manifest) CheckMaintenance(source *Manifest, previous, report []byte) error {
	if path, ok := m.MaintenancePaths[source.Digest]; ok {
		return path.check(previous, report, true)
	}
	return m.UpgradePath(source.Version, previous, report)
}

func (m Manifest) MaintenanceCommand(source *Manifest, previous []byte) ([]string, error) {
	if path, ok := m.MaintenancePaths[source.Digest]; ok {
		if path.Baseline != hash(previous) || path.Target != m.MigrationSHA256 || path.Revisions == nil {
			return nil, errors.New("maintenance baseline mismatch")
		}
		return []string{"alembic", "-x", "maintenance=true", "-x", "approved=" + strings.Join(path.Revisions, ","), "upgrade", "head"}, nil
	}
	return m.MigrationCommand(previous)
}
