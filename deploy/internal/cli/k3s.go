package cli

import (
	"errors"

	"github.com/CookieNom/KaedeChat/deploy/internal/backup"
	"github.com/spf13/cobra"
)

func (o *options) k3sBackup() *cobra.Command {
	var recipient string
	cmd := &cobra.Command{Use: "backup-k3s NEW_OFFSITE_ARCHIVE", Short: "Encrypt the local K3s datastore and matching server token together", Args: cobra.ExactArgs(1), RunE: func(cmd *cobra.Command, args []string) error {
		if !o.yes {
			return errors.New("confirm the source server and separate offsite mount with --yes")
		}
		receipt, err := backup.BackupK3s(cmd.Context(), args[0], recipient)
		if err != nil {
			return err
		}
		return o.recoveryOutput(cmd, receipt)
	}}
	cmd.Flags().StringVar(&recipient, "recipient", "", "offline age public recipient")
	return cmd
}

func (o *options) k3sUnpack() *cobra.Command {
	var identity, digest string
	cmd := &cobra.Command{Use: "unpack-k3s ARCHIVE NEW_DIRECTORY", Short: "Verify and stage a K3s backup without starting a server", Args: cobra.ExactArgs(2), RunE: func(cmd *cobra.Command, args []string) error {
		if !o.yes {
			return errors.New("confirm a private recovery destination with --yes")
		}
		kind, err := backup.UnpackK3s(args[0], identity, digest, args[1])
		if err != nil {
			return err
		}
		return o.recoveryOutput(cmd, map[string]string{"datastore": kind, "directory": args[1]})
	}}
	cmd.Flags().StringVar(&identity, "identity", "", "offline age identity file")
	cmd.Flags().StringVar(&digest, "sha256", "", "trusted digest from the backup receipt")
	return cmd
}
