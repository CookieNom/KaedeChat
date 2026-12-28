package cli

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"

	"github.com/CookieNom/KaedeChat/deploy/internal/infra"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
	"github.com/spf13/cobra"
)

func (o *options) provider() *cobra.Command {
	parent := &cobra.Command{Use: "provider", Short: "List single-region infrastructure targets"}
	parent.AddCommand(&cobra.Command{Use: "list", Short: "List providers, prerequisites and potential charges", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, _ []string) error {
		if o.output == "json" {
			return json.NewEncoder(cmd.OutOrStdout()).Encode(infra.Providers)
		}
		for _, p := range infra.Providers {
			cmd.Printf("%-15s %s\n", p.ID, p.Name)
			if p.Charges != "" {
				cmd.Printf("                %s\n", p.Charges)
			}
		}
		return nil
	}})
	return parent
}
func (o *options) infra() *cobra.Command {
	parent := &cobra.Command{Use: "infra", Short: "Review and provision infrastructure independently of applications"}
	parent.AddCommand(interruptible(assignVMIDs()), o.k3sBackup(), o.k3sUnpack(), o.imagePolicy(), o.network(), o.discover(), o.component(false), o.component(true))
	for _, action := range []string{"plan", "apply"} {
		var file, bundle, manifest, version, approval, trustRoot string
		var live bool
		cmd := &cobra.Command{Use: action, Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, _ []string) error {
			data, err := os.ReadFile(file)
			if err != nil {
				return errors.New("provide a versioned infrastructure request and observations with --input")
			}
			var in infra.Input
			if err = infra.Decode(data, &in); err != nil {
				return err
			}
			plan, err := in.Review()
			if err != nil {
				return err
			}
			if len(plan.Blockers) == 0 && (live || action == "apply") {
				if in.Request.Stage == "inspect" {
					return errors.New("prepared clusters bypass Pulumi, use the application plan with --cluster")
				}
				if action == "apply" && (!o.yes || len(approval) != 64) {
					return errors.New("review a live infrastructure preview and pass --approve DIGEST and --yes")
				}
				if bundle == "" || manifest == "" || version == "" {
					return errors.New("provide --bundle, --release and --server-version")
				}
				m, err := verifyInfraRelease(cmd.Context(), manifest, version, bundle, trustRoot)
				if err != nil {
					return err
				}
				plan, err = infra.Execute(cmd.Context(), bundle, m, infra.Run{Input: in, Release: version, Approval: approval})
				if err != nil {
					return err
				}
			}
			if o.output == "json" {
				if len(plan.Blockers) > 0 {
					return fmt.Errorf("infrastructure blocked: %v", plan.Blockers)
				}
				return json.NewEncoder(cmd.OutOrStdout()).Encode(plan)
			}
			cmd.Printf("%s   %s   %d resources\n", plan.Provider, in.Request.Stage, plan.Resources)
			if vm := plan.Proxmox; vm != nil {
				cmd.Printf("Each VM uses %d %s cores, %d MiB RAM and a %d GiB %s disk on %s\n", vm.Cores, vm.CPUType, vm.MemoryMiB, vm.DiskGiB, vm.Interface, vm.Datastore)
			}
			if plan.Charges != "" {
				cmd.Printf("Potential charges include %s\n", plan.Charges)
			}
			for _, reason := range plan.Blockers {
				cmd.Println(reason)
			}
			if len(plan.Blockers) > 0 {
				return errors.New("prerequisite checks are incomplete")
			}
			if plan.Applied {
				cmd.Println("Infrastructure applied. Verify observed inventory before deploying.")
			}
			if live {
				cmd.Printf("Reviewed changes %v\nApproval digest %s\n", plan.Changes, plan.Digest)
			} else if !plan.Applied {
				cmd.Println("Offline assessment only. No provider requests were made.")
			}
			return nil
		}}
		cmd.Flags().StringVar(&file, "input", "", "versioned request and observed capabilities JSON")
		cmd.Flags().StringVar(&bundle, "bundle", "", "signed helper and pinned executable directory")
		cmd.Flags().StringVar(&trustRoot, "trusted-root", "", "independently provisioned Sigstore trust root for offline verification")
		cmd.Flags().StringVar(&manifest, "release", "", "signed release manifest")
		cmd.Flags().StringVar(&version, "server-version", "", "expected release version")
		if action == "plan" {
			cmd.Short = "Assess recorded capabilities offline or run a signed live preview"
			cmd.Flags().BoolVar(&live, "live", false, "preview against the selected provider and existing Pulumi stack")
		} else {
			cmd.Short = "Apply only the reviewed create-only plan"
			cmd.Flags().StringVar(&approval, "approve", "", "digest from infra plan --live")
		}
		parent.AddCommand(interruptible(cmd))
	}
	return parent
}

func verifyInfraRelease(ctx context.Context, manifest, version, bundle, root string) (*release.Manifest, error) {
	if root != "" {
		if err := release.Independent(root, bundle); err != nil {
			return nil, err
		}
	}
	return release.Verify(ctx, manifest, version, release.Policy{Installer: installerVersion, TrustedRoot: root})
}

func assignVMIDs() *cobra.Command {
	var file, out string
	cmd := &cobra.Command{Use: "assign-vm-ids", Short: "Save an initial Proxmox request with missing VM IDs filled in", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, args []string) error {
		if file == "" || out == "" {
			return errors.New("provide --input and a new --out file")
		}
		raw, err := os.ReadFile(file)
		if err != nil {
			return err
		}
		var in infra.Input
		if err = infra.Decode(raw, &in); err != nil {
			return err
		}
		resolved, err := in.AssignVMIDs(cmd.Context())
		if err != nil {
			return err
		}
		data, err := json.MarshalIndent(resolved, "", "  ")
		if err != nil {
			return err
		}
		f, err := os.OpenFile(out, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
		if err != nil {
			return err
		}
		_, err = f.Write(append(data, '\n'))
		if err == nil {
			err = f.Sync()
		}
		if e := f.Close(); err == nil {
			err = e
		}
		if err != nil {
			os.Remove(out)
		}
		return err
	}}
	cmd.Flags().StringVar(&file, "input", "", "Proxmox provisioning request")
	cmd.Flags().StringVar(&out, "out", "", "new request to reuse for planning, applying and retries")
	return cmd
}
