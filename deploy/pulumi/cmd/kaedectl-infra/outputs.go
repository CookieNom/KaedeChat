package main

import (
	"encoding/base64"
	"encoding/json"
	"net/url"
	"slices"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/infra"
	"github.com/pulumi/pulumi/sdk/v3/go/auto"
)

func verifyOutput(out auto.OutputMap, in infra.Input) error {
	r := in.Request
	if r.Provider == "aws" {
		conn := out["connection"]
		data, ok := conn.Value.(string)
		if !ok || !conn.Secret || !clusterConnection(data, r) {
			return invalid
		}
		return nil
	}
	observations := out["inventory"]
	nodes, ok := observations.Value.(map[string]any)
	if !observations.Secret || !ok || len(nodes) == 0 || len(nodes) != len(r.Resources) {
		return invalid
	}
	seen := map[string]bool{}
	for _, n := range r.Resources {
		fields, _ := nodes[n.Name].(map[string]any)
		id, _ := fields["id"].(string)
		zone, _ := fields["zone"].(string)
		links, _ := fields["interfaces"].([]any)
		if strings.TrimSpace(id) == "" || seen[id] || zone != n.Zone || len(n.Addresses) != 1 || !hasAddress(r, links, n.Addresses[0]) {
			return invalid
		}
		seen[id] = true
	}
	return nil
}

func hasAddress(r infra.Request, links []any, expected string) bool {
	for _, v := range links {
		network, _ := v.(map[string]any)
		switch r.Provider {
		case "openstack":
			if network["uuid"] == r.Network && network["fixedIpV4"] == expected {
				return true
			}
		case "hcloud":
			if network["ip"] == expected {
				return true
			}
		case "proxmoxve":
			// Only use addresses reported by the guest agent. Cloud-init
			// inputs do not establish that the guest acquired an address.
			ips, _ := v.([]any)
			for _, ip := range ips {
				if ip == expected {
					return true
				}
			}
		}
	}
	return false
}

// Inspect the secret output in memory only. Never execute an auth plugin or
// emit kubeconfig data to the operator console.
func clusterConnection(raw string, r infra.Request) bool {
	var config struct {
		Current  string `json:"current-context"`
		Contexts []struct {
			Name    string
			Context struct{ Cluster, User string }
		}
		Clusters []struct {
			Name    string
			Cluster struct {
				Server string
				CA     string `json:"certificate-authority-data"`
			}
		}
		Users []struct {
			Name string
			User struct {
				Exec struct {
					Command string
					Args    []string
				}
			}
		}
	}
	if json.Unmarshal([]byte(raw), &config) != nil || len(config.Clusters) != 1 || len(config.Contexts) != 1 || len(config.Users) != 1 || config.Current == "" {
		return false
	}
	cluster, ctx, user := config.Clusters[0], config.Contexts[0], config.Users[0]
	if ctx.Name != config.Current || cluster.Name == "" || ctx.Context.Cluster != cluster.Name || user.Name == "" || ctx.Context.User != user.Name {
		return false
	}
	u, err := url.Parse(cluster.Cluster.Server)
	if err != nil || u.Scheme != "https" || u.Hostname() == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" {
		return false
	}
	ca, err := base64.StdEncoding.DecodeString(cluster.Cluster.CA)
	if err != nil || len(ca) == 0 {
		return false
	}
	exec := user.User.Exec
	return exec.Command == "aws" && slices.Equal(exec.Args, []string{"--region", r.Region, "eks", "get-token", "--cluster-name", r.Stack, "--output", "json", "--role", r.EKSRole})
}
