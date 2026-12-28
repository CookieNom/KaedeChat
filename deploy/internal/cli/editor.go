package cli

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"sort"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/tui"
	"github.com/spf13/cobra"
)

func (o *options) ui(cmd *cobra.Command) *tui.UI {
	if o.nonInteractive || o.output != "text" {
		return nil
	}
	return tui.New(cmd.Context(), cmd.InOrStdin(), cmd.OutOrStdout(), o.plain)
}
func (o *options) home(cmd *cobra.Command, _ []string) error {
	u := o.ui(cmd)
	if u == nil {
		if o.output == "json" {
			return errors.New("specify a command for JSON output")
		}
		return cmd.Help()
	}
	if _, err := os.Lstat(o.path); os.IsNotExist(err) {
		choice, err := u.Choose("Kaede Chat", "Choose how to get started.", "Set up a new instance", "Import an existing installation", "Exit")
		if err != nil || choice == 2 {
			return nil
		}
		if choice == 0 {
			return o.start(cmd, u, "community", "")
		}
		path, err := u.Text("Import settings", "Select a legacy .env or operator.env file. The source file stays in place.", "", false)
		if err != nil {
			return nil
		}
		target, err := u.Choose("Import target", "The existing identity and keys will be preserved.", "Community   Docker Compose", "Production   Kubernetes", "Discard")
		if err != nil || target == 2 {
			return nil
		}
		data, err := os.ReadFile(path)
		if err != nil {
			return errors.New("cannot read legacy configuration")
		}
		s, err := config.ImportLegacy(data, []string{"community", "production"}[target])
		if err != nil {
			return err
		}
		if len(s.Quarantine) > 0 {
			cmd.Printf("%d unrecognized settings require review and will be isolated.\n", len(s.Quarantine))
		}
		return o.edit(cmd, u, s, "")
	}
	s, err := config.Open(o.path)
	if err != nil {
		return err
	}
	if err = o.inspect(cmd, false, ""); err != nil {
		return err
	}
	action, err := u.Choose(s.Config.Domain+"   "+s.Config.Profile, "Review your installation or manage its configuration.", "Configure", "Review changes", "Run diagnostics", "Exit")
	if err != nil {
		return nil
	}
	switch action {
	case 0:
		return o.edit(cmd, u, s, "")
	case 1:
		return o.showSettings(cmd, s)
	case 2:
		return o.inspect(cmd, true, "")
	}
	return nil
}
func (o *options) start(cmd *cobra.Command, u *tui.UI, profile, domain string) error {
	if _, err := os.Lstat(o.path); err == nil {
		if o.brokerFile != "" {
			return errors.New("broker changes require migration and recovery planning")
		}
		choice, err := u.Choose("Instance already configured", "The domain and existing credentials will be preserved.", "Configure this installation", "Exit")
		if err != nil || choice != 0 {
			return nil
		}
		s, err := config.Open(o.path)
		if err != nil {
			return err
		}
		return o.edit(cmd, u, s, "")
	} else if !os.IsNotExist(err) {
		return err
	}
	if o.brokerFile != "" {
		cmd.Println("This new Production instance will use the external broker credentials from the private file.")
	}
	s, err := u.Setup(o.path, profile, domain, o.dry)
	if err == nil && o.brokerFile != "" {
		err = s.SupplyBroker(o.brokerFile)
	}
	return o.finish(cmd, s, err)
}
func (o *options) finish(cmd *cobra.Command, s *config.Snapshot, err error) error {
	if errors.Is(err, tui.ErrCancel) {
		cmd.Println("Discarded changes.")
		return nil
	}
	if err != nil {
		return err
	}
	if o.dry {
		if err := o.checkEdit(s); err != nil {
			return err
		}
		return o.report(cmd, s, "Preview")
	}
	if err = s.SaveChecked(o.path, o.checkEdit); err != nil {
		return err
	}
	if err = o.report(cmd, s, "Saved"); err != nil {
		return err
	}
	cmd.Println("Next, review the release with kaedectl plan. Services are unchanged.")
	return nil
}
func (o *options) edit(cmd *cobra.Command, u *tui.UI, s *config.Snapshot, section string) error {
	if d, err := config.ReadDeployment(o.path, false); err != nil {
		return err
	} else if d != nil && (d.Revision != s.Revision || s.Modified()) {
		cmd.Println("Earlier changes are still pending deployment.")
	}
	for {
		edited, err := u.Edit(s, o.path, section, o.dry)
		err = o.finish(cmd, edited, err)
		if !errors.Is(err, config.ErrChanged) {
			return err
		}
		choice, err := u.Choose("Installation changed", "Another edit was saved. Reloading discards your unsaved changes.", "Reload settings", "Exit without saving")
		if err != nil || choice != 0 {
			return nil
		}
		s, err = config.Open(o.path)
		if err != nil {
			return err
		}
	}
}
func (o *options) configure() *cobra.Command {
	cmd := &cobra.Command{Use: "configure [section]", Short: "Review and edit settings", Long: "Review and edit settings without changing running services.\n\nAvailable sections include " + strings.Join(tui.Sections(), ", ") + ".", Args: cobra.MaximumNArgs(1), ValidArgs: tui.Sections(), RunE: func(cmd *cobra.Command, args []string) error {
		s, err := config.Open(o.path)
		if err != nil {
			return err
		}
		section := ""
		if len(args) > 0 {
			section = args[0]
		}
		if ui := o.ui(cmd); ui != nil {
			return o.edit(cmd, ui, s, section)
		}
		if o.dry {
			return o.showSettings(cmd, s)
		}
		return errors.New("configure requires an interactive terminal, use config set for automation")
	}}
	cmd.Flags().BoolVar(&o.dry, "dry-run", false, "review without saving")
	return cmd
}
func (o *options) show() *cobra.Command {
	return &cobra.Command{Use: "show", Short: "Show settings without credential values", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, args []string) error {
		s, err := config.Open(o.path)
		if err != nil {
			return err
		}
		return o.showSettings(cmd, s)
	}}
}
func (o *options) showSettings(cmd *cobra.Command, s *config.Snapshot) error {
	if err := s.ValidateFeatures(); err != nil {
		return err
	}
	visible := map[string]any{"domain": s.Config.Domain, "profile": s.Config.Profile, "revision": s.Revision, "modified": s.Modified(), "credentials_configured": len(s.Config.Credentials), "quarantined": len(s.Quarantine)}
	for path, kind := range config.PublicFields() {
		// Avoid printing arbitrary user-supplied strings, including legacy URLs.
		if kind == "string" {
			continue
		}
		if value, ok := s.Config.FieldValue(path); ok {
			visible[path] = value
		}
	}
	if o.output == "text" {
		keys := make([]string, 0, len(visible))
		for key := range visible {
			keys = append(keys, key)
		}
		sort.Strings(keys)
		for _, key := range keys {
			cmd.Printf("%-32s  %v\n", key, visible[key])
		}
		return nil
	}
	data, err := json.MarshalIndent(visible, "", "  ")
	if err != nil {
		return err
	}
	_, err = fmt.Fprintln(cmd.OutOrStdout(), string(data))
	return err
}

func (o *options) secret() *cobra.Command {
	var file string
	cmd := &cobra.Command{Use: "credential KEY --file PATH", Short: "Set an integration credential from a private file", Args: cobra.ExactArgs(1), RunE: func(cmd *cobra.Command, args []string) error {
		if file == "" {
			return errors.New("provide a protected credential file with --file")
		}
		s, err := config.Open(o.path)
		if err != nil {
			return err
		}
		if err = s.SupplyCredential(args[0], file); err != nil {
			return err
		}
		return o.save(cmd, s)
	}}
	cmd.Flags().StringVar(&file, "file", "", "private file containing the exact credential bytes")
	return cmd
}
