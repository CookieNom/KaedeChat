package cli

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"
	"unicode"

	"github.com/CookieNom/KaedeChat/deploy/internal/adoption"
	"github.com/CookieNom/KaedeChat/deploy/internal/backup"
	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/spf13/cobra"
)

func (o *options) deploy() *cobra.Command {
	var f targetFlags
	cmd := &cobra.Command{Use: "deploy", Short: "Deploy a reviewed configuration", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, args []string) error {
		if !o.yes {
			return errors.New("review kaedectl plan and confirm with --yes")
		}
		return config.WithSnapshot(o.path, func(s *config.Snapshot) error {
			f.publicTLS = f.publicTLS || s.Config.PublicTLS
			before, oldSettings, err := o.previousSettings(&f, s)
			if err != nil {
				return err
			}
			images, err := f.deploymentImages(cmd.Context(), o.path, before, true)
			if err != nil {
				return err
			}
			if s.Config.Profile != "community" {
				client, items, err := f.kubernetes(cmd.Context(), s, images)
				if err != nil {
					return err
				}
				if client == nil {
					return errors.New("Kubernetes rollout requires --cluster with the pinned target")
				}
				if warning := client.PlatformWarning(); warning != "" {
					cmd.PrintErrln(warning)
				}
				if err := client.CheckWorkerCapacity(cmd.Context(), s.Config, items); err != nil {
					return err
				}
				if s.Config.Profile == "production" && f.platform == "" {
					cmd.PrintErrln(bundledDatabaseWarning)
				}
				digest, err := kubernetes.Fingerprint(items)
				if err != nil {
					return err
				}
				version := f.version
				if f.local != "" {
					version = "local"
				}
				d := config.Deployment{Revision: s.Revision, Version: version, Profile: s.Config.Profile, Digest: digest, Infisical: f.mapping, Phase: "kubernetes", Project: client.Identity()}
				if err = config.SaveInventory(o.path, digest, items); err != nil {
					return err
				}
				if oldSettings != nil {
					if f.resumeSettings {
						d.Phase = "application"
						pending, e := config.ReadDeployment(o.path, true)
						if e != nil || pending == nil || *pending != d {
							return config.ErrRecovery
						}
					}
					if err = o.applySettings(cmd.Context(), client, f, images, oldSettings, s, items, *before, d); err != nil {
						return err
					}
					return o.report(cmd, s, "Deployed")
				}
				oldHash, err := o.installCheckpoint(before, d)
				if err != nil {
					return err
				}
				record := map[string]string{"revision": s.Revision, "version": version, "backend": images["backend"], "frontend": images["frontend"]}
				if err = client.Install(cmd.Context(), items, record, oldHash, func() error { return d.Record(o.path) }); err != nil {
					return err
				}
				d.Phase = ""
				if err = d.Record(o.path); err != nil {
					return err
				}
				if before == nil && o.output == "text" {
					target := client.Target()
					ownerHint(cmd, "kubectl", "--kubeconfig="+target.Kubeconfig, "--context="+target.Context, "--namespace="+target.Namespace, "exec", "deployment/api", "-c", "api", "--")
				}
				return o.report(cmd, s, "Deployed")
			}
			if f.cluster != "" || f.namespace != "" || f.platform != "" || f.infisical != "" {
				return errors.New("Kubernetes options cannot apply to Community")
			}
			if err := compose.CheckVersion(cmd.Context()); err != nil {
				return err
			}
			project, err := compose.Stage(s, f.community(o.path, images))
			if err != nil {
				return err
			}
			version := f.version
			if f.local != "" {
				version = "local"
			}
			d := config.Deployment{Revision: s.Revision, Profile: s.Config.Profile, Version: version, Digest: project.Digest, Project: project.Name}
			if oldSettings != nil {
				previous, e := compose.Stage(oldSettings, f.community(o.path, images))
				if e != nil {
					return e
				}
				if previous.Digest != before.Digest || previous.Name != before.Project {
					return errors.New("previous Compose release mismatch")
				}
				if f.resumeSettings {
					d.Phase = "settings"
				}
				if err = project.Reconfigure(cmd.Context(), *previous, d); err != nil {
					return err
				}
				return o.report(cmd, s, "Deployed")
			}
			if err = project.Install(cmd.Context(), o.path, d); err != nil {
				return err
			}
			if before == nil && o.output == "text" {
				exec := project.Command(cmd.Context(), "exec", "-T", "api")
				ownerHint(cmd, "docker", append([]string{"--context", "default"}, exec.Args[1:]...)...)
			}
			return o.report(cmd, s, "Deployed")
		})
	}}
	f.bind(cmd)
	f.bindHandover(cmd)
	cmd.Flags().BoolVar(&f.resumeSettings, "resume", false, "resume the exact interrupted settings rollout")
	return cmd
}

