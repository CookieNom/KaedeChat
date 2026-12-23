package cli

import (
	"encoding/json"
	"errors"
	"fmt"

	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/spf13/cobra"
)

func (o *options) deploy() *cobra.Command {
	var f targetFlags
	cmd := &cobra.Command{Use: "deploy", Short: "Deploy a reviewed configuration", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, args []string) error {
		if !o.yes {
			return errors.New("review kaedectl plan and confirm with --yes")
		}
		return config.WithSnapshot(o.path, func(s *config.Snapshot) error {
			f.publicTLS = f.publicTLS || s.Config.PublicTLS
			images, err := f.images(cmd.Context())
			if err != nil {
				return err
			}
			if s.Config.Profile != "community" {
				return errors.New("Kubernetes rollout requires a pinned cluster and release inventory")
			}
			if f.cluster != "" || f.namespace != "" {
				return errors.New("Kubernetes options cannot apply to Community")
			}
			project, err := compose.Stage(s, compose.Options{ConfigPath: o.path, Images: images, SubnetPool: f.subnets, PublicTLS: f.publicTLS, EdgePort: f.port, DockerGateway: f.gateway, AllowLocalImages: f.local != ""})
			if err != nil {
				return err
			}
			version := f.version
			if f.local != "" {
				version = "local"
			}
			d := config.Deployment{Revision: s.Revision, Profile: s.Config.Profile, Version: version, Digest: project.Digest, Project: project.Name}
			if err = project.Install(cmd.Context(), o.path, d, f.local != ""); err != nil {
				return err
			}
			return o.report(cmd, s, "Deployed")
		})
	}}
	f.bind(cmd)
	return cmd
}

type summary struct {
	Domain     string                     `json:"domain"`
	Profile    string                     `json:"profile"`
	Saved      string                     `json:"saved_revision"`
	Deployment *config.Deployment         `json:"deployed"`
	Operation  *config.Deployment         `json:"interrupted"`
	Pending    bool                       `json:"pending_changes"`
	Ready      *bool                      `json:"api_ready,omitempty"`
	Checks     map[string]json.RawMessage `json:"checks,omitempty"`
	Issues     []string                   `json:"issues,omitempty"`
}

func (o *options) inspect(cmd *cobra.Command, diagnose bool) error {
	s, err := config.Open(o.path)
	if err != nil {
		return err
	}
	state := summary{Domain: s.Config.Domain, Profile: s.Config.Profile, Saved: s.Revision}
	state.Deployment, err = config.ReadDeployment(o.path, false)
	if err != nil {
		return err
	}
	state.Operation, err = config.ReadDeployment(o.path, true)
	if err != nil {
		return err
	}
	d := state.Deployment
	state.Pending = d == nil || d.Revision != s.Revision || s.Modified()
	if state.Operation != nil {
		state.Issues = append(state.Issues, "Interrupted during "+state.Operation.Phase+". Verify services before retrying the same release.")
	}
	if d != nil && d.Profile == "community" {
		p, err := compose.Installed(o.path, *d)
		if err != nil {
			return err
		}
		ready := p.Ready(cmd.Context())
		state.Ready = &ready
		if !ready {
			state.Issues = append(state.Issues, "API unavailable. Check Docker and the api service logs.")
		}
		if diagnose && ready {
			state.Checks = map[string]json.RawMessage{}
			for _, key := range []string{"replica-usage", "worker-status", "scanner-status"} {
				data, err := p.Probe(cmd.Context(), key)
				if data != nil {
					state.Checks[key] = data
				}
				if err != nil {
					state.Issues = append(state.Issues, key+" failed. Inspect the service status before proceeding.")
				}
			}
		}
	}
	if o.output == "json" {
		return json.NewEncoder(cmd.OutOrStdout()).Encode(state)
	}
	cmd.Printf("%s (%s)\n", state.Domain, state.Profile)
	if d == nil {
		cmd.Println("No deployed release recorded.")
	} else {
		cmd.Printf("Deployed %s, revision %s\n", d.Version, d.Revision)
	}
	if state.Pending {
		cmd.Println("Pending changes. Review with kaedectl plan.")
	}
	if state.Ready != nil && *state.Ready {
		cmd.Println("API ready.")
	}
	for _, k := range []string{"replica-usage", "worker-status", "scanner-status"} {
		if v := state.Checks[k]; v != nil {
			formatted, err := json.MarshalIndent(v, "", "  ")
			if err != nil {
				return err
			}
			fmt.Fprintf(cmd.OutOrStdout(), "%s\n%s\n", k, formatted)
		}
	}
	for _, issue := range state.Issues {
		cmd.Println(issue)
	}
	return nil
}
func (o *options) status() *cobra.Command {
	return &cobra.Command{Use: "status", Short: "Check the saved and deployed revisions", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, args []string) error { return o.inspect(cmd, false) }}
}
func (o *options) doctor() *cobra.Command {
	return &cobra.Command{Use: "doctor", Short: "Check API readiness, replica budgets, workers and scanners", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, args []string) error { return o.inspect(cmd, true) }}
}
