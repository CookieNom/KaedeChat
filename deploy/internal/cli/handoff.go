package cli

import (
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"maps"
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
	var maintenance, resume bool
	cmd := &cobra.Command{Use: name, Short: description, Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, args []string) error {
		ctx := cmd.Context()
		d, err := config.ReadDeployment(o.path, false)
		if err != nil || !adoption.Adopted(d) || !resume && strings.HasPrefix(d.Version, "setup-signed-") != repeat {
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
		if resume {
			if !o.yes || !maintenance || archive == "" || identity == "" {
				return errors.New("resume needs --maintenance, the original --archive, --identity and --yes")
			}
			saved, err := backup.Verify(archive, identity)
			if err != nil {
				return err
			}
			if err = finishHandoff(ctx, o.path, name, client, m, saved); err != nil {
				return err
			}
			return o.recoveryOutput(cmd, map[string]any{"version": version, "resumed": true, "storage_changes": 0})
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
		items, err := signedItems(&current, client.Target().Namespace, d.Revision, m)
		if err != nil {
			return err
		}
		record := current.Release
		prepare := func(op context.Context) error {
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
			} else if err := release.Observe(o.path, m.Version, m); err != nil {
				return err
			}
			return client.CheckImages(op, items, map[string]string{"backend": m.Images["backend"], "frontend": m.Images["frontend"]})
		}
		receipt, err := backup.CreateWithHandoff(ctx, o.path, archive, recipient, backup.Offsite{}, false, client, prepare, func(op context.Context, saved backup.Receipt) error {
			verified, err := backup.Verify(saved.Path, identity)
			if err != nil || verified.SHA256 != saved.SHA256 || saved.Manifest.Deployment != *d {
				return errors.New("fresh recovery set failed verification, writers remain stopped")
			}
			uid, err := client.NamespaceUID(op)
			if err != nil {
				return err
			}
			d.NamespaceUID = uid
			d.ArchiveSHA256 = saved.SHA256
			d.HandoffSHA256 = m.Digest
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
		if err = finishHandoff(ctx, o.path, name, client, m, receipt); err != nil {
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
	cmd.Flags().BoolVar(&resume, "resume", false, "verify an already active signed handoff and finish only the local record")
	cmd.Flags().BoolVar(&maintenance, "maintenance", false, "stop all writers until verified handoff")
	return cmd
}

func signedItems(current *adoption.Record, namespace, revision string, m *release.Manifest) ([]kubernetes.Object, error) {
	record := current.Release
	if record["backend"] == "" || record["frontend"] == "" {
		return nil, errors.New("missing adopted application images")
	}
	if record["legacy_job_image"] == "" {
		record["legacy_job_image"] = record["backend"]
	}
	record["backend"], record["frontend"] = m.Images["backend"], m.Images["frontend"]
	record["revision"], record["version"] = revision, m.Version
	items, err := current.Items(namespace)
	if err != nil {
		return nil, err
	}
	current.Inventory, err = kubernetes.Fingerprint(items)
	if err != nil {
		return nil, err
	}
	record["inventory"] = current.Inventory
	return items, nil
}

// The operation marker is durable before any live image changes. A crash may
// leave either local file already updated. Neither is sufficient evidence of
// a completed rollout without independent checks under the cluster lease.
func handoffTarget(name, project, uid, revision string, installed, pending *config.Deployment, saved backup.Receipt, m *release.Manifest, inventory string) (config.Deployment, error) {
	source := saved.Manifest.Deployment
	final := source
	final.Version = "setup-signed-" + m.Version
	final.Digest = inventory
	expected := final
	expected.Phase = name
	expected.NamespaceUID = uid
	expected.ArchiveSHA256 = saved.SHA256
	expected.HandoffSHA256 = m.Digest
	if !adoption.Adopted(&source) || source.Profile != "production" || source.Project != project || source.Revision != revision ||
		(name == "update-signed") != strings.HasPrefix(source.Version, "setup-signed-") ||
		uid == "" || m.Digest == "" || saved.SHA256 == "" || installed == nil || pending == nil || *pending != expected || (*installed != source && *installed != final) {
		return config.Deployment{}, errors.New("archive, namespace or signed handoff differs from the interrupted operation")
	}
	return final, nil
}

func finishHandoff(ctx context.Context, path, name string, client *kubernetes.Client, m *release.Manifest, saved backup.Receipt) error {
	return config.WithSnapshot(path, func(s *config.Snapshot) error {
		installed, err := config.ReadDeployment(path, false)
		if err != nil {
			return err
		}
		pending, err := config.ReadDeployment(path, true)
		if err != nil {
			return err
		}
		current, err := adoption.Read(path)
		if err != nil {
			return err
		}
		if saved.Manifest.Domain != s.Config.Domain || pending == nil || (current.Inventory != saved.Manifest.Deployment.Digest && current.Inventory != pending.Digest) {
			return config.ErrChanged
		}
		items, err := signedItems(&current, client.Target().Namespace, s.Revision, m)
		if err != nil {
			return err
		}
		if pending.Project != client.Identity() {
			return config.ErrChanged
		}
		return client.WithLease(ctx, func(op context.Context) error {
			uid, err := client.NamespaceUID(op)
			if err != nil {
				return err
			}
			final, err := handoffTarget(name, client.Identity(), uid, s.Revision, installed, pending, saved, m, current.Inventory)
			if err != nil {
				return err
			}
			live, err := client.Release(op)
			if err != nil || !maps.Equal(live, current.Release) {
				return errors.New("signed release has not fully switched, inspect workloads under maintenance")
			}
			baseline, err := client.InspectLegacy(op, items, live)
			if err != nil {
				return err
			}
			if !maps.Equal(baseline.Bindings, current.Baseline.Bindings) {
				return errors.New("adopted volume bindings changed during handoff")
			}
			if checked, err := client.NamespaceUID(op); err != nil || checked != uid {
				return config.ErrChanged
			}
			current.Baseline = baseline
			if err = adoption.SaveSigned(path, current); err != nil {
				return err
			}
			return final.Record(path)
		})
	})
}
