package main

import (
	"errors"
	"fmt"
	"slices"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/infra"
	p "github.com/pulumi/pulumi/sdk/v3/go/pulumi"
)

type command struct {
	p.CustomResourceState
	Stdout p.StringOutput `pulumi:"stdout"`
}

// The SSH agent stays on the operator's host. Secrets returned by K3s are
// encrypted in state and transported to the next command exclusively on stdin.
func remote(ctx *p.Context, node infra.Node, name, script string, stdin p.Input, after p.Resource) (*command, error) {
	host := node.SSHAddress
	if host == "" {
		host = node.Addresses[0]
	}
	args := p.Map{
		"connection": p.Map{"host": p.String(host), "hostKey": p.String(node.HostKey), "user": p.String(node.User)},
		"create":     p.String("sudo -n sh -eu -c '" + strings.ReplaceAll(script, "'", "'\\''") + "'"),
		"logging":    p.String("none"), "addPreviousOutputInEnv": p.Bool(false),
	}
	if stdin != nil {
		args["stdin"] = p.ToSecret(stdin)
	}
	opts := []p.ResourceOption{p.Version(infra.Plugins["command"]), p.Protect(true), p.AdditionalSecretOutputs([]string{"stdout", "stderr"})}
	if after != nil {
		opts = append(opts, p.DependsOn([]p.Resource{after}))
	}
	var cmd command
	err := ctx.RegisterResource("command:remote:Command", name, args, &cmd, opts...)
	return &cmd, err
}

// Limit sharing to the registries used by Kaede and the bundled platform.
// Every node in the inventory must be trusted to read images from these sources.
const peerRegistries = `mirrors:
  docker.io:
  ghcr.io:
  docker.dragonflydb.io:
  quay.io:
  registry.k8s.io:
`

func bootstrap(r infra.Request, node infra.Node, endpoint string, first, multiNode bool) string {
	server := slices.Contains(node.Roles, "server")
	unit := "k3s-agent"
	pods, services, clusterID := r.Networks()
	dual := r.Addressing != nil && r.Addressing.ULA != ""
	address := node.Addresses[0]
	if dual {
		address += "," + node.Addresses[1]
	}
	var config strings.Builder
	fmt.Fprintf(&config, "node-name: %s\nnode-ip: %s\n", node.Name, address)
	if server {
		unit = "k3s"
		if multiNode {
			config.WriteString("embedded-registry: true\n")
		}
		fmt.Fprintf(&config, "cluster-cidr: %s\nservice-cidr: %s\n", pods, services)
		config.WriteString("flannel-backend: none\ndisable-network-policy: true\ndisable-kube-proxy: true\ndisable: [traefik, servicelb]\nsecrets-encryption: true\n")
		if r.HA {
			fmt.Fprintf(&config, "tls-san: [%s]\n", endpoint)
		}
		if first && r.HA {
			config.WriteString("cluster-init: true\n")
		}
	}
	if slices.Contains(node.Roles, "media") {
		config.WriteString("node-label: [kaede.media=true]\n")
	}
	script := fmt.Sprintf(`umask 077
test ! -e /etc/rancher/k3s/config.yaml
test ! -e /var/lib/rancher/k3s
echo "%s  /usr/local/bin/k3s" | sha256sum -c - >/dev/null
install -d -m 0700 /etc/rancher/k3s
`, r.K3sSHA256)
	if multiNode {
		script += `test ! -L /etc/rancher/k3s/registries.yaml
test ! -e /etc/rancher/k3s/registries.yaml
cat > /etc/rancher/k3s/registries.yaml <<'MIRRORS'
` + peerRegistries + "MIRRORS\n"
	}
	if !first {
		fmt.Fprintf(&config, "server: https://%s:6443\ntoken-file: /etc/rancher/k3s/join\n", endpoint)
		script += `cat > /etc/rancher/k3s/join
chmod 0600 /etc/rancher/k3s/join
grep -q '^K10[0-9a-f]\{64\}::' /etc/rancher/k3s/join
`
	} else {
		script += fmt.Sprintf("echo \"%s  /opt/kaede/cilium.tgz\" | sha256sum -c - >/dev/null\n", r.CiliumSHA256)
	}
	script += "cat > /etc/rancher/k3s/config.yaml <<'CONFIG'\n" + config.String() + "CONFIG\n"
	script += "systemctl enable --now " + unit + " >/dev/null\n"
	if first {
		script += fmt.Sprintf(`export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
helm install cilium /opt/kaede/cilium.tgz --namespace kube-system --set kubeProxyReplacement=true --set k8sServiceHost=%s --set k8sServicePort=6443 --set ipam.mode=kubernetes --set gatewayAPI.enabled=false --set operator.replicas=1 --set cluster.id=%d --set cluster.name=%s --set ipv6.enabled=%t --wait --timeout=10m >/dev/null
/usr/local/bin/k3s kubectl wait node/%s --for=condition=Ready --timeout=5m >/dev/null
`, endpoint, clusterID, r.Stack, dual, node.Name)
	}
	return script
}