func ownerHint(cmd *cobra.Command, program string, args ...string) {
	cmd.Println("Register and verify your own local account. Set LOCAL_USERNAME to its username before granting owner access.")
	for i, arg := range args {
		if strings.IndexFunc(arg, unicode.IsControl) >= 0 {
			cmd.Println("See the owner setup instructions in docs/operator.md.")
			return
		}
		if arg == "" || strings.IndexFunc(arg, func(r rune) bool {
			return !unicode.IsLetter(r) && !unicode.IsDigit(r) && !strings.ContainsRune("._-/:=", r)
		}) >= 0 {
			args[i] = "'" + strings.ReplaceAll(arg, "'", "'\\''") + "'"
		}
	}
	cmd.Printf("%s %s kaede admin-grant --role owner -- \"${LOCAL_USERNAME:?Set LOCAL_USERNAME first}\"\n", program, strings.Join(args, " "))
}

var errDiagnosticIssues = errors.New("diagnostics reported issues")

type summary struct {
	Archive     *kubernetes.ArchiveStatus  `json:"database_archive,omitempty"`
	BackupState string                     `json:"backup_state"`
	BackupAge   *int64                     `json:"backup_age_seconds,omitempty"`
	Domain      string                     `json:"domain"`
	Profile     string                     `json:"profile"`
	Saved       string                     `json:"saved_revision"`
	Deployment  *config.Deployment         `json:"deployed"`
	Operation   *config.Deployment         `json:"interrupted"`
	Pending     bool                       `json:"pending_changes"`
	Ready       *bool                      `json:"api_ready,omitempty"`
	Checks      map[string]json.RawMessage `json:"checks,omitempty"`
	Issues      []string                   `json:"issues,omitempty"`
}

