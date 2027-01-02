package cli

import (
	"errors"
	"github.com/CookieNom/KaedeChat/deploy/internal/backup"
	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/spf13/cobra"
)

func (o *options) cutover() *cobra.Command {
	var identity, sha string
	var fenced, acceptDataLoss bool
	var f targetFlags
	cmd := &cobra.Command{Use: "cutover ARCHIVE", Short: "Activate a verified restore after fencing the original instance", Args: cobra.ExactArgs(1), RunE: func(cmd *cobra.Command, args []string) error {
		if !o.yes || !fenced || identity == "" || sha == "" || f.local != "" || f.infisical != "" || f.platform != "" || f.publicTLS || f.port != 0 || f.namespace != "" || (f.cluster != "" && (f.subnets != "" || f.gateway != "")) {
			return errors.New("use the original signed release, target, --identity and --sha256 and confirm --source-fenced --yes")
		}
		ctx := cmd.Context()
		return config.WithSnapshot(o.path, func(s *config.Snapshot) error {
			check, err := backup.VerifyCutover(o.path, args[0], identity, sha, f.version, s, acceptDataLoss)
			if err != nil {
				return err
			}
			cmd.PrintErrln(check.Capture)
			d := check.Deployment
			if (d.Profile == "production") != (f.cluster != "") {
				return errors.New("use --cluster only for the restored Production namespace")
			}
			images, err := f.deploymentImages(ctx, o.path, &d, true)
			if err != nil {
				return err
			}
			opt := f.community(o.path, images)
			if f.cluster != "" {
				c, e := kubernetes.OpenTarget(ctx, f.cluster)
				if e != nil {
					return e
				}
				err = backup.CutoverKubernetes(ctx, s, check, opt, c)
			} else {
				if err = compose.CheckVersion(ctx); err != nil {
					return err
				}
				err = backup.CutoverCommunity(ctx, s, check, opt)
			}
			if err != nil {
				return err
			}
			return o.report(cmd, s, "Activated")
		})
	}}
	f.bind(cmd)
	cmd.Flags().StringVar(&identity, "identity", "", "private recovery identity file")
	cmd.Flags().StringVar(&sha, "sha256", "", "trusted ciphertext SHA-256 from the original receipt")
	cmd.Flags().BoolVar(&fenced, "source-fenced", false, "confirm all source writers and automatic restarts are disabled and no later writes exist unless accepting data loss")
	cmd.Flags().BoolVar(&acceptDataLoss, "accept-data-loss", false, "accept losing all writes since this backup when a final stopped capture is unavailable")
	return cmd
}
