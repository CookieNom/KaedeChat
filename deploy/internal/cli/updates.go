package cli

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/adoption"
	"github.com/CookieNom/KaedeChat/deploy/internal/capacity"
	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
	"github.com/spf13/cobra"
	"github.com/spf13/pflag"
)

type updateOptions struct {
	mirror, hook, archive, identity string
	target                          targetFlags
	notify, auto                    bool
}

func channelVersion(installed string) string {
	return strings.TrimPrefix(installed, "setup-signed-")
}

func (o *options) updates() *cobra.Command {
	root := &cobra.Command{Use: "updates", Short: "Check the signed stable server channel"}
	for _, schedule := range []bool{false, true} {
		var u updateOptions
		var disable bool
		var interval string
		var jitter time.Duration
		c := &cobra.Command{Use: "check", Short: "Check signed metadata without installing by default", Args: cobra.NoArgs}
		u.target.bind(c)
		flags := c.Flags()
		for _, key := range []string{"server-version", "release", "local-images", "namespace"} {
			_ = flags.MarkHidden(key)
		}
		flags.StringVar(&u.mirror, "channel-dir", "", "offline mirror containing server-vX.Y.Z directories")
		flags.BoolVar(&u.notify, "notify", false, "send the local owner one notice per source revision")
		flags.BoolVar(&u.auto, "auto", false, "install compatible releases and notify for blocked releases")
		flags.StringVar(&u.archive, "backup", "", "recent verified recovery set for automatic installation")
		flags.StringVar(&u.identity, "identity", "", "private age identity path for recovery verification")
		flags.StringVar(&u.hook, "backup-hook", "", "operator-controlled absolute executable run before automatic upgrades")
		if schedule {
			c.Use = "schedule"
			c.Short = "Schedule checks with a Linux user timer, or disable them"
			flags.BoolVar(&disable, "disable", false, "stop scheduled checks")
			flags.StringVar(&interval, "interval", "1d", "6h, 12h, 1d or 1w")
			flags.DurationVar(&jitter, "jitter", 30*time.Minute, "maximum random delay")
		}
		c.RunE = func(cmd *cobra.Command, _ []string) error {
			if u.target.version != "" || u.target.manifest != "" || u.target.local != "" || u.target.namespace != "" {
				return errors.New("select a signed server channel instead of a deployment version")
			}
			if (schedule || u.notify || u.auto) && !o.yes {
				return errors.New("review the selected update mode and confirm with --yes")
			}
			if schedule && !disable && !u.notify && !u.auto {
				return errors.New("select --notify, --auto or --disable")
			}
			if disable && (u.auto || u.notify) {
				return errors.New("disable scheduling separately")
			}
			if !disable {
				if err := u.validate(); err != nil {
					return err
				}
			}
			if schedule {
				args := updateArgs(cmd, false)
				if !disable {
					d, err := config.ReadDeployment(o.path, false)
					if err != nil || d == nil || !release.Stable(channelVersion(d.Version)) || (d.Profile == "production") != (u.target.cluster != "") {
						return errors.New("select the installed release and --cluster for Production")
					}
				}
				timer, err := release.Schedule(cmd.Context(), o.path, args, interval, jitter, disable)
				if err != nil {
					return err
				}
				return o.timerOutput(cmd, map[string]any{"timer": timer, "disabled": disable, "automatic": u.auto}, !disable)
			}
			return o.checkUpdates(cmd, u)
		}
		root.AddCommand(c)
	}
	return root
}

func (u updateOptions) validate() error {
	if u.auto && (u.notify || u.archive == "" || u.identity == "") {
		return errors.New("choose --notify alone or --auto with --backup and --identity")
	}
	if !u.auto && (u.hook != "" || u.archive != "" || u.identity != "") {
		return errors.New("backup options require --auto")
	}
	for _, path := range []string{u.mirror, u.hook, u.archive, u.identity, u.target.cluster, u.target.platform, u.target.infisical, u.target.trustedRoot, u.target.mirrors} {
		if path != "" && !filepath.IsAbs(path) {
			return errors.New("use absolute paths for update checks")
		}
	}
	if u.mirror != "" {
		if err := release.IndependentMirrors(u.target.mirrors, u.mirror); err != nil {
			return err
		}
	}
	if u.mirror != "" && u.target.trustedRoot != "" {
		if err := release.Independent(u.target.trustedRoot, u.mirror); err != nil {
			return err
		}
	}
	if u.hook != "" {
		info, err := os.Lstat(u.hook)
		if err != nil || !info.Mode().IsRegular() || info.Mode().Perm()&0111 == 0 || info.Mode().Perm()&0022 != 0 {
			return errors.New("select an executable backup hook protected against group and public writes")
		}
	}
	return nil
}

