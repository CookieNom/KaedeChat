package cli

import (
	"context"
	"encoding/json"
	"errors"
	"regexp"
	"runtime"

	"github.com/CookieNom/KaedeChat/deploy/internal/backup"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/spf13/cobra"
)

// Populate only known aggregate fields. Probe output can include guild IDs,
// origin names, device paths and free-form errors. Never relay it verbatim.
type supportChecks struct {
	API          bool    `json:"api_ready"`
	Workers      *bool   `json:"workers_ready"`
	Search       *bool   `json:"search_ready,omitempty"`
	Scanner      *bool   `json:"scanner_ready"`
	Fresh        *bool   `json:"signatures_fresh"`
	ReplicaRows  *uint64 `json:"replica_rows"`
	ReplicaBytes *uint64 `json:"replica_bytes"`
	Paused       *int    `json:"affected_guilds"`
	CacheBytes   *uint64 `json:"remote_cache_bytes"`
	Reserved     *uint64 `json:"reserved_or_pending_deletion_bytes"`
	CacheLimit   *uint64 `json:"remote_cache_limit_bytes"`
}

func supportHealth(ctx context.Context, client diagnosticTarget, searchEnabled bool) supportChecks {
	report := supportChecks{API: client.Ready(ctx)}
	if !report.API {
		return report
	}
	var health struct {
		Ready *bool `json:"ready"`
	}
	if data, _ := client.Probe(ctx, "worker-status"); json.Unmarshal(data, &health) == nil {
		report.Workers = health.Ready
	}
	if searchEnabled {
		var search struct {
			Ready *bool `json:"ready"`
		}
		if data, _ := client.Probe(ctx, "search-status"); json.Unmarshal(data, &search) == nil {
			report.Search = search.Ready
		}
	}
	var scanner struct {
		Ready      *bool  `json:"ready"`
		Signatures string `json:"signatures"`
	}
	if data, _ := client.Probe(ctx, "scanner-status"); json.Unmarshal(data, &scanner) == nil {
		report.Scanner = scanner.Ready
		if scanner.Signatures == "fresh" || scanner.Signatures == "stale" {
			fresh := scanner.Signatures == "fresh"
			report.Fresh = &fresh
		}
	}
	var usage struct {
		Replicas struct {
			Rows, Bytes *uint64
			Affected    []json.RawMessage `json:"affected_guilds"`
		} `json:"replicas"`
		Media struct {
			Cached   *uint64 `json:"cached_bytes"`
			Reserved *uint64 `json:"reserved_or_pending_deletion_bytes"`
			Limit    *uint64 `json:"byte_limit"`
		} `json:"remote_media"`
	}
	if data, _ := client.Probe(ctx, "replica-usage"); json.Unmarshal(data, &usage) == nil {
		report.ReplicaRows, report.ReplicaBytes = usage.Replicas.Rows, usage.Replicas.Bytes
		if usage.Replicas.Affected != nil {
			count := len(usage.Replicas.Affected)
			report.Paused = &count
		}
		report.CacheBytes, report.Reserved, report.CacheLimit = usage.Media.Cached, usage.Media.Reserved, usage.Media.Limit
	}
	return report
}

var supportVersion = regexp.MustCompile(`^v?[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}$`)

func versionLabel(s string) string {
	if supportVersion.MatchString(s) || s == "local" {
		return s
	}
	return "unknown"
}

func (o *options) support() *cobra.Command {
	var cluster string
	var live bool
	cmd := &cobra.Command{
		Use: "support-bundle", Short: "Print a shareable JSON summary without logs or private configuration",
		Example: "kaedectl support-bundle > support.json", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			if !live && cluster != "" {
				return errors.New("use --live with --cluster to include health checks")
			}
			s, err := config.Open(o.path)
			if err != nil {
				return errors.New("cannot read validated configuration, run config validate")
			}
			d, err := config.ReadDeployment(o.path, false)
			if err != nil {
				return errors.New("cannot verify deployment state")
			}
			op, err := config.ReadDeployment(o.path, true)
			if err != nil {
				return errors.New("cannot verify operation state")
			}
			state := backup.Health(o.path)
			switch state.State {
			case "never", "complete", "running", "stale", "failed":
			default:
				state.State = "unknown"
			}
			r := map[string]any{
				"format": 1, "kaedectl": versionLabel(installerVersion), "client_os": runtime.GOOS, "client_arch": runtime.GOARCH,
				"profile": s.Config.Profile, "deployed": d != nil, "interrupted": op != nil,
				"pending_changes": d == nil || d.Revision != s.Revision || s.Modified(),
				"backup":          state.State, "independent_copy_checked": state.Copied,
				"quarantined_settings": len(s.Quarantine),
			}
			if d != nil {
				r["release"] = versionLabel(d.Version)
				s, err = config.SavedRevision(o.path, d.Revision)
				if err != nil {
					return errors.New("cannot read deployed revision")
				}
				r["profile"] = s.Config.Profile
			}
			pools, workers := len(s.Config.Workers), 0
			for _, pool := range s.Config.Workers {
				workers += pool.Replicas
			}
			if pools == 0 {
				pools, workers = 1, s.Config.CombinedWorker.Replicas
			}
			r["worker_pools"], r["configured_workers"] = pools, workers
			r["monitoring_enabled"] = s.Config.Settings["KAEDE_OBSERVABILITY_ENABLED"] == "true"
			if live {
				client, err := o.diagnostics(cmd.Context(), d, cluster)
				if err != nil {
					return errors.New("cannot verify deployed target, run kaedectl doctor")
				}
				r["health"] = supportHealth(cmd.Context(), client, s.Config.Settings["KAEDE_SEARCH_ENABLED"] == "true")
			}
			encoder := json.NewEncoder(cmd.OutOrStdout())
			if o.output != "json" {
				encoder.SetIndent("", "  ")
			}
			return encoder.Encode(r)
		}}
	cmd.Flags().BoolVar(&live, "live", false, "include readiness and aggregate storage checks from the deployed target")
	cmd.Flags().StringVar(&cluster, "cluster", "", "pinned Kubernetes target JSON for --live")
	return cmd
}
