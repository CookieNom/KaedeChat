package cli

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/backup"
	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/CookieNom/KaedeChat/deploy/internal/platform"
	"github.com/spf13/cobra"
)

func (o *options) recoveryOutput(cmd *cobra.Command, v any) error {
	enc := json.NewEncoder(cmd.OutOrStdout())
	if o.output == "text" {
		enc.SetIndent("", "  ")
	}
	return enc.Encode(v)
}

func (o *options) backup() *cobra.Command {
	root := &cobra.Command{Use: "backup", Short: "Manage age-encrypted recovery sets"}
	key := &cobra.Command{Use: "keygen NEW_OFFLINE_IDENTITY", Short: "Save a private identity offline and print only its public recipient", Args: cobra.ExactArgs(1), RunE: func(cmd *cobra.Command, args []string) error {
		if !o.yes {
			return errors.New("select a new offline identity file and confirm with --yes")
		}
		recipient, err := backup.Keygen(args[0])
		if err != nil {
			return err
		}
		return o.recoveryOutput(cmd, map[string]string{"recipient": recipient})
	}}
	var recipient, dir, identity, offsite, offsiteID, receiptKey, at, cluster string
	var maintenance, stopped bool
	var keep int
	create := &cobra.Command{Use: "create", Short: "Interrupt requests, drain writers and create an encrypted backup", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, args []string) error {
		if !o.yes || !maintenance {
			return errors.New("this stops traffic and writers until capture succeeds, confirm --maintenance --yes")
		}
		if offsite == "" && (receiptKey != "" || offsiteID != "") {
			return errors.New("offsite pins require --offsite-dir")
		}
		if keep < 0 || keep > 0 && (offsite == "" || stopped || dir != "") {
			return errors.New("positive --keep-local requires --offsite-dir, ordinary capture and the default archive directory")
		}
		path := dir
		if path == "" {
			path = filepath.Join(filepath.Dir(o.path), ".kaede", "backups")
			if err := os.Mkdir(path, 0700); err != nil && !os.IsExist(err) {
				return err
			}
		}
		name := backup.ArchiveName(time.Now(), keep > 0)
		var client *kubernetes.Client
		if cluster != "" {
			var err error
			client, err = kubernetes.OpenTarget(cmd.Context(), cluster)
			if err != nil {
				return err
			}
		}
		rec, err := backup.Create(cmd.Context(), o.path, filepath.Join(path, name), recipient, backup.Offsite{KeepLocal: keep, Directory: offsite, Identity: offsiteID, ReceiptKey: receiptKey}, stopped, client)
		if err != nil {
			return fmt.Errorf("%w. Check writer and edge status before resuming", err)
		}
		if err := o.recoveryOutput(cmd, rec); err != nil {
			return err
		}
		if len(rec.RestartWarnings) > 0 {
			return errDiagnosticIssues
		}
		return nil
	}}
	create.Flags().StringVar(&cluster, "cluster", "", "pinned Production target JSON")
	create.Flags().StringVar(&recipient, "recipient", "", "age public recipient override")
	create.Flags().BoolVar(&maintenance, "maintenance", false, "accept the maintenance interruption")
	create.Flags().BoolVar(&stopped, "stay-stopped", false, "keep writers stopped for a move or upgrade")
	create.Flags().StringVar(&dir, "directory", "", "existing private archive directory")
	create.Flags().StringVar(&receiptKey, "receipt-key", "", "expected offsite signing public key")
	create.Flags().StringVar(&offsiteID, "offsite-id", "", "expected filesystem and directory identity recorded by backup schedule")
	create.Flags().StringVar(&offsite, "offsite-dir", "", "copy into this existing independent mounted directory and verify read-back")
	verify := &cobra.Command{Use: "verify ARCHIVE", Short: "Decrypt and verify all recovery components without restoring", Args: cobra.ExactArgs(1), RunE: func(cmd *cobra.Command, args []string) error {
		var r backup.Receipt
		var err error
		if cmd.Flags().Changed("receipt-key") {
			r, err = backup.VerifySigned(args[0], identity, receiptKey)
		} else {
			r, err = backup.Verify(args[0], identity)
		}
		if err != nil {
			return err
		}
		return o.recoveryOutput(cmd, r)
	}}
	verify.Flags().StringVar(&receiptKey, "receipt-key", "", "authenticate the adjacent .sig with the independently saved public key")
	verify.Flags().StringVar(&identity, "identity", "", "private offline age identity file")
	list := &cobra.Command{Use: "list", Short: "List encrypted archives without decrypting them", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, args []string) error {
		if dir == "" {
			dir = filepath.Join(filepath.Dir(o.path), ".kaede", "backups")
		}
		files, err := backup.List(dir)
		if err != nil {
			return err
		}
		return o.recoveryOutput(cmd, files)
	}}
	list.Flags().StringVar(&dir, "directory", "", "archive directory")
	schedule := &cobra.Command{Use: "schedule", Short: "Install a daily systemd user timer with a maintenance interruption", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, args []string) error {
		if !o.yes || !maintenance {
			return errors.New("scheduled backups interrupt requests and uploads, confirm --maintenance --yes")
		}
		s, err := config.Open(o.path)
		if err != nil {
			return err
		}
		if (s.Config.Profile == "production") != (cluster != "") || s.Config.BackupRecipient == "" {
			return errors.New("save backup.recipient and select --cluster for Production")
		}
		if keep < 0 || keep > 0 && offsite == "" {
			return errors.New("positive --keep-local requires --offsite-dir")
		}
		target := backup.Offsite{KeepLocal: keep, Directory: offsite}
		if offsite != "" {
			target.ReceiptKey, err = backup.ReceiptPublicKey(o.path)
			if err != nil {
				return err
			}
		}
		name, err := backup.Schedule(cmd.Context(), o.path, at, target, cluster)
		if err != nil {
			return err
		}
		output := map[string]any{"timer": name, "maintenance": at}
		if target.ReceiptKey != "" {
			output["receipt_key"] = target.ReceiptKey
		}
		return o.timerOutput(cmd, output, true)
	}}
	schedule.Flags().StringVar(&cluster, "cluster", "", "pinned Production target JSON")
	schedule.Flags().StringVar(&at, "at", "", "local time in HH:MM")
	schedule.Flags().BoolVar(&maintenance, "maintenance", false, "accept daily service interruption")
	schedule.Flags().StringVar(&offsite, "offsite-dir", "", "existing independent mounted directory")
	for _, command := range []*cobra.Command{create, schedule} {
		// An unset shell variable must not silently disable a requested
		// independent copy or remove a timer's key or mount pin.
		command.PreRunE = func(cmd *cobra.Command, _ []string) error {
			for _, name := range []string{"offsite-dir", "offsite-id", "receipt-key"} {
				if flag := cmd.Flags().Lookup(name); flag != nil && flag.Changed && strings.TrimSpace(flag.Value.String()) == "" {
					return fmt.Errorf("--%s cannot be empty", name)
				}
			}
			return nil
		}
		command.Flags().IntVar(&keep, "keep-local", 0, "keep this many rotating local backups after verifying signed offsite copies (0 disables rotation)")
	}
	var fenced bool
	resume := &cobra.Command{Use: "resume-community", Short: "Restart previously active Community services after an interrupted backup or abandoned move", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, args []string) error {
		if !fenced || !o.yes {
			return errors.New("confirm that no destination can write with --destination-fenced --yes. Any previous move archive will cease to be final")
		}
		if err := backup.ResumeCommunity(cmd.Context(), o.path); err != nil {
			return err
		}
		return o.recoveryOutput(cmd, map[string]string{"source": "resumed", "warning": "Create a new final archive before moving again. Discard earlier cutover plans."})
	}}
	resume.Flags().BoolVar(&fenced, "destination-fenced", false, "confirm that every destination is isolated and cannot accept writes")
	restart := &cobra.Command{Use: "resume-kubernetes", Short: "Restore replicas after an interrupted ordinary Production backup", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, _ []string) error {
		if !o.yes || !fenced || cluster == "" {
			return errors.New("select --cluster and confirm no destination can write with --destination-fenced --yes")
		}
		client, err := kubernetes.OpenTarget(cmd.Context(), cluster)
		if err != nil {
			return err
		}
		if err := client.ResumeBackup(cmd.Context(), o.path); err != nil {
			return err
		}
		return o.recoveryOutput(cmd, map[string]string{"source": "resumed", "warning": "Create and verify a new backup."})
	}}
	restart.Flags().StringVar(&cluster, "cluster", "", "pinned Production target JSON")
	restart.Flags().BoolVar(&fenced, "destination-fenced", false, "confirm every destination is isolated and cannot accept writes")
	root.AddCommand(interruptible(restart), key, interruptible(create), verify, list, schedule, interruptible(resume), o.planPITR(), o.backupCheck())
	return root
}

