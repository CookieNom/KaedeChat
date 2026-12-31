package cli

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"sort"
	"strconv"
	"strings"
	"time"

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
		choice, err := u.Choose("Kaede Chat", "Choose how to get started.", "Set up a new instance", "Copy settings for a new site", "Migrate an existing site", "Exit")
		if err != nil || choice == 3 {
			return nil
		}
		if choice == 2 {
			cmd.Println("Keep the original installation in place. Review the migration steps in docs/operator.md.")
			cmd.Println("For setup.sh, run kaedectl migrate from-setup --help.")
			cmd.Println("For Docker Compose, run kaedectl migrate from-compose --help.")
			cmd.Println("For an encrypted backup, run kaedectl restore --help.")
			return nil
		}
		if choice == 0 {
			return o.start(cmd, u, "community", "")
		}
		path, err := u.Text("Import settings", "Path to .env or operator.env", "", false)
		if err != nil {
			return nil
		}
		target, err := u.Choose("Copy settings and credentials", "Use a new domain and empty storage. To keep data or federation identity, discard and choose migration.", "Discard", "Community (Docker Compose)", "Production (Kubernetes)")
		if err != nil || target == 0 {
			return nil
		}
		data, err := os.ReadFile(path)
		if err != nil {
			return errors.New("cannot read legacy configuration")
		}
		s, err := config.ImportLegacy(data, []string{"community", "production"}[target-1])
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
		var cluster string
		if s.Config.Profile == "production" {
			deployed, err := config.ReadDeployment(o.path, false)
			if err != nil {
				return err
			}
			if deployed != nil {
				cluster, err = u.Text("Kubernetes target", "Path to the cluster JSON used for deployment", "", false)
				if err != nil || cluster == "" {
					return nil
				}
			}
		}
		return o.inspect(cmd, true, cluster)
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
	installed, err := config.ReadDeployment(o.path, false)
	if err != nil {
		return err
	}
	if installed != nil && (installed.Revision != s.Revision || s.Modified()) {
		cmd.Println("Earlier changes are still pending deployment.")
	}
	u.PreviewReplicas = nil
	if installed != nil {
		u.PreviewReplicas = func(draft *config.Config) string {
			cluster, _ := cmd.Flags().GetString("cluster")
			if installed.Profile != "community" && cluster == "" {
				return "For a live preview, run kaedectl configure capacity --cluster with your target file."
			}
			ctx, cancel := context.WithTimeout(cmd.Context(), 45*time.Second)
			defer cancel()
			client, err := o.diagnostics(ctx, installed, cluster)
			if err == nil {
				if reader, ok := client.(interface {
					PreviewReplicas(context.Context, *config.Config) (json.RawMessage, error)
				}); ok {
					data, err := reader.PreviewReplicas(ctx, draft)
					if err == nil {
						return replicaPreview(data)
					}
				}
			}
			return "Preview unavailable. Check the installed API and proposed limits before saving."
		}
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
	cmd.Flags().String("cluster", "", "Kubernetes target file for an optional replica budget preview")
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

// Only show escaped, bounded peer-controlled fields in the operator terminal.
func replicaPreview(data []byte) string {
	var report struct {
		Media struct {
			Over *bool `json:"over_limit"`
		} `json:"remote_media"`
		Replicas struct {
			Messages *uint64 `json:"eligible_messages"`
			Staged   *uint64 `json:"eligible_staged"`
			Guilds   []struct {
				Name     string
				Domain   string
				ID       string  `json:"guild_id"`
				Messages *uint64 `json:"eligible_messages"`
				Staged   *uint64 `json:"eligible_staged"`
			} `json:"affected_guilds"`
		}
	}
	r := &report.Replicas
	if len(data) > 8<<20 || json.Unmarshal(data, &report) != nil || r.Messages == nil || r.Staged == nil {
		return "This API did not return an eviction preview. Check replica usage before saving."
	}
	lines := []string{fmt.Sprintf("Messages eligible for removal\n%d cached, %d staged", *r.Messages, *r.Staged)}
	if report.Media.Over == nil {
		lines = append(lines, "Remote media usage unavailable.")
	} else if *report.Media.Over {
		lines = append(lines, "Remote media exceeds the limit.\nCheck reservations and pending deletes.")
	}
	shown := 0
	for _, g := range r.Guilds {
		if g.Messages == nil || g.Staged == nil {
			continue
		}
		if shown == 6 {
			lines = append(lines, "More guilds listed in kaede replica-usage with these limits.")
			break
		}
		label := fmt.Sprintf("%.48s (%.20s@%.64s)", g.Name, g.ID, g.Domain)
		lines = append(lines, fmt.Sprintf("%s · %d cached, %d staged", strconv.QuoteToGraphic(label), *g.Messages, *g.Staged))
		shown++
	}
	return strings.Join(lines, "\n")
}
