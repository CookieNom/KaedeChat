package cli

import (
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/adoption"
	"github.com/CookieNom/KaedeChat/deploy/internal/backup"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
	"github.com/spf13/cobra"
)

func compatibleHandoff(m *release.Manifest, record adoption.Record) bool {
	digest := fmt.Sprintf("%x", sha256.Sum256([]byte(record.Release["migration_manifest"])))
	if m.MigrationSHA256 != digest {
		return false
	}
	if m.Source == record.Release["revision"] {
		return true
	}
	for _, path := range m.Paths {
		if path.Baseline == digest && path.Target == digest && len(path.Revisions) == 0 {
			return true
		}
	}
	return false
}

func adoptedTransition(previous, next *release.Manifest, current adoption.Record) error {
	record := current.Release
	if record["legacy_job_image"] == "" || record["version"] != previous.Version ||
		record["backend"] != previous.Images["backend"] || record["frontend"] != previous.Images["frontend"] {
		return errors.New("signed baseline differs from the adopted application")
	}
	if err := release.TransitionWithReporterChange(previous, next, false); err != nil {
		return err
	}
	if previous.MigrationSHA256 != next.MigrationSHA256 || !compatibleHandoff(next, current) {
		return errors.New("adopted updates require an unchanged migration baseline")
	}
	return nil
}

func (o *options) handoff(repeat bool) *cobra.Command {
	name, description := "first-signed", "Move the adopted application to a compatible signed image under maintenance"
	if repeat {
		name, description = "update-signed", "Update signed adopted application images without changing the legacy layout"
	}
	var from string
	var target, manifest, version, recipient, archive, identity, root string
	var maintenance bool
	cmd := &cobra.Command{Use: name, Short: description, Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, args []string) error {
		ctx := cmd.Context()
		d, err := config.ReadDeployment(o.path, false)
		if err != nil || !adoption.Adopted(d) || strings.HasPrefix(d.Version, "setup-signed-") != repeat {
			return errors.New("select an adopted manage.py release")
		}
		client, err := kubernetes.OpenTarget(ctx, target)
		if err != nil {
			return err
		}
		current, err := adoption.Read(o.path)
		if err != nil {
			return err
		}
		policy := release.Policy{Installer: installerVersion, TrustedRoot: root}
		m, err := release.Verify(ctx, manifest, version, policy)
		if err != nil {
			return err
		}
		schema, err := config.Schema()
		if err != nil {
			return err
		}
		if err = m.VerifyAsset("kaede.schema.json", schema); err != nil {
			return err
		}
		var previous *release.Manifest
		if repeat {
			if from == "" {
				return errors.New("provide --from-release for the installed signed version")
			}
			previous, err = release.VerifyInstalled(ctx, from, channelVersion(d.Version), policy)
			if err != nil {
				return err
			}
			if err = adoptedTransition(previous, m, current); err != nil {
				return err
			}
		} else if !compatibleHandoff(m, current) {
			return errors.New("no same-schema signed handoff for this source, review intermediate release requirements")
		}
		if _, err = adoption.Check(ctx, o.path, d, client); err != nil {
			return err
		}
		if !o.yes {
			return o.recoveryOutput(cmd, map[string]any{"source": d.Version, "target": m.Version, "maintenance": true, "migrations": 0, "storage_changes": 0})
		}
		if !maintenance || archive == "" || identity == "" {
			return errors.New("signed handoff needs --maintenance, --archive and --identity for offline verification")
		}
		if err = backup.CheckIdentity(o.path, recipient, identity); err != nil {
			return err
		}
		record := current.Release
		if !repeat {
			record["legacy_job_image"] = record["backend"]
		}
		record["backend"], record["frontend"] = m.Images["backend"], m.Images["frontend"]
		record["revision"], record["version"] = d.Revision, m.Version
		items, err := current.Items(client.Target().Namespace)
		if err != nil {
			return err
		}
		current.Inventory, err = kubernetes.Fingerprint(items)
		if err != nil {
			return err
		}
		record["inventory"] = current.Inventory
		prepare := func(context.Context) error {
			installed, err := config.ReadDeployment(o.path, false)
			if err != nil || installed == nil || *installed != *d {
				return config.ErrChanged
			}
			if previous != nil {
				if err := release.ObserveTransition(o.path, previous, m, false, policy); err != nil {
					return err
				}
				if previous.Withdrawn(m.Revoked) {
					cmd.PrintErrln("Warning: the installed release or an artifact was withdrawn.")
				}
				return nil
			}
			return release.Observe(o.path, m.Version, m)
		}
		receipt, err := backup.CreateWithHandoff(ctx, o.path, archive, recipient, backup.Offsite{}, false, client, prepare, func(op context.Context, saved backup.Receipt) error {
			verified, err := backup.Verify(saved.Path, identity)
			if err != nil || verified.SHA256 != saved.SHA256 || saved.Manifest.Deployment != *d {
				return errors.New("fresh recovery set failed verification, writers remain stopped")
			}
			d.Phase = name
			d.Digest = current.Inventory
			d.Version = "setup-signed-" + version
			if err = d.Record(o.path); err != nil {
				return err
			}
			return client.SignLegacy(op, items, record)
		})
		if err != nil {
			return err
		}
		err = config.WithSnapshot(o.path, func(s *config.Snapshot) error {
			if s.Revision != d.Revision {
				return config.ErrChanged
			}
			return client.WithLease(ctx, func(op context.Context) error {
				current.Baseline, err = client.InspectLegacy(op, items, record)
				if err != nil {
					return err
				}
				if err = adoption.SaveSigned(o.path, current); err != nil {
					return err
				}
				d.Phase = ""
				return d.Record(o.path)
			})
		})
		if err != nil {
			return err
		}
		return o.recoveryOutput(cmd, map[string]any{"version": version, "backup": receipt, "storage_changes": 0})
	}}
	if repeat {
		cmd.Flags().StringVar(&from, "from-release", "", "installed signed release manifest")
	}
	cmd.Flags().StringVar(&root, "trusted-root", "", "independent offline Sigstore trusted root")
	cmd.Flags().StringVar(&target, "cluster", "", "pinned Kubernetes target JSON")
	cmd.Flags().StringVar(&manifest, "release", "", "signed release manifest")
	cmd.Flags().StringVar(&version, "server-version", "", "expected stable version")
	cmd.Flags().StringVar(&recipient, "recipient", "", "age public recipient")
	cmd.Flags().StringVar(&identity, "identity", "", "offline age identity for fresh backup verification")
	cmd.Flags().StringVar(&archive, "archive", "", "new encrypted archive in a private directory")
	cmd.Flags().BoolVar(&maintenance, "maintenance", false, "stop all writers until verified handoff")
	return cmd
}
