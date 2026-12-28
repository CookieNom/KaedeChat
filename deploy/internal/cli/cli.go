// Package cli exposes the same offline configuration operations to operators and scripts.
package cli

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/spf13/cobra"
)

type options struct {
	path, output, brokerFile string
	nonInteractive, yes      bool
	plain, dry               bool
}

// Let operations fence writers, release leases and persist recovery state on
// terminal loss or shutdown. Interactive commands retain normal signal handling.
func interruptible(cmd *cobra.Command) *cobra.Command {
	run := cmd.RunE
	cmd.RunE = func(cmd *cobra.Command, args []string) error {
		ctx, stop := signal.NotifyContext(cmd.Context(), os.Interrupt, syscall.SIGTERM, syscall.SIGHUP)
		defer stop()
		cmd.SetContext(ctx)
		return run(cmd, args)
	}
	return cmd
}

func Run(args []string, stdout, stderr io.Writer) int {
	var o options
	root := &cobra.Command{
		Use: "kaedectl", Short: "Install and manage Kaede Chat",
		SilenceErrors: true, SilenceUsage: true,
		PersistentPreRunE: func(cmd *cobra.Command, _ []string) error {
			if o.output != "text" && o.output != "json" {
				return errors.New("choose text or json for --output")
			}
			path, err := filepath.Abs(o.path)
			if err != nil {
				return errors.New("cannot resolve installation path")
			}
			o.path = path
			return nil
		},
	}
	root.Args = cobra.NoArgs
	root.RunE = o.home
	root.SetArgs(args)
	root.SetOut(stdout)
	root.SetErr(stderr)
	root.SetFlagErrorFunc(func(*cobra.Command, error) error { return errors.New("invalid flags, see --help") })
	root.PersistentFlags().StringVar(&o.path, "config", "kaede.yaml", "installation configuration path")
	root.PersistentFlags().StringVar(&o.output, "output", "text", "text or json")
	root.PersistentFlags().BoolVar(&o.nonInteractive, "non-interactive", false, "never prompt")
	root.PersistentFlags().BoolVar(&o.yes, "yes", false, "confirm validated changes")
	root.PersistentFlags().BoolVar(&o.plain, "plain", false, "use line prompts without terminal controls")
	root.AddCommand(o.initialize(), o.configuration(), o.plan(), o.configure())
	root.AddCommand(interruptible(o.deploy()), o.status(), o.doctor())
	root.AddCommand(interruptible(o.transition(false)), interruptible(o.transition(true)), o.updates())
	root.AddCommand(o.backup(), interruptible(o.restore()), interruptible(o.cutover()), o.migrate())
	root.AddCommand(o.provider(), o.infra())
	root.AddCommand(o.secrets())
	root.AddCommand(o.images())
	root.AddCommand(o.dev())
	root.AddCommand(o.logs(), o.support())
	if cmd, err := root.ExecuteC(); err != nil {
		if errors.Is(err, errDiagnosticIssues) {
			return 1
		}
		code := 2
		if cmd != nil {
			code = exitCode(cmd.Name(), o.path, err)
		}
		if o.output == "json" {
			_ = json.NewEncoder(stdout).Encode(map[string]any{"error": err.Error(), "exit_code": code})
		} else {
			fmt.Fprintln(stderr, err)
		}
		return code
	}
	return 0
}

func exitCode(command, path string, cause error) int {
	switch {
	case errors.Is(cause, config.ErrRecovery):
		return 6
	case errors.Is(cause, config.ErrRestored):
		return 5
	case errors.Is(cause, config.ErrPreflight):
		return 3
	}
	switch command {
	case "deploy", "cutover", "upgrade", "rollback", "first-signed", "update-signed":
		pending, err := config.ReadDeployment(path, true)
		if err != nil {
			return 6
		}
		if pending != nil {
			if command == "cutover" && pending.Phase == "isolated-verified" {
				// No consumers started. Input errors leave the verified target reusable.
				return 2
			}
			switch pending.Phase {
			case "preflight":
				return 3
			case "storage", "edge", "kubernetes":
				return 4
			default:
				return 6
			}
		}
	}
	return 2
}

func (o *options) report(cmd *cobra.Command, s *config.Snapshot, action string) error {
	if o.output == "json" {
		return json.NewEncoder(cmd.OutOrStdout()).Encode(map[string]any{"action": action, "config": o.path, "domain": s.Config.Domain, "profile": s.Config.Profile, "quarantined": len(s.Quarantine)})
	}
	cmd.Printf("%s %s (%s) at %s\n", action, s.Config.Domain, s.Config.Profile, o.path)
	if len(s.Quarantine) > 0 {
		cmd.Printf("%d unrecognized settings were isolated for review.\n", len(s.Quarantine))
	}
	return nil
}

