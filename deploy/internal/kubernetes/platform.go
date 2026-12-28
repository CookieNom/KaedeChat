package kubernetes

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/netip"
	"regexp"
	"slices"
	"sort"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/infra"
	"github.com/CookieNom/KaedeChat/deploy/internal/platform"
)

type observedItem struct {
	Metadata struct {
		Name, Namespace   string
		DeletionTimestamp string
		Labels            map[string]string
	}
	Spec struct {
		NodeName        string
		Unschedulable   bool
		Taints          []struct{ Key, Value, Effect string }
		PodCIDRs, CIDRs []string
		Listeners       []struct{ Name, Protocol string }
		Template        struct {
			Spec struct{ Containers []struct{ Image string } }
		}
	}
	AllowVolumeExpansion bool
	Status               struct {
		Allocatable  map[string]string
		Conditions   []struct{ Type, Status string }
		LoadBalancer struct{ Ingress []struct{ IP string } }
	}
}

func (c *Client) observe(ctx context.Context, kind string, all bool) ([]observedItem, error) {
	args := []string{"get", kind, "-o", "json"}
	if all {
		args = append(args, "--all-namespaces")
	}
	data, err := c.run(ctx, nil, args...)
	var result struct{ Items []observedItem }
	if err != nil || json.Unmarshal(data, &result) != nil || result.Items == nil {
		return nil, fmt.Errorf("cannot list %s", kind)
	}
	return result.Items, nil
}
func sortedSet(v []string) []string { sort.Strings(v); return slices.Compact(v) }
func (nodes observedItem) ready(kind string) bool {
	for _, cond := range nodes.Status.Conditions {
		if cond.Type == kind && cond.Status == "True" {
			return true
		}
	}
	return false
}

var controllerRelease = regexp.MustCompile(`^v?([0-9]+[.][0-9]+[.][0-9]+)$`)

func (v observedItem) controllerVersion(component, imageName string) string {
	labels := v.Metadata.Labels
	version := ""
	accept := func(raw string) bool {
		if raw == "" {
			return true
		}
		match := controllerRelease.FindStringSubmatch(raw)
		if match == nil || version != "" && match[1] != version {
			return false
		}
		version = match[1]
		return true
	}
	if !accept(labels["app.kubernetes.io/version"]) {
		return ""
	}
	if labels[platform.Owner] == component && !accept(labels[platform.Release]) {
		return ""
	}
	for _, c := range v.Spec.Template.Spec.Containers {
		ref, _, pinned := strings.Cut(c.Image, "@")
		name, tag, _ := strings.Cut(ref[strings.LastIndexByte(ref, '/')+1:], ":")
		if name == imageName && (tag == "" && !pinned || !accept(tag)) {
			return ""
		}
	}
	return version
}

func (v observedItem) kyvernoAdmission() bool {
	labels := v.Metadata.Labels
	component := labels["app.kubernetes.io/component"]
	if labels["app.kubernetes.io/part-of"] == "kyverno" && component == "admission-controller" {
		return true
	}
	return labels["app.kubernetes.io/name"] == "kyverno" && (component == "admission-controller" || component == "" && strings.HasSuffix(v.Metadata.Name, "-admission-controller"))
}

