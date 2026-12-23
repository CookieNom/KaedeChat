package cli

import (
	"encoding/json"

	"github.com/CookieNom/KaedeChat/deploy/internal/infra"
	"github.com/spf13/cobra"
)

func (o *options) network() *cobra.Command {
	var dual bool
	var id int
	var reserved []string
	cmd := &cobra.Command{Use: "network", Short: "Propose private address ranges for one new cluster", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, _ []string) error {
		r, err := infra.ProposeNetwork(dual, id, reserved)
		if err != nil {
			return err
		}
		return json.NewEncoder(cmd.OutOrStdout()).Encode(r)
	}}
	cmd.Flags().BoolVar(&dual, "dual-stack", false, "generate an installation ULA for IPv6")
	cmd.Flags().IntVar(&id, "cluster-id", 1, "unique Cilium cluster ID")
	cmd.Flags().StringSliceVar(&reserved, "reserved", nil, "occupied LAN, VPN or provider CIDRs")
	return cmd
}