func (o *options) restore() *cobra.Command {
	var identity, sha string
	var management bool
	var policy backup.RestorePolicy
	var f targetFlags
	cmd := &cobra.Command{Use: "restore ARCHIVE", Short: "Recover into a new isolated target without cutover", Args: cobra.ExactArgs(1), RunE: func(cmd *cobra.Command, args []string) error {
		if !o.yes || sha == "" || identity == "" || (f.cluster != "" && (f.subnets != "" || f.gateway != "" || f.publicTLS || f.port != 0)) || f.namespace != "" || (f.publicTLS && f.port != 0) {
			return errors.New("select a new isolated target, --identity, trusted --sha256, matching release and --yes")
		}
		if policy.MigrateSetup && (management || f.local != "" || f.platform != "" || f.infisical != "") {
			return errors.New("use --migrate-setup only for a new isolated restore with a signed release")
		}
		if management && (policy.RotateBundled || policy.RotateEvidence || policy.RotateApplication) {
			return errors.New("management recovery must retain existing credentials")
		}
		if management {
			if f.cluster == "" || f.platform != "" || f.infisical != "" || f.local != "" {
				return errors.New("management recovery requires the original bundled --cluster and signed release")
			}
			m, err := f.signedRelease(cmd.Context())
			if err != nil {
				return err
			}
			client, err := kubernetes.OpenTarget(cmd.Context(), f.cluster)
			if err != nil {
				return err
			}
			if err = backup.RecoverManagement(cmd.Context(), args[0], identity, sha, o.path, m, client); err != nil {
				return err
			}
			return o.recoveryOutput(cmd, map[string]string{"phase": "management-recovered", "project": client.Identity(), "config": o.path})
		}
		var images map[string]string
		var err error
		version := f.version
		if f.local != "" {
			version = "local"
			images, err = f.images(cmd.Context())
			if err != nil {
				return err
			}
		} else {
			m, e := f.signedRelease(cmd.Context())
			if e != nil {
				return e
			}
			policy.Signed, images = m, m.Images
		}
		var client *kubernetes.Client
		if f.cluster != "" {
			client, err = kubernetes.OpenTarget(cmd.Context(), f.cluster)
			if err != nil {
				return err
			}
		}
		if client == nil {
			if err := compose.CheckVersion(cmd.Context()); err != nil {
				return err
			}
		}
		name, err := backup.Restore(cmd.Context(), args[0], identity, sha, version, compose.Options{PublicTLS: f.publicTLS, EdgePort: f.port, Images: images, ConfigPath: o.path, AllowLocalImages: f.local != "", SubnetPool: f.subnets, DockerGateway: f.gateway}, client, policy)
		if err != nil {
			return err
		}
		return o.recoveryOutput(cmd, map[string]string{"project": name, "phase": "isolated-verified", "config": o.path})
	}}
	f.bind(cmd)
	cmd.Flags().BoolVar(&policy.RotateApplication, "rotate-application-key", false, "re-encrypt application secrets with a fresh key in the isolated destination")
	cmd.Flags().BoolVar(&policy.RotateEvidence, "rotate-evidence-key", false, "re-encrypt preserved evidence with a fresh key in the isolated destination")
	cmd.Flags().BoolVar(&policy.RotateBundled, "rotate-bundled-credentials", false, "generate fresh PostgreSQL, Dragonfly and Garage credentials on the isolated target")
	cmd.Flags().BoolVar(&policy.MigrateSetup, "migrate-setup", false, "apply a signed setup migration path to the isolated database copy")
	cmd.Flags().BoolVar(&management, "management-only", false, "rebuild local management state against the unchanged installed Kubernetes release")
	cmd.Flags().StringVar(&identity, "identity", "", "private offline age identity file")
	cmd.Flags().StringVar(&sha, "sha256", "", "trusted ciphertext SHA-256 from the backup receipt")
	return cmd
}