// Discover returns partial observations. Missing APIs and permissions never
// attest enforcement, isolation, recovery or external network reachability.
func (c *Client) Discover(ctx context.Context, provider, stack string) (infra.Evidence, error) {
	out := infra.Evidence{Version: infra.Version, Provider: provider, Target: stack, Checks: map[string]infra.Status{}}
	if err := c.verify(ctx); err != nil {
		return out, err
	}
	p, ok := infra.Lookup(provider)
	if !ok || !label.MatchString(stack) {
		return out, errors.New("unknown provider or stack")
	}
	for _, key := range p.Checks {
		out.Checks[key] = infra.Unknown
	}
	target := c.target
	cluster := &infra.Cluster{Context: target.Context, UID: target.ClusterUID, Namespace: target.Namespace}
	net := &infra.Network{Policy: infra.Unknown, ClientIP: infra.Unknown}
	installed := &infra.Platform{RegistryMirror: infra.Unknown}
	out.Cluster, out.Network, out.Platform = cluster, net, installed
	raw, err := c.run(ctx, nil, "version", "-o", "json")
	var version struct{ ServerVersion struct{ GitVersion string } }
	if err != nil || json.Unmarshal(raw, &version) != nil || version.ServerVersion.GitVersion == "" {
		return out, errors.New("cannot determine Kubernetes version")
	}
	cluster.Version = version.ServerVersion.GitVersion
	nodes, err := c.observe(ctx, "nodes", false)
	if err != nil {
		return out, err
	}
	cluster.Permissions = append(cluster.Permissions, "list nodes")
	for _, node := range nodes {
		if !node.ready("Ready") {
			continue
		}
		cluster.Nodes++
		if zone := node.Metadata.Labels["topology.kubernetes.io/zone"]; zone != "" {
			cluster.Domains = append(cluster.Domains, zone)
		}
		net.Pods = append(net.Pods, node.Spec.PodCIDRs...)
	}
	cluster.Domains = sortedSet(cluster.Domains)
	net.Pods = sortedSet(net.Pods)
	for _, cidr := range net.Pods {
		if p, err := netip.ParsePrefix(cidr); err == nil {
			if p.Addr().Is4() {
				net.Families = append(net.Families, "IPv4")
			} else {
				net.Families = append(net.Families, "IPv6")
			}
		}
	}
	net.Families = sortedSet(net.Families)
	list := func(kind string, all bool) []observedItem {
		values, err := c.observe(ctx, kind, all)
		if err == nil {
			cluster.Permissions = append(cluster.Permissions, "list "+kind)
		}
		return values
	}
	for _, v := range list("servicecidrs.networking.k8s.io", false) {
		net.Services = append(net.Services, v.Spec.CIDRs...)
	}
	for _, v := range list("daemonsets", true) {
		switch v.Metadata.Name {
		case "cilium", "calico-node", "kube-flannel-ds":
			net.CNI = v.Metadata.Name
		case "kube-proxy":
			net.Proxy = "kube-proxy"
		}
	}
	for _, v := range list("storageclasses.storage.k8s.io", false) {
		expansion := infra.Unsupported
		if v.AllowVolumeExpansion {
			expansion = infra.Verified
		}
		out.Storage = append(out.Storage, infra.Storage{Class: v.Metadata.Name, Expansion: expansion, Enforcement: infra.Unknown, Snapshots: infra.Unknown})
	}
	for _, v := range list("gatewayclasses.gateway.networking.k8s.io", false) {
		if v.ready("Accepted") {
			installed.Gateways = append(installed.Gateways, v.Metadata.Name)
		}
	}
	for _, v := range list("ingressclasses.networking.k8s.io", false) {
		installed.Gateways = append(installed.Gateways, v.Metadata.Name)
	}
	for _, v := range list("clusterissuers.cert-manager.io", false) {
		if v.ready("Ready") {
			installed.Issuers = append(installed.Issuers, v.Metadata.Name)
		}
	}
	for _, v := range list("deployments", true) {
		if !v.ready("Available") {
			continue
		}
		name := v.Metadata.Labels["app.kubernetes.io/name"]
		switch {
		case v.Metadata.Labels["app"] == "barman-cloud":
			name = "plugin-barman-cloud"
		case v.kyvernoAdmission():
			name = "kyverno"
		case v.Metadata.Labels[platform.Owner] == "infisical-secrets-operator" || name == "secrets-operator":
			name = "infisical-secrets-operator"
		}
		switch name {
		case "cloudnative-pg", "plugin-barman-cloud", "envoy-gateway", "cert-manager", "infisical-secrets-operator", "kyverno":
			installed.Services = append(installed.Services, name)
			if name == "cloudnative-pg" {
				installed.CNPG = v.controllerVersion(name, name)
			}
			if name == "plugin-barman-cloud" {
				installed.BackupPlugin = v.controllerVersion(name, name)
			}
		}
	}
	versions, err := c.run(ctx, nil, "api-versions")
	if err == nil {
		installed.APIs = sortedSet(strings.Fields(string(versions)))
	}
	installed.Services = sortedSet(installed.Services)
	return out, nil
}

func readyNodes(pods []observedItem) int {
	nodes := map[string]bool{}
	for _, pod := range pods {
		if pod.Spec.NodeName != "" && pod.Metadata.DeletionTimestamp == "" && pod.ready("Ready") {
			nodes[pod.Spec.NodeName] = true
		}
	}
	return len(nodes)
}