func updateArgs(cmd *cobra.Command, transition bool) []string {
	var args []string
	cmd.LocalNonPersistentFlags().VisitAll(func(f *pflag.Flag) {
		if !f.Changed {
			return
		}
		switch f.Name {
		case "jitter", "interval", "disable":
			return
		case "backup-hook", "channel-dir", "notify":
			if transition {
				return
			}
		}
		args = append(args, "--"+f.Name+"="+f.Value.String())
	})
	return args
}

type updateNotice struct {
	Current     string   `json:"current_revision"`
	Version     string   `json:"version"`
	Revision    string   `json:"revision"`
	Maintenance string   `json:"maintenance"`
	Reasons     []string `json:"reasons,omitempty"`
}

// Keep the existing owner-notice wire format. The setup-signed version
// identifies the layout. An image-only switch requires downtime but has
// no schema or deployment changes.
func (n *updateNotice) adoptedReview(old, next *release.Manifest, current adoption.Record) error {
	n.Maintenance = "required"
	if adoptedTransition(old, next, current) == nil {
		n.Reasons = nil
		return errors.New("preview kaedectl migrate update-signed with --from-release before scheduling maintenance")
	}
	n.Reasons = []string{"deployment"}
	if old.MigrationSHA256 != next.MigrationSHA256 {
		n.Reasons = []string{"database"}
	}
	return errors.New("restore the adopted signed installation into a native target before switching versions")
}

func (n updateNotice) deliver(ctx context.Context, path, cluster string, d config.Deployment) error {
	data, err := json.Marshal(n)
	if err != nil {
		return err
	}
	if d.Profile == "community" {
		project, err := compose.Installed(path, d)
		if err != nil {
			return err
		}
		run := project.Command(ctx, "exec", "-T", "api", "kaede", "notify-update")
		run.Stdin = bytes.NewReader(data)
		return run.Run()
	}
	c, err := kubernetes.OpenTarget(ctx, cluster)
	if err != nil || c.Identity() != d.Project {
		return errors.New("notification target differs from installation")
	}
	return c.NotifyUpdate(ctx, d.Revision, d.Digest, data)
}

var errUpdateHeld = errors.New("automatic retry paused after a prior switch or rollback, review and retry manually with upgrade --yes")

// Reserve the version before switching so a crash or a successful fallback
// cannot trigger a loop. A successful update is already current, so its
// marker matters only if the operator later moves away from that version.
func (o *options) updateHold(version string, reserve bool) error {
	if !release.Stable(version) {
		return errors.New("invalid automatic update version")
	}
	path := filepath.Join(filepath.Dir(o.path), ".kaede", "state", "hold-"+version)
	if !reserve {
		_, err := os.Lstat(path)
		if os.IsNotExist(err) {
			return nil
		}
		if err != nil {
			return err
		}
		return errUpdateHeld
	}
	file, err := config.CreatePrivate(path)
	if os.IsExist(err) {
		return errUpdateHeld
	}
	if err != nil {
		return err
	}
	return errors.Join(file.Sync(), file.Close())
}

func (o *options) reserveSwitch(from, to string, rollback, auto bool) error {
	if rollback {
		to = from
	}
	err := o.updateHold(to, true)
	if !auto && errors.Is(err, errUpdateHeld) {
		return nil
	}
	return err
}