const coreDNSHA = `/usr/local/bin/k3s kubectl -n kube-system patch deployment coredns --type=merge -p '{"spec":{"replicas":2,"template":{"spec":{"topologySpreadConstraints":[{"maxSkew":1,"minDomains":2,"topologyKey":"kubernetes.io/hostname","nodeTaintsPolicy":"Honor","whenUnsatisfiable":"DoNotSchedule","labelSelector":{"matchLabels":{"k8s-app":"kube-dns"}}}]}}}}'
/usr/local/bin/k3s kubectl -n kube-system rollout status deployment/coredns --timeout=5m`

func platform(ctx *p.Context, in infra.Input) error {
	var servers, agents []infra.Node
	for _, node := range in.Observed.Inventory {
		if slices.Contains(node.Roles, "server") {
			servers = append(servers, node)
		} else {
			agents = append(agents, node)
		}
	}
	if len(servers) == 0 {
		return errors.New("missing primary server")
	}
	first := servers[0]
	endpoint := first.Addresses[0]
	if in.Request.HA {
		endpoint = in.Request.K3sAPIIP
	}
	multiNode := len(in.Observed.Inventory) > 1
	previous, err := remote(ctx, first, "bootstrap-"+first.Name, bootstrap(in.Request, first, endpoint, true, multiNode), nil, nil)
	if err != nil {
		return err
	}
	for _, node := range append(servers[1:], agents...) {
		tokenCommand := "cat /var/lib/rancher/k3s/server/token"
		if !slices.Contains(node.Roles, "server") {
			tokenCommand = "/usr/local/bin/k3s token create --ttl 20m"
		}
		token, err := remote(ctx, first, "issue-"+node.Name, tokenCommand, nil, previous)
		if err != nil {
			return err
		}
		joined, err := remote(ctx, node, "join-"+node.Name, bootstrap(in.Request, node, endpoint, false, multiNode), token.Stdout, token)
		if err != nil {
			return err
		}
		previous, err = remote(ctx, first, "verify-"+node.Name, "/usr/local/bin/k3s kubectl wait node/"+node.Name+" --for=condition=Ready --timeout=5m", nil, joined)
		if err != nil {
			return err
		}
	}
	if in.Request.HA {
		script := fmt.Sprintf(`echo "%s  /opt/kaede/cilium.tgz" | sha256sum -c - >/dev/null
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
helm upgrade cilium /opt/kaede/cilium.tgz --namespace kube-system --reuse-values --set operator.replicas=2 --wait --timeout=10m >/dev/null`, in.Request.CiliumSHA256)
		previous, err = remote(ctx, first, "scale-cilium-operator", script, nil, previous)
		if err != nil {
			return err
		}
		if _, err = remote(ctx, first, "spread-coredns", coreDNSHA, nil, previous); err != nil {
			return err
		}
	}
	ctx.Export("endpoint", p.String("https://"+endpoint+":6443"))
	return nil
}