func (c *Client) PlatformWarning() string { return c.platformWarning }

func (c *Client) PlatformCheck(ctx context.Context, s platform.Spec) error {
	c.platformWarning = ""
	if err := s.Validate(); err != nil {
		return err
	}
	if err := c.verify(ctx); err != nil {
		return err
	}
	r := s.Assessment.Request
	e := s.Assessment.Observed
	if c.target.ClusterUID != r.ClusterUID || c.target.Namespace != r.Namespace || c.target.Context != e.Cluster.Context {
		return errors.New("assessment does not identify this cluster")
	}
	live, err := c.Discover(ctx, r.Provider, r.Stack)
	if err != nil {
		return err
	}
	if live.Cluster.Version != e.Cluster.Version || live.Cluster.Nodes < e.Cluster.Nodes {
		return errors.New("cluster version or ready node count changed, refresh the platform assessment")
	}
	if r.HA {
		nodes, err := c.observe(ctx, "nodes", false)
		if err != nil {
			return err
		}
		var domains []string
		for _, node := range nodes {
			if v := node.Metadata.Labels[s.Data.FailureLabel]; v != "" && node.ready("Ready") {
				domains = append(domains, v)
			}
		}
		if len(sortedSet(domains)) < 3 {
			return errors.New("HA requires ready nodes in three different failure domains")
		}
	}
	if live.Platform.CNPG == "" || live.Platform.BackupPlugin == "" || live.Platform.CNPG != e.Platform.CNPG || live.Platform.BackupPlugin != e.Platform.BackupPlugin {
		return errors.New("database operator or backup plugin unavailable or version changed")
	}
	controllers, err := c.run(ctx, nil, "get", "pods", "--namespace="+s.Data.CNPGNamespace(), "--selector=app.kubernetes.io/name=cloudnative-pg", "-o", "json")
	var pods struct{ Items []observedItem }
	if err != nil || json.Unmarshal(controllers, &pods) != nil || !slices.ContainsFunc(pods.Items, func(v observedItem) bool { return v.ready("Ready") }) {
		return errors.New("check data.operator_namespace and the CloudNativePG controller pod label before applying database ingress rules")
	}
	if r.HA {
		var warnings []string
		if readyNodes(pods.Items) < 2 {
			warnings = append(warnings, "CloudNativePG controllers are not ready on two distinct nodes.")
		}
		dns, err := c.run(ctx, nil, "get", "pods", "--namespace=kube-system", "--selector=k8s-app=kube-dns", "-o", "json")
		var resolvers struct{ Items []observedItem }
		if err != nil || json.Unmarshal(dns, &resolvers) != nil || readyNodes(resolvers.Items) < 2 {
			warnings = append(warnings, "Could not verify cluster DNS on two distinct nodes. Check DNS redundancy before relying on failover.")
		}
		c.platformWarning = strings.Join(warnings, " ")
	}
	if !slices.ContainsFunc(live.Storage, func(v infra.Storage) bool { return v.Class == r.StorageClass }) {
		return errors.New("storage class missing")
	}
	if ok, err := c.get(ctx, "serviceaccount", "kaede-cnpg-capacity", new(observedItem)); err != nil || !ok {
		return errors.New("prepare the kaede-cnpg-capacity service account and restrict nodes/stats access to database nodes")
	}
	var store observedItem
	if ok, err := c.get(ctx, "objectstores.barmancloud.cnpg.io", s.Data.BackupStore, &store); err != nil || !ok {
		return errors.New("Barman ObjectStore is required before database creation")
	}
	if s.Edge.Mode == "envoy" {
		raw, err := c.run(ctx, nil, "get", "gateways.gateway.networking.k8s.io", s.Edge.Gateway, "--namespace="+s.Edge.Namespace, "-o", "json")
		var gw observedItem
		if err != nil || json.Unmarshal(raw, &gw) != nil || !gw.ready("Programmed") {
			return errors.New("selected gateway is unavailable")
		}
		for _, l := range gw.Spec.Listeners {
			if l.Name == s.Edge.Listener && l.Protocol == "HTTPS" {
				return nil
			}
		}
		return errors.New("selected gateway lacks the required HTTPS listener")
	}
	return nil
}