func (o *options) inspect(cmd *cobra.Command, diagnose bool, cluster string) error {
	s, err := config.Open(o.path)
	if err != nil {
		return err
	}
	state := summary{Domain: s.Config.Domain, Profile: s.Config.Profile, Saved: s.Revision}
	state.Deployment, err = config.ReadDeployment(o.path, false)
	if err != nil {
		return err
	}
	state.Operation, err = config.ReadDeployment(o.path, true)
	if err != nil {
		return err
	}
	// Keep operator project and folder names out of status output.
	for _, record := range []*config.Deployment{state.Deployment, state.Operation} {
		if record != nil {
			record.Infisical = ""
		}
	}
	d := state.Deployment
	state.Pending = d == nil || d.Revision != s.Revision || s.Modified()
	if state.Operation != nil {
		switch state.Operation.Phase {
		case "backup":
			state.Issues = append(state.Issues, "Backup interrupted. Verify the old process has stopped and every destination is isolated before running backup resume-kubernetes --cluster TARGET --destination-fenced --yes.")
		case "settings", "application", "online-migration":
			command := "upgrade or rollback"
			if d != nil && state.Operation.Version == d.Version {
				command = "deploy"
			}
			state.Issues = append(state.Issues, "Interrupted during "+state.Operation.Phase+". Verify the previous attempt has stopped and repeat the original "+command+" command with --resume --yes.")
		case "first-signed", "update-signed":
			state.Issues = append(state.Issues, "Keep traffic closed. If the signed workloads are ready, repeat migrate "+state.Operation.Phase+" with the original archive and --resume --maintenance --yes to verify and finish local records.")
		case "isolated-restore":
			state.Issues = append(state.Issues, "Restore incomplete. Keep the target isolated and repeat recovery in a new destination.")
		case "isolated-verified":
			state.Issues = append(state.Issues, "Restore verified. Keep the target isolated until supervised cutover.")
		case "cutover":
			state.Issues = append(state.Issues, "Cutover interrupted. Keep the source fenced and inspect both targets before resuming any writers.")
		default:
			state.Issues = append(state.Issues, "Interrupted during "+state.Operation.Phase+". Verify services before retrying the same release.")
		}
	}
	var p interface {
		Ready(context.Context) bool
		Probe(context.Context, string) (json.RawMessage, error)
	}
	if d != nil && d.Profile == "community" {
		if cluster != "" {
			return errors.New("Kubernetes target cannot apply to Community")
		}
		project, err := compose.Installed(o.path, *d)
		if err != nil {
			return err
		}
		p = project
		if err = project.CheckServices(cmd.Context()); err != nil {
			state.Issues = append(state.Issues, err.Error())
		}
	} else if d != nil && cluster != "" {
		client, err := kubernetes.OpenTarget(cmd.Context(), cluster)
		if err != nil {
			return err
		}
		if d.Project != client.Identity() {
			return errors.New("target differs from installed cluster or namespace")
		}
		current, err := client.Release(cmd.Context())
		if err != nil {
			return err
		}
		if adoption.Adopted(d) {
			if _, err = adoption.Check(cmd.Context(), o.path, d, client); err != nil {
				return err
			}
		} else if current["inventory"] != d.Digest || current["revision"] != d.Revision {
			return errors.New("cluster release differs from recorded deployment")
		}
		if !adoption.Adopted(d) {
			state.checkDatabaseArchive(cmd.Context(), client, o.path, d.Digest)
		}
		p = client
	} else if d == nil && cluster != "" && state.Operation != nil && state.Operation.Phase == "kubernetes" {
		client, e := kubernetes.OpenTarget(cmd.Context(), cluster)
		if e != nil {
			return e
		}
		if state.Operation.Project != client.Identity() {
			return errors.New("target differs from interrupted installation")
		}
		state.checkDatabaseArchive(cmd.Context(), client, o.path, state.Operation.Digest)
	} else if d != nil && diagnose {
		return errors.New("supply --cluster for Kubernetes diagnostics")
	}
	health := backup.Health(o.path)
	state.BackupState = health.State
	if health.Completed != nil && !health.Completed.Before(health.Started) && !health.Completed.After(time.Now()) {
		age := int64(time.Since(*health.Completed) / time.Second)
		state.BackupAge = &age
	}
	active := s
	if diagnose {
		if d != nil {
			active, err = config.SavedRevision(o.path, d.Revision)
			if err != nil {
				return err
			}
		}
		state.Issues = append(state.Issues, health.RestartWarnings...)
		raw, err := json.Marshal(health)
		if err != nil {
			return err
		}
		state.Checks = map[string]json.RawMessage{"backup": raw}
		if public, _ := cmd.Flags().GetBool("public"); public {
			report, issues := publicDiagnostics(cmd.Context(), active.Config)
			if endpoint, _ := cmd.Flags().GetString("alertmanager"); endpoint != "" {
				instance, _ := cmd.Flags().GetString("instance")
				if err := publishAlerts(cmd.Context(), endpoint, instance, "Public", issues); err != nil {
					return err
				}
			}
			data, err := json.Marshal(report)
			if err != nil {
				return err
			}
			state.Checks["public"] = data
			state.Issues = append(state.Issues, issues...)
		}
		if health.State != "complete" && health.State != "running" {
			state.Issues = append(state.Issues, "Backup status "+health.State+". Check the backup job and verify a recent independent copy.")
		} else if health.State == "complete" && !health.Copied {
			state.Issues = append(state.Issues, "No second backup copy verified by kaedectl. Confirm off-host retention.")
		}
	}
	if p != nil {
		ready := p.Ready(cmd.Context())
		state.Ready = &ready
		if !ready {
			state.Issues = append(state.Issues, "API unavailable. Check the deployment and API logs.")
		}
		// A running API container can still reach independent dependencies
		// when HTTP readiness fails. Keep each diagnostic bounded.
		if diagnose {
			checks := []string{"replica-usage", "worker-status", "scanner-status"}
			if active.Config.Settings["KAEDE_SEARCH_ENABLED"] == "true" {
				checks = append(checks, "search-status")
			}
			if active.Config.Settings["KAEDE_OBSERVABILITY_ENABLED"] == "true" {
				checks = append(checks, "monitoring-status")
			}
			for _, key := range checks {
				ctx, cancel := context.WithTimeout(cmd.Context(), 45*time.Second)
				data, err := p.Probe(ctx, key)
				cancel()
				if data != nil {
					state.Checks[key] = data
				}
				if err != nil && data == nil {
					state.Issues = append(state.Issues, key+" unavailable. Check the API container and its connection to the service.")
				} else if err != nil {
					state.Issues = append(state.Issues, key+" failed. Inspect the service status before proceeding.")
				}
			}
			if usage := state.Checks["replica-usage"]; usage != nil {
				state.Issues = append(state.Issues, storageIssues(usage, state.Checks["worker-status"])...)
			}
		}
	}
	var result error
	if diagnose && len(state.Issues) > 0 {
		result = errDiagnosticIssues
	}
	if o.output == "json" {
		if err := json.NewEncoder(cmd.OutOrStdout()).Encode(state); err != nil {
			return err
		}
		return result
	}
	cmd.Printf("%s (%s)\n", state.Domain, state.Profile)
	if d == nil {
		cmd.Println("No deployed release recorded.")
	} else {
		cmd.Printf("Deployed %s, revision %s\n", d.Version, d.Revision)
	}
	if a := state.Archive; a != nil {
		cmd.Printf("CloudNativePG WAL archiving %s, scheduled base backup %s.\n", a.WAL, a.Base)
		if a.Completed != nil {
			cmd.Printf("Last completed base backup %s.\n", a.Completed.UTC().Format(time.RFC3339))
		}
	}
	if state.BackupAge != nil {
		cmd.Printf("Backup %s, captured %s ago.\n", state.BackupState, time.Duration(*state.BackupAge)*time.Second)
	} else {
		cmd.Printf("Backup %s.\n", state.BackupState)
	}
	if state.Pending {
		cmd.Println("Pending changes. Review with kaedectl plan.")
	}
	if state.Ready != nil && *state.Ready {
		cmd.Println("API ready.")
	}
	for _, k := range []string{"backup", "public", "replica-usage", "worker-status", "scanner-status", "search-status", "monitoring-status"} {
		if v := state.Checks[k]; v != nil {
			formatted, err := json.MarshalIndent(v, "", "  ")
			if err != nil {
				return err
			}
			fmt.Fprintf(cmd.OutOrStdout(), "%s\n%s\n", k, formatted)
		}
	}
	for _, issue := range state.Issues {
		cmd.Println(issue)
	}
	return result
}
func (o *options) status() *cobra.Command {
	var cluster string
	cmd := &cobra.Command{Use: "status", Short: "Check the saved and deployed revisions", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, args []string) error { return o.inspect(cmd, false, cluster) }}
	cmd.Flags().StringVar(&cluster, "cluster", "", "pinned Kubernetes target JSON for live checks")
	return cmd
}
func (o *options) doctor() *cobra.Command {
	var cluster string
	cmd := &cobra.Command{Use: "doctor", Short: "Check API readiness, replica budgets, workers and scanners", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, args []string) error {
		if endpoint, _ := cmd.Flags().GetString("alertmanager"); endpoint != "" {
			public, _ := cmd.Flags().GetBool("public")
			instance, _ := cmd.Flags().GetString("instance")
			if !public || !alertInstance.MatchString(instance) {
				return errors.New("set --public and a stable, non-secret --instance label for Alertmanager")
			}
		}
		return o.inspect(cmd, true, cluster)
	}}
	cmd.Flags().String("alertmanager", "", "send public probe alerts and a heartbeat to this Alertmanager origin")
	cmd.Flags().String("instance", "", "public installation label for Alertmanager")
	cmd.Flags().Bool("public", false, "contact the instance and configured TURN domains to check DNS, HTTPS, clock skew, discovery and enabled voice ports")
	cmd.Flags().StringVar(&cluster, "cluster", "", "pinned Kubernetes target JSON for live checks")
	return cmd
}

