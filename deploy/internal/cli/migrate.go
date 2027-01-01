package cli

import (
	"errors"
	"os"
	"path/filepath"

	"github.com/CookieNom/KaedeChat/deploy/internal/adoption"
	"github.com/CookieNom/KaedeChat/deploy/internal/backup"
	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
	"github.com/spf13/cobra"
)

func (o *options) migrate() *cobra.Command {
	root := &cobra.Command{Use: "migrate", Short: "Inspect an existing instance and transfer management or data"}
	var source, expected, nginx string
	var cloudflare bool
	check := &cobra.Command{Use: "check-nginx FILE", Short: "Compare a Kaede nginx site fragment with the bundled public routes and trusted proxy settings", Args: cobra.ExactArgs(1), RunE: func(cmd *cobra.Command, args []string) error {
		review, err := adoption.ReviewNginx(args[0], cloudflare)
		if err != nil {
			return err
		}
		if err = o.recoveryOutput(cmd, review); err != nil {
			return err
		}
		if len(review.Issues) > 0 {
			return errDiagnosticIssues
		}
		return nil
	}}
	check.Flags().BoolVar(&cloudflare, "cloudflare", false, "expect Cloudflare proxying on the chat host")
	root.AddCommand(check)
	var rehearsal, stopped bool
	fromSetup := &cobra.Command{Use: "from-setup", Short: "Check and adopt a matching setup.sh namespace without restarting it", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, args []string) error {
		if source == "" {
			return errors.New("select the deployed checkout with --source")
		}
		absolute, err := filepath.Abs(source)
		if err != nil {
			return err
		}
		if o.yes && !o.dry && (!rehearsal || !stopped) {
			return errors.New("confirm --rehearsal-verified and --old-updater-stopped before adoption")
		}
		var review *adoption.NginxReview
		if nginx != "" {
			review, err = adoption.ReviewNginx(nginx, cloudflare)
			if err != nil {
				return err
			}
		} else if cloudflare {
			return errors.New("supply --nginx FILE to review Cloudflare proxy settings")
		}
		report, err := adoption.FromSetup(cmd.Context(), absolute, o.path, expected, o.yes && !o.dry)
		if err != nil {
			return err
		}
		report.Nginx = review
		return o.recoveryOutput(cmd, report)
	}}
	fromSetup.Flags().StringVar(&nginx, "nginx", "", "review this host nginx site fragment without changing it")
	fromSetup.Flags().BoolVar(&cloudflare, "cloudflare", false, "expect Cloudflare proxying on the chat host")
	fromSetup.Flags().StringVar(&source, "source", "", "deployed checkout containing .env and .kaede-kubernetes.json")
	fromSetup.Flags().BoolVar(&o.dry, "dry-run", false, "inspect without adoption (default without --yes)")
	fromSetup.Flags().StringVar(&expected, "reviewed", "", "reviewed inventory fingerprint")
	fromSetup.Flags().BoolVar(&rehearsal, "rehearsal-verified", false, "confirm isolated rehearsal and recovery verification")
	fromSetup.Flags().BoolVar(&stopped, "old-updater-stopped", false, "confirm all old timer and cron entry points are disabled")
	for _, command := range []*cobra.Command{fromSetup, o.moveToKubernetes(), o.handoff(false), o.handoff(true), o.fromCompose()} {
		root.AddCommand(interruptible(command))
	}
	return root
}

func (o *options) moveToKubernetes() *cobra.Command {
	var f targetFlags
	var target, identity, archive, recipient string
	var maintenance bool
	cmd := &cobra.Command{Use: "compose-to-kubernetes", Short: "Stop a Community source and verify its recovery in a fresh isolated namespace", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, args []string) error {
		if !o.yes || !maintenance || f.cluster == "" || target == "" || identity == "" || archive == "" {
			return errors.New("select --cluster, --destination, --archive and --identity, then confirm --maintenance --yes")
		}
		if f.infisical != "" || f.platform != "" || f.namespace != "" || f.publicTLS || f.subnets != "" || f.gateway != "" || f.port != 0 {
			return errors.New("use only the pinned target and release for a private rehearsal")
		}
		client, err := kubernetes.OpenTarget(cmd.Context(), f.cluster)
		if err != nil {
			return err
		}
		var signed *release.Manifest
		opt := compose.Options{AllowLocalImages: f.local != ""}
		if opt.AllowLocalImages {
			opt.Images, err = f.images(cmd.Context())
		} else {
			signed, err = f.signedRelease(cmd.Context())
		}
		if err != nil {
			return err
		}
		abs, err := filepath.Abs(target)
		if err != nil {
			return err
		}
		if _, e := os.Lstat(filepath.Dir(abs)); !os.IsNotExist(e) {
			return errors.New("select a nonexistent destination directory")
		}
		if err = client.RequireNewNamespace(cmd.Context()); err != nil {
			return err
		}
		opt.ConfigPath = abs
		receipt, err := backup.MoveCommunity(cmd.Context(), o.path, archive, recipient, identity, signed, opt, client)
		if err != nil {
			return err
		}
		ns := client.Target().Namespace
		return o.recoveryOutput(cmd, map[string]any{"source": "stopped", "target": "isolated-verified", "namespace": ns, "receipt": receipt})
	}}
	f.bind(cmd)
	cmd.Flags().StringVar(&target, "destination", "", "new installation configuration filename")
	cmd.Flags().StringVar(&archive, "archive", "", "new encrypted archive in a private directory")
	cmd.Flags().StringVar(&identity, "identity", "", "offline age identity for the restore")
	cmd.Flags().StringVar(&recipient, "recipient", "", "age backup recipient")
	cmd.Flags().BoolVar(&maintenance, "maintenance", false, "stop source writers until supervised cutover")
	return cmd
}

func (o *options) fromCompose() *cobra.Command {
	var images targetFlags
	var project, archive, recipient, endpoint string
	cmd := &cobra.Command{Use: "from-compose EXPORT_DIRECTORY", Short: "Convert a checked legacy Compose export in disposable private volumes", Args: cobra.ExactArgs(1), RunE: func(cmd *cobra.Command, args []string) error {
		if !o.yes || archive == "" || project == "" || recipient == "" {
			return errors.New("supply --project, --recipient, --archive and --yes after stopping the legacy project")
		}
		if images.infisical != "" || images.cluster != "" || images.namespace != "" || images.platform != "" || images.publicTLS || images.port != 0 {
			return errors.New("conversion uses private Compose scratch volumes only")
		}
		refs, err := images.images(cmd.Context())
		if err != nil {
			return err
		}
		version := images.version
		if images.local != "" {
			version = "local"
		}
		receipt, err := backup.ConvertLegacy(cmd.Context(), args[0], project, archive, recipient, version, endpoint, compose.Options{Images: refs, AllowLocalImages: images.local != "", SubnetPool: images.subnets, DockerGateway: images.gateway})
		if err != nil {
			return err
		}
		return o.recoveryOutput(cmd, receipt)
	}}
	images.bind(cmd)
	cmd.Flags().StringVar(&endpoint, "copy-external-s3", "", "read all three stopped source buckets from this exact HTTPS endpoint")
	cmd.Flags().StringVar(&project, "project", "", "exact project name in backup.json")
	cmd.Flags().StringVar(&archive, "archive", "", "new encrypted archive filename")
	cmd.Flags().StringVar(&recipient, "recipient", "", "age public recipient")
	return cmd
}
