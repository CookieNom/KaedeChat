package cli

import (
	"context"
	"errors"
	"path/filepath"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/backup"
	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
	"github.com/spf13/cobra"
)

func (o *options) transition(rollback bool) *cobra.Command {
	var f targetFlags
	var from, archive, identity string
	var auto, maintenance, resume, preview bool
	var recipient string
	name := "upgrade"
	if rollback {
		name = "rollback"
	}
	cmd := &cobra.Command{Use: name, Short: "Switch between verified compatible application releases", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, args []string) error {
		if preview && (o.yes || auto || resume) {
			return errors.New("review without --yes, --auto or --resume")
		}
		if (!preview && ((!o.yes && !auto) || archive == "" || identity == "")) || f.local != "" || from == "" || f.manifest == "" {
			return errors.New("require signed --from-release and --release, --server-version, --backup, --identity and confirmation")
		}
		if resume && (maintenance || auto || !o.yes) {
			return errors.New("resume requires manual --yes for an interrupted online transition")
		}
		if maintenance && auto {
			return errors.New("maintenance requires manual confirmation")
		}
		if !maintenance && recipient != "" {
			return errors.New("--recipient requires --maintenance")
		}
		if err := release.IndependentMirrors(f.mirrors, filepath.Dir(from), filepath.Dir(f.manifest)); err != nil {
			return err
		}
		ctx := cmd.Context()
		return config.WithSnapshot(o.path, func(s *config.Snapshot) error {
			d, err := config.ReadDeployment(o.path, false)
			if err != nil || d == nil || d.Revision != s.Revision || d.Profile != s.Config.Profile {
				return errors.New("switch releases from the unchanged installed configuration")
			}
			pending, err := config.ReadDeployment(o.path, true)
			if err != nil {
				return err
			}
			if resume != (pending != nil) {
				return errors.New("use --resume only for the same interrupted online transition")
			}
			if pending != nil && pending.Version != f.version {
				return config.ErrRecovery
			}
			policy := release.Policy{Installer: installerVersion, TrustedRoot: f.trustedRoot}
			old, err := release.VerifyInstalled(ctx, from, d.Version, policy)
			if err != nil {
				return err
			}
			next, err := release.Verify(ctx, f.manifest, f.version, policy)
			if err != nil {
				return err
			}
			observe := release.ObserveTransition
			if pending != nil && pending.OnlineReleaseSHA256 != "" {
				if pending.Phase != "application" && pending.Phase != "online-migration" {
					return config.ErrRecovery
				}
				policy.ResumeSHA256 = pending.OnlineReleaseSHA256
			}
			if preview {
				observe = release.PreviewTransition
			}
			if err = observe(o.path, old, next, rollback, policy); err != nil {
				return err
			}
			if old.Withdrawn(old.Revoked) || old.Withdrawn(next.Revoked) {
				cmd.PrintErrln("Warning: the installed release or an artifact was withdrawn. Only the verified destination is eligible for installation.")
			}
			transition := release.Transition
			if maintenance {
				transition = release.MaintenanceTransition
			} else if d.Profile == "community" {
				transition = release.TransitionWithReporterChange
			}
			if err = transition(old, next, rollback); err != nil {
				return err
			}
			if err = release.Remap(f.mirrors, old, next); err != nil {
				return err
			}
			schema, err := config.Schema()
			if err != nil || next.VerifyAsset("kaede.schema.json", schema) != nil {
				return errors.New("installer settings metadata mismatch")
			}
			baseline, err := old.Baseline(from)
			if err != nil {
				return err
			}
			verifyRecovery := func(target *config.Deployment) error {
				if !maintenance {
					receipt, err := backup.Verify(archive, identity)
					if err != nil {
						return errors.New("cannot verify the online transition recovery set")
					}
					now := time.Now()
					if err := bindOnlineBackup(receipt, *d, target, pending, s.Config.Domain, now, rollback); err != nil {
						return err
					}
					target.OnlineReleaseSHA256 = release.TransitionPin(old, next, rollback)
					if now.Sub(receipt.Manifest.Created) > 24*time.Hour {
						cmd.PrintErrln("Warning: resuming with the original verified backup, now over 24 hours old. Take a new backup after recovery.")
					}
				}
				return o.reserveSwitch(old.Version, next.Version, rollback, auto)
			}
			after := *d
			after.Version = next.Version
			if d.Profile == "community" {
				if f.cluster != "" || f.namespace != "" || f.platform != "" || f.infisical != "" {
					return errors.New("Kubernetes options cannot apply to Community")
				}
				previous, err := compose.Installed(o.path, *d)
				if err != nil {
					return err
				}
				if preview {
					target, err := previous.PreviewImages(old.Images, next.Images, maintenance)
					if err != nil {
						return err
					}
					return o.previewSwitch(cmd, old, next, rollback, maintenance, composeRoles(previous.YAML), composeRoles(target.YAML))
				}
				if err := compose.CheckVersion(cmd.Context()); err != nil {
					return err
				}
				stage := previous.StageApplication
				if maintenance {
					stage = previous.StageMaintenance
				}
				target, err := stage(old.Images, next.Images)
				if err != nil {
					return err
				}
				after.Digest = target.Digest
				if err = verifyRecovery(&after); err != nil {
					return err
				}
				if maintenance {
					m := compose.Maintenance{Source: old, Target: next, Previous: previous, Desired: target, Before: *d, After: after, Baseline: baseline, Rollback: rollback}
					if err = backup.MaintainCommunity(ctx, s, o.path, archive, recipient, identity, m); err != nil {
						return err
					}
					return o.report(cmd, s, "Deployed")
				}
				if pending != nil {
					after.Phase = pending.Phase
				}
				if err = target.Upgrade(ctx, o.path, previous, *d, after, next, baseline, rollback); err != nil {
					return err
				}
			} else {
				if err = f.pinMapping(d); err != nil {
					return err
				}
				if f.mapping != d.Infisical {
					return errors.New("change Infisical bindings separately from release upgrades")
				}
				client, items, err := f.kubernetes(ctx, s, old.Images)
				if err != nil {
					return err
				}
				if client == nil || client.Identity() != d.Project {
					return errors.New("select the previously installed cluster and namespace")
				}
				// Only an explicit native release transition can cross a renderer
				// change. Automatic or externally bound transitions still require
				// exact reproduction of the installed mounts and pod templates.
				if auto || d.Infisical != "" {
					if hash, e := kubernetes.Fingerprint(items); e != nil || hash != d.Digest {
						return errors.New("installed renderer changed, review the release transition and credential bindings")
					}
				}
				items, err = config.InstalledInventory(o.path, d.Digest, items)
				if err != nil {
					return err
				}
				previousHash, err := kubernetes.Fingerprint(items)
				if err != nil || previousHash != d.Digest {
					return errors.New("previous release inventory mismatch")
				}
				_, desired, err := f.kubernetes(ctx, s, next.Images)
				if err != nil {
					return err
				}
				if preview {
					return o.previewSwitch(cmd, old, next, rollback, maintenance, clusterRoles(items), clusterRoles(desired))
				}
				after.Digest, err = kubernetes.Fingerprint(desired)
				if err != nil {
					return err
				}
				if err = verifyRecovery(&after); err != nil {
					return err
				}
				if err = config.SaveInventory(o.path, d.Digest, items); err != nil {
					return err
				}
				if err = config.SaveInventory(o.path, after.Digest, desired); err != nil {
					return err
				}
				if maintenance {
					m := kubernetes.Maintenance{Previous: items, Desired: desired, Before: *d, After: after, Source: old, Target: next, Baseline: baseline, Rollback: rollback}
					if err = backup.Maintain(ctx, s, o.path, archive, recipient, identity, client, m); err != nil {
						return err
					}
					return o.report(cmd, s, "Deployed")
				}
				if pending != nil {
					after.Phase = pending.Phase
				}
				if err = client.Upgrade(ctx, items, desired, *d, after, next, kubernetes.UpgradeOptions{Baseline: baseline, Rollback: rollback, PreviousScanner: old.Images["clamav"]}, func(op context.Context, state config.Deployment) error {
					if err := op.Err(); err != nil {
						return err
					}
					return state.Record(o.path)
				}); err != nil {
					return err
				}
			}
			return o.report(cmd, s, "Deployed")
		})
	}}
	f.bind(cmd)
	cmd.Flags().BoolVar(&preview, "dry-run", false, "compare signed workload images and credentials without switching or checking a backup")
	cmd.Flags().BoolVar(&resume, "resume", false, "retry the exact interrupted online migration or application switch")
	cmd.Flags().BoolVar(&maintenance, "maintenance", false, "stop writers and verify a fresh recovery set before a reviewed upgrade")
	cmd.Flags().StringVar(&recipient, "recipient", "", "age recipient for a new maintenance backup")
	cmd.Flags().StringVar(&from, "from-release", "", "installed release.json with its signed channel and migrations.json")
	cmd.Flags().StringVar(&archive, "backup", "", "recent recovery set or a new destination with --maintenance")
	cmd.Flags().StringVar(&identity, "identity", "", "private recovery identity file")
	if !rollback {
		cmd.Flags().BoolVar(&auto, "auto", false, "apply only compatible signed upgrades")
	}
	return cmd
}

