package config

import (
	"errors"
	"fmt"
	"maps"
	"reflect"
	"slices"
)

var ErrMaintenance = errors.New("settings change requires a separate maintenance operation")

func credential(s *Snapshot, key string) string { return s.Secrets[s.Config.Credentials[key]] }

// ScannerPlacementChanged compares the services the renderer actually runs.
// YAML may omit the single ClamAV replica and embedded PhotoDNA defaults.
func ScannerPlacementChanged(a, b *Config) bool {
	for _, name := range []string{"clamav", "photodna"} {
		before, after := a.Scanners[name], b.Scanners[name]
		if (before.Mode == "dedicated") != (after.Mode == "dedicated") ||
			max(1, before.Replicas) != max(1, after.Replicas) {
			return true
		}
	}
	return false
}

// CompatibleSettings checks identity, persistence, task routing and shared
// credentials before either renderer permits an online application change.
func CompatibleSettings(old, next *Snapshot) error {
	a, b := old.Config, next.Config
	if a.Domain != b.Domain || a.ClusterUID != b.ClusterUID || b.Profile != a.Profile || a.PublicTLS != b.PublicTLS || ScannerPlacementChanged(a, b) {
		return ErrMaintenance
	}
	replacing := NamedPoolChange(a, b)
	if replacing {
		if (a.Profile != "community" && a.Profile != "production") || len(b.Workers) == 0 {
			return ErrMaintenance
		}
		// A legacy consumer handles every role, including optional ones.
		// Preserve those destinations for retries from the shared stream.
		if len(a.Workers) == 0 {
			for _, key := range []string{"KAEDE_TASK_ROUTES", "KAEDE_TASK_ENABLED_ROLES", "KAEDE_WORKER_DRAIN_LEGACY", "KAEDE_WORKER_ROLES"} {
				if a.Settings[key] != "" {
					return ErrMaintenance
				}
			}
		}
		roles := func(c *Config) []string {
			var out []string
			if len(c.Workers) == 0 {
				out = slices.Clone(roleNames)
			}
			for _, pool := range c.Workers {
				out = append(out, pool.Roles...)
			}
			slices.Sort(out)
			return out
		}
		if !slices.Equal(roles(a), roles(b)) || !maps.Equal(a.Settings, b.Settings) || !maps.Equal(a.Credentials, b.Credentials) || !maps.Equal(old.Secrets, next.Secrets) || a.BackupRecipient != b.BackupRecipient || a.BackupMinimumFree != b.BackupMinimumFree {
			return errors.New("move named worker pools separately with the same enabled roles and credentials")
		}
	}
	for pool, v := range a.Workers {
		w, ok := b.Workers[pool]
		if replacing && !ok {
			continue
		}
		if replacing && !reflect.DeepEqual(v, w) {
			return errors.New("use fresh pool names for moved roles and keep other pools unchanged")
		}
		if !ok || !slices.Equal(v.Roles, w.Roles) {
			return errors.New("drain worker roles before changing pool assignments")
		}
	}
	for _, key := range []string{
		"KAEDE_MEDIA_STORAGE_BACKEND", "KAEDE_MEDIA_S3_ENDPOINT", "KAEDE_MEDIA_S3_REGION",
		"KAEDE_MEDIA_ATTACHMENTS_BUCKET", "KAEDE_MEDIA_DERIVED_BUCKET", "KAEDE_MEDIA_REMOTE_CACHE_BUCKET",
		"KAEDE_SEARCH_URL", "KAEDE_SEARCH_INDEX_PREFIX", "KAEDE_TASK_ROUTES", "KAEDE_TASK_ENABLED_ROLES",
		"KAEDE_WORKER_DRAIN_LEGACY", "KAEDE_WORKER_ROLES", "KAEDE_NAMESPACE",
	} {
		if a.Settings[key] != b.Settings[key] {
			return fmt.Errorf("%s: %w", key, ErrMaintenance)
		}
	}
	if BrokerChanged(old, next) && !sameExternalBroker(old, next) {
		return fmt.Errorf("broker endpoint or account change: %w", ErrMaintenance)
	}
	if S3Changed(old, next) {
		if a.Settings["KAEDE_MEDIA_STORAGE_BACKEND"] != "s3" || !validS3Keys(next) ||
			a.Settings["KAEDE_MEDIA_S3_ADDRESSING_STYLE"] != b.Settings["KAEDE_MEDIA_S3_ADDRESSING_STYLE"] ||
			a.Settings["KAEDE_MEDIA_S3_CREATE_BUCKETS"] != b.Settings["KAEDE_MEDIA_S3_CREATE_BUCKETS"] {
			return fmt.Errorf("rotate only external S3 credentials against the same storage configuration: %w", ErrMaintenance)
		}
	}
	for _, key := range []string{
		"KAEDE_SECRET_KEY", "KAEDE_GATEWAY_SECRET_KEY", "KAEDE_SAFETY_EVIDENCE_KEY", "KAEDE_PROXY_SECRET",
		"KAEDE_EDGE_SECRET", "KAEDE_DATABASE_URL", "POSTGRES_PASSWORD",
		"GARAGE_RPC_SECRET", "GARAGE_ADMIN_TOKEN",
		"KAEDE_PHOTODNA_SCANNER_TOKEN", "KAEDE_SEARCH_MASTER_KEY", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "GRAFANA_ADMIN_PASSWORD",
	} {
		if credential(old, key) != credential(next, key) {
			return fmt.Errorf("%s: %w", key, ErrMaintenance)
		}
	}
	return nil
}

func NamedPoolChange(a, b *Config) bool {
	replacing := len(a.Workers) != len(b.Workers)
	for name := range a.Workers {
		if _, ok := b.Workers[name]; !ok {
			replacing = true
		}
	}
	return replacing
}
