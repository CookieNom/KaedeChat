// Package platform handles explicitly selected single-region Kubernetes
// capabilities. A normal app deployment never installs or replaces a CNI.
package platform

import (
	"errors"
	"fmt"
	"net/netip"
	"net/url"
	"os"
	"regexp"
	"slices"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/infra"
)

type Spec struct {
	Assessment infra.Input `json:"assessment"`
	Edge       Edge        `json:"edge"`
	Data       Data        `json:"data"`
}
type Edge struct {
	Mode           string   `json:"mode"`
	Gateway        string   `json:"gateway,omitempty"`
	Namespace      string   `json:"namespace,omitempty"`
	ProxyNamespace string   `json:"proxy_namespace,omitempty"`
	Listener       string   `json:"listener,omitempty"`
	Delivery       string   `json:"delivery"`
	TrafficPolicy  string   `json:"traffic_policy"`
	Addresses      []string `json:"address_pools,omitempty"`
	Reserved       []string `json:"reserved,omitempty"`
	PublishIPv6    bool     `json:"publish_ipv6,omitempty"`
	ClusterID      int      `json:"cluster_id,omitempty"`
}
type Data struct {
	OperatorNamespace string `json:"operator_namespace,omitempty"`
	BackupStore       string `json:"backup_store"`
	Size              string `json:"size"`
	FailureLabel      string `json:"failure_label"`
}

func (d Data) CNPGNamespace() string {
	if d.OperatorNamespace == "" {
		return "cnpg-system"
	}
	return d.OperatorNamespace
}

var label = regexp.MustCompile(`^[a-z]([a-z0-9-]{0,60}[a-z0-9])?$`)
var size = regexp.MustCompile(`^[1-9][0-9]{0,5}(Gi|Ti)$`)
var image = regexp.MustCompile(`^[a-z0-9][a-z0-9.:/_-]*@sha256:[a-f0-9]{64}$`)

func Load(path string) (Spec, error) {
	raw, err := os.ReadFile(path)
	var s Spec
	if err != nil {
		return s, errors.New("cannot read platform assessment")
	}
	if err = infra.Decode(raw, &s); err != nil {
		return s, err
	}
	return s, s.Validate()
}
func (s Spec) Validate() error {
	r, e := s.Assessment.Request, s.Assessment.Observed
	report, err := s.Assessment.Review()
	if err != nil {
		return err
	}
	if r.Stage != "inspect" || e.Cluster == nil || e.Network == nil {
		return errors.New("provide an observed cluster assessment")
	}
	if len(report.Blockers) > 0 {
		return fmt.Errorf("platform prerequisites incomplete: %s", strings.Join(report.Blockers, ", "))
	}
	if !label.MatchString(s.Data.CNPGNamespace()) {
		return errors.New("invalid CloudNativePG operator namespace")
	}
	if !label.MatchString(s.Data.BackupStore) || !size.MatchString(s.Data.Size) || !label.MatchString(r.StorageClass) {
		return errors.New("select a storage class, a Gi or Ti database size and an off-cluster Barman ObjectStore")
	}
	required := []string{"offsite_wal", "backup_restore", "edge_limits", "edge_isolation", "forwarding", "readiness", "websocket_resume", "media_privacy"}
	if r.HA {
		if !slices.Contains([]string{"topology.kubernetes.io/zone", "kubernetes.io/hostname", "kaede.chat/failure-domain"}, s.Data.FailureLabel) || r.StorageClass == "local-path" {
			return errors.New("HA requires a verified failure label and capacity-enforced storage")
		}
		required = append(required, "replica_placement", "failover_quorum", "broker_replication", "broker_fencing", "s3_resilience", "spare_capacity", "scheduler_singleton")
	}
	if r.Voice {
		required = append(required, "turn_tls", "media_reachability")
	}
	switch s.Edge.Mode {
	case "existing":
		if s.Edge.Gateway != "" || s.Edge.Namespace != "" || s.Edge.Listener != "" || s.Edge.ProxyNamespace != "" {
			return errors.New("existing ingress is managed separately")
		}
	case "envoy":
		if !label.MatchString(s.Edge.Gateway) || !label.MatchString(s.Edge.Namespace) || !label.MatchString(s.Edge.Listener) || !label.MatchString(s.Edge.ProxyNamespace) {
			return errors.New("select an Envoy Gateway HTTPS listener and namespace")
		}
		if !slices.Contains(e.Platform.APIs, "gateway.networking.k8s.io/v1") {
			return errors.New("Gateway API v1 is required")
		}
		required = append(required, "gateway_tls", "gateway_headers", "gateway_exclusive")
	default:
		return errors.New("select existing or envoy edge mode")
	}
	net := e.Network
	if net.CNI == "cilium" && (s.Edge.ClusterID < 1 || s.Edge.ClusterID > 255) {
		return errors.New("provide a unique Cilium cluster ID in 1–255")
	}
	if err := s.Edge.checkRanges(*net); err != nil {
		return err
	}
	switch s.Edge.Delivery {
	case "l2":
		if s.Edge.TrafficPolicy != "Cluster" || net.CNI != "cilium" || len(s.Edge.Addresses) == 0 {
			return errors.New("Cilium L2 needs an address pool, Cluster traffic policy and verified client IP preservation")
		}
		required = append(required, "l2_reachability")
	case "bgp":
		if net.CNI != "cilium" || len(s.Edge.Addresses) == 0 || s.Edge.TrafficPolicy != "Local" {
			return errors.New("BGP requires verified Cilium routes, a routable pool and Local traffic policy")
		}
		required = append(required, "bgp_routes")
	case "provider", "existing":
		if s.Edge.TrafficPolicy != "Local" && s.Edge.TrafficPolicy != "Cluster" {
			return errors.New("missing service traffic policy")
		}
	default:
		return errors.New("unsupported address delivery")
	}
	if s.Edge.PublishIPv6 {
		required = append(required, "ipv6_reachability")
	}
	for _, key := range required {
		if e.Checks[key] != infra.Verified {
			return fmt.Errorf("verify %s before enabling the platform", strings.ReplaceAll(key, "_", " "))
		}
	}
	return nil
}
func (e Edge) checkRanges(n infra.Network) error {
	var protected []netip.Prefix
	for _, set := range [][]string{n.Pods, n.Services, e.Reserved} {
		for _, raw := range set {
			prefix, err := netip.ParsePrefix(raw)
			if err != nil || prefix.Masked() != prefix {
				return errors.New("use canonical network ranges")
			}
			protected = append(protected, prefix)
		}
	}
	for _, raw := range e.Addresses {
		pool, err := netip.ParsePrefix(raw)
		if err != nil || pool.Masked() != pool || !pool.Addr().IsGlobalUnicast() {
			return errors.New("invalid load balancer range")
		}
		for _, p := range protected {
			if pool.Overlaps(p) {
				return errors.New("load balancer address pool overlaps an existing range")
			}
		}
		protected = append(protected, pool)
	}
	if e.PublishIPv6 {
		for _, group := range [][]string{n.Pods, n.Services} {
			found := false
			for _, v := range group {
				if netip.MustParsePrefix(v).Addr().Is6() {
					found = true
				}
			}
			if !found || !slices.Contains(n.Families, "IPv6") {
				return errors.New("IPv6 publication requires dual-stack networking at creation")
			}
		}
	}
	return nil
}