// A local checkpoint can propose a corrected first install. Only the leased
// cluster checkpoint can authorize it before the first storage write.
func (o *options) installCheckpoint(before *config.Deployment, target config.Deployment) (string, error) {
	if before != nil {
		if err := before.CheckInstall(target); err != nil {
			return "", err
		}
	}
	pending, err := config.ReadDeployment(o.path, true)
	if err != nil || pending == nil {
		return "", err
	}
	if before == nil && pending.Phase == "kubernetes" && pending.Profile == "production" {
		old := pending.Digest
		pending.Digest, pending.Revision, pending.Infisical = target.Digest, target.Revision, target.Infisical
		return old, pending.CheckInstall(target)
	}
	return "", pending.CheckInstall(target)
}

func (state *summary) checkDatabaseArchive(ctx context.Context, client *kubernetes.Client, path, digest string) {
	inventory, e := config.InstalledInventory(path, digest, nil)
	if e != nil {
		state.Issues = append(state.Issues, "Cannot verify database backup requirements without the installed inventory.")
	}
	for _, obj := range inventory {
		if obj["kind"] == "Cluster" {
			report, e := client.DatabaseArchive(ctx, obj)
			state.Archive = &report
			if e != nil {
				state.Issues = append(state.Issues, e.Error())
			} else if !report.Healthy() {
				state.Issues = append(state.Issues, "Check CloudNativePG archiving and the latest scheduled base backup before relying on point-in-time recovery.")
			}
			break
		}
	}
}
