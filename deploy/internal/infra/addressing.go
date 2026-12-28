package infra

import (
	"crypto/rand"
	"errors"
	"net/netip"
	"strings"
)

// Addressing describes only new clusters. A ULA is generated once per
// installation, then persisted in the reviewed request. Never regenerate it
// while planning or applying an existing network.
type Addressing struct {
	ClusterID    int      `json:"cluster_id"`
	ULA          string   `json:"ula,omitempty"`
	LoadBalancer string   `json:"load_balancer,omitempty"`
	Reserved     []string `json:"reserved,omitempty"`
}

func ProposeNetwork(dual bool, id int, reserved []string) (Request, error) {
	a := Addressing{ClusterID: id, LoadBalancer: "10.240.1.0/24", Reserved: reserved}
	if dual {
		var raw [16]byte
		raw[0] = 0xfd
		if _, err := rand.Read(raw[1:6]); err != nil {
			return Request{}, err
		}
		a.ULA = netip.PrefixFrom(netip.AddrFrom16(raw), 48).String()
	}
	r := Request{Version: Version, Stage: "platform", PodCIDR: "10.101.0.0/16", ServiceCIDR: "10.201.0.0/16", Addressing: &a}
	return r, r.validateAddressing(nil)
}

// Networks allocates a /56 region inside the /48 ULA. The first /60 is for
// pod subnets and a separate /112 is reserved for the dual-stack Service IPs.
func (r Request) Networks() (pods, services string, clusterID int) {
	pods, services, clusterID = r.PodCIDR, r.ServiceCIDR, 1
	if r.Addressing == nil {
		return
	}
	clusterID = r.Addressing.ClusterID
	if r.Addressing.ULA != "" {
		raw := netip.MustParsePrefix(r.Addressing.ULA).Addr().As16()
		raw[6] = 1
		pods += "," + netip.PrefixFrom(netip.AddrFrom16(raw), 60).String()
		raw[7] = 0x10
		services += "," + netip.PrefixFrom(netip.AddrFrom16(raw), 112).String()
	}
	return
}
func (r Request) validateAddressing(nodes []Node) error {
	a := r.Addressing
	var pools, reserved []string
	if a != nil {
		if a.ClusterID < 1 || a.ClusterID > 255 {
			return errors.New("select a unique Cilium cluster ID from 1 through 255")
		}
		if a.ULA != "" {
			ula, err := netip.ParsePrefix(a.ULA)
			if err != nil || ula.Bits() != 48 || ula.Masked() != ula || !ula.Addr().Is6() || ula.Addr().As16()[0] != 0xfd {
				return errors.New("provide a private fd00::/8 installation ULA with prefix length 48")
			}
		}
		if a.LoadBalancer != "" {
			pools = append(pools, a.LoadBalancer)
		}
		reserved = a.Reserved
	}
	if strings.ContainsAny(r.PodCIDR+r.ServiceCIDR, ",") {
		return errors.New("choose dual stack with the installation ULA")
	}
	pods, services, _ := r.Networks()
	if err := validateCIDRs(strings.Split(pods, ","), strings.Split(services, ","), pools, true); err != nil {
		return err
	}
	if !netip.MustParsePrefix(r.PodCIDR).Addr().Is4() || !netip.MustParsePrefix(r.ServiceCIDR).Addr().Is4() {
		return errors.New("new K3s bootstrap requires IPv4 service and pod ranges")
	}
	planned := append([]string{r.PodCIDR, r.ServiceCIDR}, pools...)
	if a != nil && a.ULA != "" {
		planned = append(planned, a.ULA)
	}
	for _, raw := range reserved {
		prefix, err := netip.ParsePrefix(raw)
		if err != nil || prefix != prefix.Masked() {
			return errors.New("invalid reserved network")
		}
		for _, cidr := range planned {
			if netip.MustParsePrefix(cidr).Overlaps(prefix) {
				return errors.New("requested network overlaps LAN, VPN or provider addressing")
			}
		}
	}
	if r.HA || r.K3sAPIIP != "" {
		if !r.HA || !validIP(r.K3sAPIIP) || !netip.MustParseAddr(r.K3sAPIIP).Is4() {
			return errors.New("HA bootstrap requires a separate IPv4 address for the K3s API load balancer")
		}
		for _, cidr := range planned {
			if netip.MustParsePrefix(cidr).Contains(netip.MustParseAddr(r.K3sAPIIP)) {
				return errors.New("K3s API address overlaps a workload range")
			}
		}
	}
	for _, node := range nodes {
		if !netip.MustParseAddr(node.Addresses[0]).Is4() {
			return errors.New("K3s bootstrap requires IPv4 node addresses")
		}
		if a != nil && a.ULA != "" && (len(node.Addresses) < 2 || !netip.MustParseAddr(node.Addresses[1]).Is6()) {
			return errors.New("dual stack requires an IPv6 address after each node IPv4 address")
		}
		if r.HA && node.SSHAddress == r.K3sAPIIP {
			return errors.New("use a dedicated K3s API address separate from SSH")
		}
		for _, ip := range node.Addresses {
			if ip == r.K3sAPIIP {
				return errors.New("K3s API load balancer cannot be a node address")
			}
			for _, cidr := range planned {
				if netip.MustParsePrefix(cidr).Contains(netip.MustParseAddr(ip)) {
					return errors.New("node address overlaps a reserved workload range")
				}
			}
		}
	}
	return nil
}