func (s Spec) Prepare(original *config.Snapshot, namespace, uid string) (*config.Snapshot, error) {
	if err := s.Validate(); err != nil {
		return nil, err
	}
	r := s.Assessment.Request
	if original.Config.Profile != "production" || namespace != r.Namespace || uid != r.ClusterUID || original.Config.ClusterUID != "" && uid != original.Config.ClusterUID {
		return nil, errors.New("platform record differs from the pinned Production target")
	}
	draft, err := original.Copy()
	if err != nil {
		return nil, err
	}
	env, err := draft.Environment()
	if err != nil {
		return nil, err
	}
	if r.Voice != (env["KAEDE_VOICE_ENABLED"] == "true") {
		return nil, errors.New("recheck the selected voice topology")
	}
	if err = draft.ValidateFeatures(); err != nil {
		return nil, err
	}
	if r.HA {
		if env["KAEDE_MEDIA_STORAGE_BACKEND"] != "s3" {
			return nil, errors.New("HA requires independently replicated S3 storage")
		}
		broker, err := url.Parse(env["KAEDE_DRAGONFLY_URL"])
		if err != nil || broker.Hostname() == "" || broker.Scheme != "rediss" || broker.User == nil || broker.RawQuery != "" || broker.Fragment != "" || strings.Split(broker.Hostname(), ".")[0] == "dragonfly" {
			return nil, errors.New("provide a fenced external TLS broker endpoint for HA")
		}
		if pwd, _ := broker.User.Password(); pwd == "" || pwd != env["DRAGONFLY_PASSWORD"] {
			return nil, errors.New("broker credential mismatch")
		}
		if draft.Config.Scanners["clamav"].Replicas < 2 {
			return nil, errors.New("HA requires at least two independent ClamAV replicas")
		}
		if r.Voice && len(s.Assessment.Observed.Network.Media) > 1 {
			return nil, errors.New("multi-node LiveKit requires separately qualified shared state")
		}
	}
	if err = useManagedDatabase(draft, env); err != nil {
		return nil, err
	}
	return draft, nil
}

// ManagedCredentials reconstructs the exact runtime mounts while leaving
// the portable configuration and archived credentials unchanged.
func ManagedCredentials(original *config.Snapshot) (map[string]string, error) {
	draft, err := original.Copy()
	if err != nil {
		return nil, err
	}
	env, err := draft.Environment()
	if err != nil {
		return nil, err
	}
	if err = useManagedDatabase(draft, env); err != nil {
		return nil, err
	}
	return draft.Secrets, nil
}

func useManagedDatabase(draft *config.Snapshot, env map[string]string) error {
	if env["POSTGRES_PASSWORD"] == "" {
		return errors.New("missing database owner credential")
	}
	u, err := url.Parse(env["KAEDE_DATABASE_URL"])
	if err != nil || u.User == nil || u.User.Username() != "kaede" || u.Path != "/kaede" || u.Scheme != "postgresql+asyncpg" || !slices.Contains([]string{"postgres", "kaede-pg-rw"}, u.Hostname()) {
		return errors.New("automatic CNPG bootstrap requires a new Kaede database")
	}
	if password, _ := u.User.Password(); password != env["POSTGRES_PASSWORD"] {
		return errors.New("database owner credential mismatch")
	}
	u.Host = "kaede-pg-rw:5432"
	if err = draft.SetSecret("KAEDE_DATABASE_URL", u.String()); err != nil {
		return err
	}
	return nil
}