func currentBackup(m backup.Manifest, installed config.Deployment, domain string, now time.Time) bool {
	age := now.Sub(m.Created)
	return m.Deployment == installed && m.Domain == domain && age >= 0 && age <= 24*time.Hour
}

// A compatible application rollback can reuse the pre-upgrade recovery
// set if its entire deployment record matches the signed rollback target.
func transitionBackup(m backup.Manifest, installed, target config.Deployment, domain string, now time.Time, rollback bool) bool {
	return currentBackup(m, installed, domain, now) || (rollback && currentBackup(m, target, domain, now))
}

// Ordinary backups are fenced while the switch is pending. Check freshness
// at admission, never advance that timestamp on retries, and keep legacy
// checkpoints on the original 24-hour rule until a fresh set is verified.
func bindOnlineBackup(receipt backup.Receipt, installed config.Deployment, target *config.Deployment, pending *config.Deployment, domain string, now time.Time, rollback bool) error {
	start := now
	if pending != nil {
		checkpoint := *pending
		// ObserveTransition has already matched both signed release files.
		checkpoint.OnlineReleaseSHA256 = ""
		checkpoint.OnlineBackupSHA256, checkpoint.OnlineStartedNS = "", 0
		if err := checkResume(&checkpoint, *target, rollback); err != nil {
			return err
		}
		if pending.OnlineBackupSHA256 != "" || pending.OnlineStartedNS != 0 {
			start = time.Unix(0, pending.OnlineStartedNS)
			if pending.OnlineStartedNS <= 0 || start.After(now) || pending.OnlineBackupSHA256 != receipt.SHA256 {
				return errors.New("resume requires the original verified online backup and a valid start time")
			}
		}
	}
	if len(receipt.SHA256) != 64 || !transitionBackup(receipt.Manifest, installed, *target, domain, start, rollback) {
		return errors.New("verify a matching recovery set created within 24 hours before the switch")
	}
	target.OnlineBackupSHA256, target.OnlineStartedNS = receipt.SHA256, start.UnixNano()
	return nil
}

// The target is independently reconstructed from the verified releases,
// current installation and immutable settings. Never clear an unrelated fence.
func checkResume(pending *config.Deployment, target config.Deployment, rollback bool) error {
	if pending == nil {
		return nil
	}
	switch pending.Phase {
	case "online-migration":
		if rollback {
			return config.ErrRecovery
		}
	case "application":
		// Migration has already completed.
	default:
		return config.ErrRecovery
	}
	target.Phase = pending.Phase
	if *pending != target {
		return config.ErrRecovery
	}
	return nil
}
