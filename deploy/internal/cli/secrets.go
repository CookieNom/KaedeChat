package cli

import (
	"encoding/json"
	"errors"
	"sort"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/CookieNom/KaedeChat/deploy/internal/render"
	"github.com/spf13/cobra"
)

func (o *options) secrets() *cobra.Command {
	root := &cobra.Command{Use: "secrets", Short: "Stage service credential changes or encrypt root recovery material"}
	for _, action := range []string{"generate", "rotate"} {
		var file string
		var dry, maintenance bool
		cmd := &cobra.Command{Use: action + " KEY", Short: "Prepare a new private credential revision", Args: cobra.ExactArgs(1), RunE: func(cmd *cobra.Command, args []string) error {
			s, err := config.Open(o.path)
			if err != nil {
				return err
			}
			if s.Modified() {
				return errors.New("save outstanding settings edits before changing credentials")
			}
			draft, change, err := s.PrepareSecret(args[0], file, action == "rotate")
			if err != nil {
				return err
			}
			if dry {
				if err := o.checkEdit(draft); err != nil {
					return err
				}
				if o.output == "json" {
					return json.NewEncoder(cmd.OutOrStdout()).Encode(change)
				}
				cmd.Printf("Affected services   %s\n", strings.Join(change.Roles, ", "))
				if change.Maintenance {
					cmd.Println("Coordinate consumers and the public edge during maintenance.")
				}
				cmd.Println("Deploy the new revision and verify service access before retiring prior credentials.")
				return nil
			}
			if change.Maintenance && !maintenance {
				return errors.New("coordinate service changes and acknowledge interruption with --maintenance")
			}
			return o.save(cmd, draft)
		}}
		cmd.Flags().BoolVar(&dry, "dry-run", false, "validate and review affected services without saving")
		if action == "rotate" {
			cmd.Example = "  kaedectl secrets rotate media-s3 --file PATH --dry-run"
			cmd.Flags().StringVar(&file, "file", "", "private replacement file for an external integration")
			cmd.Flags().BoolVar(&maintenance, "maintenance", false, "acknowledge coordinated restart requirements")
		}
		root.AddCommand(cmd)
	}
	var dest string
	export := &cobra.Command{Use: "export-root", Short: "Encrypt application, gateway and safety keys to the saved backup recipient", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, _ []string) error {
		if dest == "" || !o.yes {
			return errors.New("review the saved backup recipient and provide --destination and --yes")
		}
		return config.WithSnapshot(o.path, func(s *config.Snapshot) error {
			digest, err := s.ExportRoot(dest)
			if err != nil {
				return err
			}
			return o.recoveryOutput(cmd, map[string]any{"action": "Exported encrypted root material for", "config": o.path, "domain": s.Config.Domain, "profile": s.Config.Profile, "quarantined": len(s.Quarantine), "revision": s.Revision, "sha256": digest})
		})
	}}
	export.Flags().StringVar(&dest, "destination", "", "new file for the encrypted keys")
	var identity, digest string
	recoverRoot := &cobra.Command{Use: "recover-root ARCHIVE", Short: "Verify an offline root export or restore missing keys for the same saved revision", Args: cobra.ExactArgs(1), RunE: func(cmd *cobra.Command, args []string) error {
		if identity == "" || digest == "" || o.dry == o.yes {
			return errors.New("supply --identity, trusted --sha256 and either --dry-run or --yes on an offline installation copy")
		}
		missing, err := config.RecoverRoot(o.path, args[0], identity, digest, o.yes)
		if err != nil {
			return err
		}
		if missing == nil {
			missing = []string{}
		}
		return o.recoveryOutput(cmd, map[string]any{"verified": true, "missing_before": missing, "restored": o.yes && len(missing) > 0})
	}}
	recoverRoot.Flags().BoolVar(&o.dry, "dry-run", false, "verify the export and report missing keys without writing")
	recoverRoot.Flags().StringVar(&identity, "identity", "", "private offline age identity file")
	recoverRoot.Flags().StringVar(&digest, "sha256", "", "independently saved SHA-256 from export-root")
	root.AddCommand(export, recoverRoot, o.syncSecrets(), o.secretRoles())
	return root
}

func (o *options) syncSecrets() *cobra.Command {
	var f targetFlags
	cmd := &cobra.Command{Use: "sync", Short: "Check Infisical targets or create missing per-role syncs with --yes", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, _ []string) error {
		if f.cluster == "" || f.infisical == "" {
			return errors.New("provide --cluster and --infisical")
		}
		if o.yes && f.local != "" {
			return errors.New("select a signed release before creating role syncs")
		}
		spec, err := kubernetes.LoadInfisical(f.infisical)
		if err != nil {
			return err
		}
		f.infisical = ""
		return config.WithSnapshot(o.path, func(s *config.Snapshot) error {
			if s.Config.Profile != "production" {
				return errors.New("Infisical sync requires Production")
			}
			images, err := f.images(cmd.Context())
			if err != nil {
				return err
			}
			client, items, err := f.kubernetes(cmd.Context(), s, images)
			if err != nil {
				return err
			}
			report, err := client.Sync(cmd.Context(), spec, items, o.yes)
			if err != nil {
				return err
			}
			if o.output == "json" {
				return json.NewEncoder(cmd.OutOrStdout()).Encode(report)
			}
			for _, status := range report {
				cmd.Printf("%s   %s   %s   %s\n", status.Role, status.Revision, status.State, strings.Join(status.Keys, ", "))
			}
			cmd.Println("Only ready revisions can be deployed. Provider credentials and existing workloads remain untouched.")
			return nil
		})
	}}
	f.bind(cmd)
	return cmd
}

func (o *options) secretRoles() *cobra.Command {
	return &cobra.Command{Use: "roles", Short: "List the exact filenames expected in each Production credential folder", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, _ []string) error {
		s, err := config.Open(o.path)
		if err != nil {
			return err
		}
		if s.Config.Profile != "production" {
			return errors.New("Infisical roles require a Production installation")
		}
		list, err := render.KubernetesWithFiles(s, render.Options{Namespace: "offline"})
		if err != nil {
			return err
		}
		roles := map[string][]string{}
		var names []string
		for _, item := range list["items"].([]kubernetes.Object) {
			if item["kind"] != "Secret" {
				continue
			}
			name := item["metadata"].(kubernetes.Object)["name"].(string)
			role, _, ok := strings.Cut(name, "-credentials-")
			if !ok {
				continue
			}
			names = append(names, role)
			for key := range item["data"].(map[string]string) {
				roles[role] = append(roles[role], key)
			}
			sort.Strings(roles[role])
		}
		if o.output == "json" {
			return json.NewEncoder(cmd.OutOrStdout()).Encode(roles)
		}
		sort.Strings(names)
		for _, name := range names {
			cmd.Printf("%s   %s\n", name, strings.Join(roles[name], ", "))
		}
		return nil
	}}
}