func (o *options) checkUpdates(cmd *cobra.Command, u updateOptions) error {
	ctx := cmd.Context()
	d, err := config.ReadDeployment(o.path, false)
	if err != nil || d == nil || !release.Stable(channelVersion(d.Version)) {
		return errors.New("select an installed stable release")
	}
	if (u.auto || u.notify) && (d.Profile == "production") != (u.target.cluster != "") {
		return errors.New("use --cluster only for Production")
	}
	currentVersion := channelVersion(d.Version)
	mirror := release.Mirror(u.mirror)
	version, err := mirror.Latest(ctx)
	if err != nil {
		return err
	}
	dir, err := os.MkdirTemp("", "kaede-channel-*")
	if err != nil {
		return err
	}
	defer os.RemoveAll(dir)
	next, path, err := mirror.FetchMetadata(ctx, dir, version, u.target.trustedRoot)
	if err != nil {
		return err
	}
	pending := false
	err = config.WithSnapshot(o.path, func(s *config.Snapshot) error {
		current, err := config.ReadDeployment(o.path, false)
		if err != nil || current == nil || *current != *d {
			return config.ErrChanged
		}
		operation, err := config.ReadDeployment(o.path, true)
		pending = err != nil || operation != nil || s.Revision != d.Revision || s.Modified()
		return release.Observe(o.path, currentVersion, next)
	})
	if err != nil {
		return err
	}
	if currentVersion == next.Version {
		return o.recoveryOutput(cmd, map[string]string{"state": "current", "version": version})
	}
	notice := updateNotice{Current: d.Version, Version: version, Revision: next.Source, Maintenance: "unknown", Reasons: []string{"unverified"}}
	policy := release.Policy{TrustedRoot: u.target.trustedRoot, Installer: installerVersion, Revoked: next.Revoked}
	old, from, block := mirror.FetchInstalled(ctx, dir, currentVersion, policy)
	if old != nil && old.Withdrawn(old.Revoked) {
		cmd.PrintErrln("Warning: the installed release or an artifact was withdrawn. Review the replacement promptly.")
	}
	if pending {
		block = errors.New("pending configuration changes or interrupted operation")
	}
	if block == nil {
		block = next.Check(policy)
	}
	if block == nil {
		transition := release.Transition
		if d.Profile == "community" || d.Version != currentVersion {
			transition = release.TransitionWithReporterChange
		}
		block = transition(old, next, false)
		if block != nil {
			notice.Maintenance = "required"
			notice.Reasons = []string{"deployment"}
			if old.MigrationSHA256 != next.MigrationSHA256 {
				notice.Reasons = []string{"database"}
			}
		} else {
			notice.Maintenance = "not_required"
			notice.Reasons = nil
		}
	}
	if block == nil && d.Version != currentVersion {
		current, err := adoption.Read(o.path)
		if err != nil {
			block = errors.New("cannot verify the adopted installation record")
			notice.Maintenance = "unknown"
			notice.Reasons = []string{"unverified"}
		} else {
			block = notice.adoptedReview(old, next, current)
		}
	} else if block == nil && d.Profile == "production" && u.target.platform == "" && capacity.Image(old.Images) != capacity.Image(next.Images) {
		block = errors.New("bundled capacity reporters require a supervised maintenance upgrade")
		notice.Maintenance = "required"
		notice.Reasons = []string{"infrastructure"}
	}
	if block == nil {
		block = release.Remap(u.target.mirrors, old, next)
		if block != nil {
			notice.Maintenance = "unknown"
			notice.Reasons = []string{"unverified"}
		}
	}
	if block == nil {
		// Check before invoking a backup hook. The transition itself
		// reserves the version exclusively under the installation lock.
		if block = o.updateHold(version, false); block != nil {
			notice.Maintenance = "unknown"
			notice.Reasons = nil
		}
	}
	installed := false
	if u.auto && block == nil {
		block = o.installUpdate(cmd, u, from, path, old, next)
		installed = block == nil
		if block != nil {
			notice.Maintenance = "unknown"
			notice.Reasons = []string{"unverified"}
		}
	}
	result := map[string]any{"release": notice, "installed": installed}
	if block != nil {
		result["review"] = block.Error()
	}
	if u.notify || u.auto && !installed {
		if err = notice.deliver(ctx, o.path, u.target.cluster, *d); err != nil {
			return errors.Join(block, errors.New("owner notification failed"))
		}
	}
	if u.auto && block != nil {
		return fmt.Errorf("automatic upgrade blocked for %s: %w", version, block)
	}
	return o.recoveryOutput(cmd, result)
}

func (o *options) installUpdate(cmd *cobra.Command, u updateOptions, from, path string, old, next *release.Manifest) error {
	if u.hook != "" {
		hook := exec.CommandContext(cmd.Context(), u.hook)
		hook.Dir = filepath.Dir(o.path)
		hook.Env = append(os.Environ(), "KAEDE_UPDATE_FROM="+old.Source, "KAEDE_UPDATE_TO="+next.Source, "KAEDE_ROOT="+hook.Dir)
		if hook.Run() != nil {
			return errors.New("backup hook failed")
		}
	}
	upgrade := o.transition(false)
	upgrade.SetContext(cmd.Context())
	upgrade.SetOut(io.Discard)
	args := append(updateArgs(cmd, true), "--from-release="+from, "--release="+path, "--server-version="+next.Version)
	if err := upgrade.ParseFlags(args); err != nil {
		return err
	}
	return upgrade.RunE(upgrade, nil)
}
