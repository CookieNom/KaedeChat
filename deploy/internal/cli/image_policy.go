package cli

import (
	"encoding/json"
	"errors"

	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/CookieNom/KaedeChat/deploy/internal/platform"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
	"github.com/spf13/cobra"
)

func (o *options) imagePolicy() *cobra.Command {
	var cluster, namespace, controller, mode, path, version, prior, oldVersion, approval, root string
	var check bool
	cmd := &cobra.Command{Use: "image-policy", Short: "Render or review Kyverno verification of signed application images", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, _ []string) error {
		if mode != "audit" && mode != "enforce" {
			return errors.New("select audit or enforce")
		}
		if (prior == "") != (oldVersion == "") {
			return errors.New("pair --from-release with --from-version")
		}
		if (approval != "") != o.yes || approval != "" && (len(approval) != 64 || check) {
			return errors.New("use --approve DIGEST and --yes together only when applying a reviewed policy")
		}
		if (cluster == "") == (namespace == "") || cluster == "" && (check || approval != "" || controller != "") {
			return errors.New("use --namespace for rendering or --cluster for review, --check for live verification, --approve DIGEST --yes for application")
		}
		ctx := cmd.Context()
		policy := release.Policy{Installer: installerVersion, TrustedRoot: root}
		next, err := release.Verify(ctx, path, version, policy)
		if err != nil {
			return err
		}
		manifests := []*release.Manifest{next}
		if prior != "" {
			policy.Revoked = next.Revoked
			old, e := release.VerifyPolicySource(ctx, prior, oldVersion, policy)
			if e != nil {
				return e
			}
			if e = release.Transition(old, next, false); e != nil {
				return e
			}
			manifests = append(manifests, old)
		}
		if cluster == "" {
			component, e := platform.ImagePolicy(namespace, mode == "enforce", manifests...)
			if e != nil {
				return e
			}
			return json.NewEncoder(cmd.OutOrStdout()).Encode(component.Objects[0])
		}
		client, e := kubernetes.OpenTarget(ctx, cluster)
		if e != nil {
			return e
		}
		report, e := client.ImagePolicy(ctx, controller, mode == "enforce", check, approval, manifests...)
		if e != nil {
			return e
		}
		return o.recoveryOutput(cmd, struct {
			kubernetes.ComponentPlan
			Mode              string `json:"mode"`
			AdmissionVerified bool   `json:"admission_verified"`
		}{report, mode, check})
	}}
	f := cmd.Flags()
	f.StringVar(&cluster, "cluster", "", "pinned application cluster target")
	f.StringVar(&namespace, "namespace", "", "render only for this namespace")
	f.StringVar(&controller, "controller-namespace", "", "namespace of Kyverno "+platform.KyvernoVersion)
	f.StringVar(&mode, "mode", "audit", "audit or enforce")
	f.StringVar(&path, "release", "", "signed release manifest")
	f.StringVar(&version, "server-version", "", "expected server version")
	f.StringVar(&prior, "from-release", "", "previous compatible signed release manifest")
	f.StringVar(&oldVersion, "from-version", "", "previous server version")
	f.StringVar(&root, "trusted-root", "", "independent Sigstore trusted root JSON")
	f.StringVar(&approval, "approve", "", "reviewed policy digest")
	f.BoolVar(&check, "check", false, "exercise live admission with dry-run Pods")
	return cmd
}
