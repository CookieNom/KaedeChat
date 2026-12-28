package cli

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"

	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/CookieNom/KaedeChat/deploy/internal/platform"
	"github.com/spf13/cobra"
)

func (o *options) discover() *cobra.Command {
	var target, provider, stack string
	cmd := &cobra.Command{Use: "discover", Short: "Read cluster observations without active probes or provisioning", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, _ []string) error {
		client, err := kubernetes.OpenTarget(cmd.Context(), target)
		if err != nil {
			return err
		}
		data, err := client.Discover(cmd.Context(), provider, stack)
		if err != nil {
			return err
		}
		return json.NewEncoder(cmd.OutOrStdout()).Encode(data)
	}}
	cmd.Flags().StringVar(&target, "cluster", "", "pinned Kubernetes target")
	cmd.Flags().StringVar(&provider, "provider", "kubernetes", "provider ID")
	cmd.Flags().StringVar(&stack, "stack", "", "target ID for observation records")
	return cmd
}
func (o *options) component(apply bool) *cobra.Command {
	var ha bool
	var target, bundle, manifest, version, name, componentVersion, approval, trustRoot string
	cmd := &cobra.Command{Use: "platform-plan", Short: "Check a signed shared component against its pinned cluster", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, _ []string) error {
		if apply && (!o.yes || len(approval) != 64) {
			return errors.New("review platform-plan first, then provide --approve DIGEST --yes")
		}
		asset, err := platform.Artifact(name, componentVersion, ha)
		if err != nil {
			return err
		}
		m, err := verifyInfraRelease(cmd.Context(), manifest, version, bundle, trustRoot)
		if err != nil {
			return err
		}
		data, err := os.ReadFile(filepath.Join(bundle, asset))
		if err != nil || m.VerifyAsset(asset, data) != nil {
			return errors.New("selected component is unavailable or unverified")
		}
		client, err := kubernetes.OpenTarget(cmd.Context(), target)
		if err != nil {
			return err
		}
		component, err := platform.ParseComponent(name, componentVersion, client.Target().Namespace, data)
		if err != nil {
			return err
		}
		report, err := client.Component(cmd.Context(), component, approval)
		if err != nil {
			return err
		}
		if o.output == "json" {
			return json.NewEncoder(cmd.OutOrStdout()).Encode(report)
		}
		cmd.Printf("%s %s on %s / %s\n", report.Component, report.Version, report.ClusterUID, report.Namespace)
		for _, change := range report.Changes {
			cmd.Printf("%s %s/%s\n", change.Action, change.Kind, change.Name)
		}
		if report.Applied {
			cmd.Println("Shared component applied.")
		} else {
			cmd.Printf("Approval digest %s\n", report.Digest)
		}
		return nil
	}}
	cmd.Flags().StringVar(&target, "cluster", "", "pinned component target and namespace")
	cmd.Flags().BoolVar(&ha, "ha", false, "select the signed two-replica CloudNativePG controller")
	cmd.Flags().StringVar(&bundle, "bundle", "", "directory containing signed component manifests")
	cmd.Flags().StringVar(&trustRoot, "trusted-root", "", "independently provisioned Sigstore trust root for offline verification")
	cmd.Flags().StringVar(&manifest, "release", "", "signed release manifest")
	cmd.Flags().StringVar(&version, "server-version", "", "expected release version")
	cmd.Flags().StringVar(&name, "component", "", "shared component ID")
	cmd.Flags().StringVar(&componentVersion, "component-version", "", "exact component version")
	if apply {
		cmd.Use = "platform-apply"
		cmd.Short = "Apply a reviewed shared component"
		cmd.Flags().StringVar(&approval, "approve", "", "approved platform-plan digest")
	}
	return cmd
}
