package cli

import (
	"errors"

	"github.com/CookieNom/KaedeChat/deploy/internal/distribution"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
	"github.com/spf13/cobra"
)

func (o *options) images() *cobra.Command {
	root := &cobra.Command{Use: "images", Short: "Transfer a signed release and its multi-platform images"}
	for _, export := range []bool{true, false} {
		var bundle, manifest, version, mirrors, trust string
		var opts distribution.Options
		c := &cobra.Command{Args: cobra.NoArgs}
		flags := c.Flags()
		flags.BoolVar(&opts.IncludeInfra, "include-infra", false, "include and verify optional infrastructure helper and Pulumi tools")
		flags.StringVar(&bundle, "bundle", "", "offline release directory")
		flags.StringVar(&version, "server-version", "", "expected server version (X.Y.Z)")
		flags.StringVar(&mirrors, "mirrors", "", "operator-provided image repositories by release role (JSON)")
		flags.StringVar(&trust, "trusted-root", "", "independent Sigstore trusted root JSON")
		if export {
			c.Use = "export"
			c.Short = "Copy release assets and OCI layouts to a new directory"
			flags.StringVar(&manifest, "release", "", "path to release.json and adjacent release assets")
		} else {
			c.Use = "import"
			c.Short = "Verify a bundle and load Docker or copy into an explicit registry mirror"
			flags.BoolVar(&opts.VerifyOnly, "verify-only", false, "validate selected assets and images without changing Docker or a registry")
			flags.BoolVar(&opts.Docker, "docker", false, "load the containerd image store in the default Docker context")
		}
		c.RunE = func(cmd *cobra.Command, _ []string) error {
			if bundle == "" || version == "" {
				return errors.New("select --bundle and --server-version")
			}
			opts.Policy = release.Policy{Installer: installerVersion, TrustedRoot: trust}
			action := "verified"
			var m *release.Manifest
			var err error
			if export {
				if manifest == "" {
					return errors.New("select a signed --release")
				}
				action = "exported"
				m, err = distribution.Export(cmd.Context(), manifest, bundle, version, mirrors, opts)
			} else {
				if !opts.VerifyOnly && !o.yes {
					return errors.New("use --verify-only or review the default Docker context or mirror destinations and confirm with --yes")
				}
				if !opts.VerifyOnly {
					action = "imported"
				}
				m, err = distribution.Import(cmd.Context(), bundle, version, mirrors, opts)
			}
			if err != nil {
				return err
			}
			return o.recoveryOutput(cmd, map[string]any{"action": action, "version": m.Version, "images": len(m.Images), "assets": len(m.Artifacts)})
		}
		root.AddCommand(c)
	}
	return root
}