func (o *options) save(cmd *cobra.Command, s *config.Snapshot) error {
	if err := s.ValidateFeatures(); err != nil {
		return err
	}
	if o.dry {
		if err := o.checkEdit(s); err != nil {
			return err
		}
		return o.showSettings(cmd, s)
	}
	if !o.yes {
		return errors.New("review the installation path and pass --yes to save")
	}
	if err := s.SaveChecked(o.path, o.checkEdit); err != nil {
		return err
	}
	return o.report(cmd, s, "Saved")
}

func (o *options) initialize() *cobra.Command {
	var profile, domain string
	cmd := &cobra.Command{Use: "init", Short: "Create a new installation without deploying", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			if ui := o.ui(cmd); ui != nil && (!o.yes || domain == "") {
				return o.start(cmd, ui, profile, domain)
			}
			if domain == "" {
				return errors.New("provide the instance domain with --domain")
			}
			s, err := config.New(profile, domain)
			if err == nil && o.brokerFile != "" {
				err = s.SupplyBroker(o.brokerFile)
			}
			if err != nil {
				return err
			}
			return o.save(cmd, s)
		}}
	cmd.Flags().BoolVar(&o.dry, "dry-run", false, "review without saving")
	cmd.Flags().StringVar(&o.brokerFile, "broker-file", "", "private rediss URL file for a new Production HA installation")
	cmd.Flags().StringVar(&profile, "profile", "community", "community or production")
	cmd.Flags().StringVar(&domain, "domain", "", "public instance domain")
	return cmd
}

func (o *options) configuration() *cobra.Command {
	parent := &cobra.Command{Use: "config", Short: "Manage installation settings offline"}
	var profile string
	var settingsOnly bool
	imp := &cobra.Command{Use: "import FILE", Short: "Copy legacy settings and credentials for a new instance with an empty database", Args: cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			if !o.dry && !settingsOnly {
				return errors.New("config import copies settings and credentials only. To retain data and federation identity, use migrate or restore. For a new instance with separate storage and domain, confirm --settings-only")
			}
			if profile == "" {
				return errors.New("choose the destination with --profile")
			}
			data, err := os.ReadFile(args[0])
			if err != nil {
				return errors.New("cannot read legacy environment file")
			}
			s, err := config.ImportLegacy(data, profile)
			if err != nil {
				return err
			}
			return o.save(cmd, s)
		}}
	imp.Flags().StringVar(&profile, "profile", "", "community or production")
	imp.Flags().BoolVar(&settingsOnly, "settings-only", false, "accept a new instance without existing data or federation identity")
	parent.PersistentFlags().BoolVar(&o.dry, "dry-run", false, "preview edits without saving")
	parent.AddCommand(&cobra.Command{Use: "discard", Short: "Return saved settings to the deployed revision without restarting services", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			if !o.yes && !o.dry {
				return errors.New("review with --dry-run and confirm discarding pending settings with --yes")
			}
			target, err := config.DiscardEdits(o.path, o.dry)
			if err != nil {
				return err
			}
			if o.dry {
				return o.showSettings(cmd, target)
			}
			return o.report(cmd, target, "Restored deployed settings for")
		}})
	parent.AddCommand(imp, o.show(), o.secret(), &cobra.Command{Use: "validate", Short: "Check configuration and credential references", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			s, err := config.Open(o.path)
			if err != nil {
				return err
			}
			if err = s.ValidateFeatures(); err != nil {
				return err
			}
			return o.report(cmd, s, "Validated")
		}}, &cobra.Command{Use: "save", Short: "Validate manual edits and save a revision without deploying", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			s, err := config.Open(o.path)
			if err != nil {
				return err
			}
			return o.save(cmd, s)
		}}, &cobra.Command{Use: "set FIELD VALUE", Short: "Update a public setting using a YAML scalar", Args: cobra.ExactArgs(2),
		RunE: func(cmd *cobra.Command, args []string) error {
			s, err := config.Open(o.path)
			if err != nil {
				return err
			}
			if err = s.Config.Set(args[0], args[1]); err != nil {
				return err
			}
			return o.save(cmd, s)
		}}, &cobra.Command{Use: "schema", Short: "Print the editor JSON schema", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			data, err := config.Schema()
			if err != nil {
				return err
			}
			_, err = cmd.OutOrStdout().Write(data)
			return err
		}})
	return parent
}