// Scheduling does not authorize changing the host's login policy.
func (o *options) timerOutput(cmd *cobra.Command, result map[string]any, enabled bool) error {
	if enabled {
		ctx, cancel := context.WithTimeout(cmd.Context(), 5*time.Second)
		defer cancel()
		uid := fmt.Sprint(os.Getuid())
		out, err := exec.CommandContext(ctx, "loginctl", "show-user", uid, "--property=Linger", "--value").Output()
		if err != nil || strings.TrimSpace(string(out)) != "yes" {
			result["warning"] = "The timer may stop after logout. To keep the user manager running, ask the host administrator to run loginctl enable-linger " + uid + "."
		}
	}
	return o.recoveryOutput(cmd, result)
}

// time.Parse normalizes out-of-range offsets and truncates sub-nanosecond
// digits. Require an exact PostgreSQL recovery boundary before parsing.
var recoveryTimestamp = regexp.MustCompile(`^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?(Z|[+-]([01][0-9]|2[0-3]):[0-5][0-9])$`)

func (o *options) planPITR() *cobra.Command {
	var f targetFlags
	var store, class, size, timestamp string
	cmd := &cobra.Command{Use: "plan-pitr", Short: "Render a database-only CloudNativePG recovery manifest without applying it", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, args []string) error {
		target, err := time.Parse(time.RFC3339Nano, timestamp)
		if err != nil || !recoveryTimestamp.MatchString(timestamp) || target.UTC().Year() < 1 || target.IsZero() || target.After(time.Now()) {
			return errors.New("select a past RFC3339 --target-time with at most microsecond precision")
		}
		images, err := f.images(cmd.Context())
		if err != nil {
			return err
		}
		manifest, err := platform.RecoveryCluster(f.namespace, store, class, size, images["cnpg-postgres"], target)
		if err != nil {
			return err
		}
		return o.recoveryOutput(cmd, manifest)
	}}
	f.bindImages(cmd)
	cmd.Flags().StringVar(&f.namespace, "namespace", "", "isolated recovery namespace")
	cmd.Flags().StringVar(&store, "object-store", "", "read-only Barman ObjectStore in the recovery namespace")
	cmd.Flags().StringVar(&class, "storage-class", "", "destination StorageClass")
	cmd.Flags().StringVar(&size, "size", "", "new database volume size in Gi or Ti")
	cmd.Flags().StringVar(&timestamp, "target-time", "", "recovery timestamp with explicit UTC offset (RFC3339)")
	return cmd
}
