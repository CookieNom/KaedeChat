package cli

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"slices"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/development"
	"github.com/spf13/cobra"
)

func (o *options) dev() *cobra.Command {
	root := &cobra.Command{Use: "dev", Short: "Work with this checkout's development cluster"}
	var pair, cnpg bool
	var env string
	f := root.PersistentFlags()
	f.BoolVar(&pair, "federation", false, "use the isolated alpha and beta namespaces")
	f.BoolVar(&cnpg, "cnpg", false, "use the opt-in single-node development CNPG cluster")
	f.StringVar(&env, "env-file", "", "explicit single-instance development environment")
	var service, namespace string
	var retain []string
	var acceptance, noReload bool
	for _, op := range []string{"metadata", "render", "build-image", "prepare-db", "migrate-db"} {
		cmd := &cobra.Command{Use: op, Args: cobra.NoArgs}
		switch op {
		case "metadata":
			cmd.Short = "Print Tilt cluster identity and namespaces"
		case "render":
			cmd.Short = "Write the private Kubernetes List for Tilt"
			cmd.Flags().BoolVar(&acceptance, "acceptance", false, "read a disposable CI fixture from stdin")
			cmd.Flags().BoolVar(&noReload, "no-reload", false, "disable source reload")
			cmd.Flags().StringSliceVar(&retain, "retain-postgres", nil, "verified migrated namespaces retaining their stopped StatefulSet")
		case "build-image":
			cmd.Short = "Build a Tilt development image and verify its k3d import"
			cmd.Flags().StringVar(&service, "service", "", "backend, frontend or clamav")
		case "prepare-db":
			cmd.Short = "Check for migrated databases and prepare an optional development controller"
		case "migrate-db":
			cmd.Short = "Copy an idle development database into a new CNPG cluster"
			cmd.Flags().StringVar(&namespace, "namespace", "", "exact source development namespace")
		}
		cmd.RunE = func(cmd *cobra.Command, _ []string) error {
			encode := json.NewEncoder(cmd.OutOrStdout()).Encode
			if acceptance {
				if cnpg || pair || env != "" || len(retain) > 0 {
					return errors.New("acceptance uses only an explicit fixture")
				}
				list, err := development.Acceptance(cmd.InOrStdin())
				if err != nil {
					return err
				}
				return encode(list)
			}
			checkout, err := development.Open(".", pair)
			if err != nil {
				return err
			}
			switch op {
			case "metadata":
				return encode(checkout)
			case "render":
				for _, ns := range retain {
					if !cnpg || !slices.Contains(checkout.Namespaces, ns) {
						return errors.New("invalid migrated namespace")
					}
				}
				list, e := checkout.Render(env, !noReload, cnpg, retain)
				if e != nil {
					return e
				}
				return encode(list)
			case "build-image":
				return checkout.Build(cmd.Context(), service, os.Getenv("EXPECTED_REF"), cmd.ErrOrStderr())
			case "prepare-db":
				if cnpg && !o.yes {
					return errors.New("confirm the development controller installation with --yes")
				}
				retained, e := checkout.Prepare(cmd.Context(), cnpg)
				if e != nil {
					return e
				}
				fmt.Fprintln(cmd.OutOrStdout(), strings.Join(retained, ","))
				return nil
			case "migrate-db":
				if !o.yes {
					return errors.New("quiesce the selected development namespace and confirm with --yes")
				}
				return checkout.Migrate(cmd.Context(), namespace, env)
			}
			return errors.New("unknown development command")
		}
		root.AddCommand(cmd)
	}
	return root
}
