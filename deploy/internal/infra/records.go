// Package infra owns the wire contract shared by kaedectl and the optional
// provisioning helper. No cloud SDK is linked into the main installer.
package infra

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/netip"
	"path/filepath"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"

	"golang.org/x/crypto/ssh"
)

const Version = 1
const PulumiVersion = "3.283.0"

var Plugins = map[string]string{"command": "1.3.0", "proxmoxve": "8.8.1", "hcloud": "1.44.0", "openstack": "5.6.0", "aws": "7.58.0", "eks": "4.8.0", "kubernetes": "4.35.2"}

type Provider struct {
	ID      string   `json:"id"`
	Name    string   `json:"name"`
	Plugins []string `json:"plugins"`
	Checks  []string `json:"checks"`
	Charges string   `json:"charges,omitempty"`
}

var Providers = []Provider{
	{"kubernetes", "Existing Kubernetes", nil, []string{"ingress", "storage", "network_policy", "load_balancer"}, ""},
	{"bare-metal", "Existing SSH hosts", []string{"command"}, []string{"routing", "firewall", "disks", "ssh"}, ""},
	{"proxmoxve", "Proxmox VE", []string{"proxmoxve", "command"}, []string{"clone", "cloud_init", "snippets", "ssh", "routing", "firewall", "disks"}, "VM CPU, disk and bandwidth"},
	{"hcloud", "Hetzner Cloud", []string{"hcloud", "command"}, []string{"cloud_lb", "node_ips", "hcloud_csi", "ssh"}, "Servers, network, volumes, load balancer and outbound bandwidth"},
	{"openstack", "OpenStack and OVHcloud", []string{"openstack", "command"}, []string{"octavia", "floating_ips", "cinder", "ssh"}, "Instances, floating IPs, Cinder, Octavia and outbound bandwidth"},
	{"aws", "AWS EKS", []string{"aws", "eks", "kubernetes"}, []string{"nlb", "ebs_csi", "zones", "media_egress"}, "EKS control plane, node groups, EBS, NLB, cross-zone and outbound media traffic"},
}

func Lookup(id string) (Provider, bool) {
	for _, p := range Providers {
		if p.ID == id {
			return p, true
		}
	}
	return Provider{}, false
}

type Node struct {
	MACAddress string   `json:"mac_address,omitempty"`
	VMID       int      `json:"vm_id,omitempty"`
	SSHAddress string   `json:"ssh_address,omitempty"`
	Name       string   `json:"name"`
	User       string   `json:"user"`
	HostKey    string   `json:"host_key"`
	Addresses  []string `json:"addresses"`
	Disks      []string `json:"disks"`
	Zone       string   `json:"zone"`
	Roles      []string `json:"roles"`
}
type Cluster struct {
	Context     string   `json:"context"`
	UID         string   `json:"uid"`
	Namespace   string   `json:"namespace"`
	Version     string   `json:"version"`
	Permissions []string `json:"permissions"`
	Nodes       int      `json:"nodes"`
	Domains     []string `json:"domains"`
}
type Status string

const (
	Unknown     Status = "unknown"
	Unsupported Status = "unsupported"
	Verified    Status = "verified"
)

type Storage struct {
	Class       string `json:"class"`
	Locality    string `json:"locality"`
	Enforcement Status `json:"enforcement"`
	Expansion   Status `json:"expansion"`
	Snapshots   Status `json:"snapshots"`
}
type Network struct {
	Pods          []string `json:"pods"`
	Services      []string `json:"services"`
	Families      []string `json:"families"`
	CNI           string   `json:"cni"`
	Proxy         string   `json:"proxy"`
	Policy        Status   `json:"policy"`
	LoadBalancers []string `json:"load_balancers"`
	Media         []string `json:"media"`
	ClientIP      Status   `json:"client_ip"`
}
type Platform struct {
	Gateways       []string `json:"gateways"`
	APIs           []string `json:"apis"`
	Issuers        []string `json:"issuers"`
	CNPG           string   `json:"cnpg"`
	BackupPlugin   string   `json:"backup_plugin"`
	RegistryMirror Status   `json:"registry_mirror"`
	Services       []string `json:"services"`
}

type ProxmoxVM struct {
	Cores     int    `json:"cores"`
	CPUType   string `json:"cpu_type"`
	MemoryMiB int    `json:"memory_mib"`
	DiskGiB   int    `json:"disk_gib"`
	Interface string `json:"interface"`
	Datastore string `json:"datastore"`
}

type ProxmoxTemplate struct {
	Image     string `json:"image"`
	Node      string `json:"node"`
	Interface string `json:"interface"`
	DiskGiB   int    `json:"disk_gib"`
}

// Evidence is strictly observational. Requested service settings must never
// turn an unknown observation into a successful check.
type Evidence struct {
	SubnetZones map[string]string `json:"subnet_zones,omitempty"`
	Template    *ProxmoxTemplate  `json:"proxmox_template,omitempty"`
	Version     int               `json:"version"`
	Provider    string            `json:"provider"`
	Target      string            `json:"target"`
	Inventory   []Node            `json:"inventory,omitempty"`
	Cluster     *Cluster          `json:"cluster,omitempty"`
	Storage     []Storage         `json:"storage,omitempty"`
	Network     *Network          `json:"network,omitempty"`
	Platform    *Platform         `json:"platform,omitempty"`
	Checks      map[string]Status `json:"checks"`
}
type Request struct {
	K3sAPIIP        string      `json:"k3s_api_ip,omitempty"`
	EBSVersion      string      `json:"ebs_csi_version,omitempty"`
	IdentityVersion string      `json:"pod_identity_version,omitempty"`
	EKSVersion      string      `json:"eks_version,omitempty"`
	EKSRole         string      `json:"eks_role_arn,omitempty"`
	OperatorGroup   string      `json:"operator_security_group,omitempty"`
	Proxmox         *ProxmoxVM  `json:"proxmox,omitempty"`
	Addressing      *Addressing `json:"addressing,omitempty"`
	K3sSHA256       string      `json:"k3s_sha256,omitempty"`
	CiliumSHA256    string      `json:"cilium_sha256,omitempty"`
	Version         int         `json:"version"`
	Provider        string      `json:"provider"`
	Stack           string      `json:"stack"`
	Stage           string      `json:"stage"`
	HA              bool        `json:"ha"`
	Voice           bool        `json:"voice"`
	ClusterUID      string      `json:"cluster_uid,omitempty"`
	Namespace       string      `json:"namespace,omitempty"`
	StorageClass    string      `json:"storage_class,omitempty"`
	Region          string      `json:"region,omitempty"`
	Size            string      `json:"size,omitempty"`
	Image           string      `json:"image,omitempty"`
	Network         string      `json:"network,omitempty"`
	Subnets         []string    `json:"subnets,omitempty"`
	Gateway         string      `json:"gateway,omitempty"`
	Firewall        string      `json:"firewall,omitempty"`
	SSHKey          string      `json:"ssh_key,omitempty"`
	PodCIDR         string      `json:"pod_cidr,omitempty"`
	ServiceCIDR     string      `json:"service_cidr,omitempty"`
	Resources       []Node      `json:"resources,omitempty"`
}
type Input struct {
	Request  Request  `json:"request"`
	Observed Evidence `json:"observed"`
}
type Report struct {
	Proxmox   *ProxmoxVM        `json:"proxmox,omitempty"`
	Version   int               `json:"version"`
	Provider  string            `json:"provider"`
	Digest    string            `json:"digest"`
	Checks    map[string]Status `json:"checks"`
	Blockers  []string          `json:"blockers"`
	Charges   string            `json:"charges,omitempty"`
	Resources int               `json:"resources"`
	Changes   map[string]int    `json:"changes,omitempty"`
	Applied   bool              `json:"applied"`
}

func Decode(data []byte, out any) error {
	invalid := errors.New("invalid infrastructure record, check format and version")
	if len(data) > 1<<20 {
		return invalid
	}
	if !uniqueJSON(json.NewDecoder(bytes.NewReader(data)), 0) {
		return invalid
	}
	d := json.NewDecoder(bytes.NewReader(data))
	d.DisallowUnknownFields()
	if d.Decode(out) != nil || d.Decode(new(any)) != io.EOF {
		return invalid
	}
	return nil
}

// Duplicate keys or aliases differing only by case otherwise silently override
// earlier policy inputs in encoding/json.
func uniqueJSON(d *json.Decoder, depth int) bool {
	if depth > 32 {
		return false
	}
	tok, err := d.Token()
	if err != nil {
		return false
	}
	switch tok {
	case json.Delim('{'):
		seen := map[string]bool{}
		for d.More() {
			key, err := d.Token()
			k, ok := key.(string)
			k = strings.ToLower(k)
			if err != nil || !ok || seen[k] || !uniqueJSON(d, depth+1) {
				return false
			}
			seen[k] = true
		}
	case json.Delim('['):
		for d.More() {
			if !uniqueJSON(d, depth+1) {
				return false
			}
		}
	default:
		return true
	}
	_, err = d.Token()
	return err == nil
}

var name = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,126}$`)
var networkUUID = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
var dnsName = regexp.MustCompile(`^[a-z]([a-z0-9-]{0,60}[a-z0-9])?$`)
var username = regexp.MustCompile(`^[a-z_][a-z0-9_-]{0,30}$`)
var device = regexp.MustCompile(`^/dev/[a-zA-Z0-9_./-]+$`)

func ValidateKey(key string) bool {
	pub, comment, opts, rest, err := ssh.ParseAuthorizedKey([]byte(key))
	return err == nil && len(opts) == 0 && comment == "" && len(rest) == 0 && strings.TrimSpace(string(ssh.MarshalAuthorizedKey(pub))) == key
}
func validIP(raw string) bool {
	addr, err := netip.ParseAddr(raw)
	return err == nil && addr.IsGlobalUnicast() && addr.Zone() == "" && !addr.Is4In6() && addr.String() == raw
}
func unique(values []string) bool {
	seen := map[string]bool{}
	for _, s := range values {
		if s == "" || seen[s] {
			return false
		}
		seen[s] = true
	}
	return true
}
func inventory(nodes []Node, ha, observed bool) error {
	if len(nodes) == 0 || len(nodes) > 128 {
		return errors.New("supply a bounded node inventory")
	}
	names, keys, addresses, domains := map[string]bool{}, map[string]bool{}, map[string]bool{}, map[string]bool{}
	servers := 0
	for _, n := range nodes {
		if !dnsName.MatchString(n.Name) || names[n.Name] || !username.MatchString(n.User) || !name.MatchString(n.Zone) || (observed || n.HostKey != "") && (!ValidateKey(n.HostKey) || keys[n.HostKey]) {
			return errors.New("provide distinct hosts, zones and verified SSH public host keys without comments")
		}
		names[n.Name], keys[n.HostKey] = true, true
		if len(n.Disks) == 0 || !unique(n.Disks) || len(n.Addresses) == 0 || len(n.Roles) == 0 || !unique(n.Roles) {
			return errors.New("each node needs addresses, distinct disks and roles")
		}
		for _, d := range n.Disks {
			if !device.MatchString(d) || filepath.Clean(d) != d {
				return errors.New("expected a clean /dev disk path")
			}
		}
		for _, ip := range n.Addresses {
			if !validIP(ip) || addresses[ip] {
				return errors.New("expected a unique routable node IP")
			}
			addresses[ip] = true
		}
		if n.SSHAddress != "" {
			if !observed || !validIP(n.SSHAddress) || (addresses[n.SSHAddress] && !slices.Contains(n.Addresses, n.SSHAddress)) {
				return errors.New("provide a distinct routable SSH address only in observed inventory")
			}
			addresses[n.SSHAddress] = true
		}
		for _, role := range n.Roles {
			if !slices.Contains([]string{"server", "agent", "media"}, role) {
				return errors.New("unsupported node role")
			}
		}
		if slices.Contains(n.Roles, "server") {
			if slices.Contains(n.Roles, "agent") {
				return errors.New("a server cannot also join as an agent")
			}
			servers++
			domains[n.Zone] = true
		}
	}
	if servers == 0 || !ha && servers != 1 || servers%2 == 0 || ha && (servers < 3 || len(domains) != servers) {
		return errors.New("use an odd server count and spread HA quorum over at least three independent domains")
	}
	return nil
}
func privateRange(p netip.Prefix) bool {
	for _, cidr := range []string{"10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"} {
		block := netip.MustParsePrefix(cidr)
		if block.Contains(p.Addr()) && p.Bits() >= block.Bits() {
			return true
		}
	}
	return false
}

// Existing providers can assign service or pod space outside private
// ranges. Only ranges allocated during bootstrap must be fully private.
func validateCIDRs(pods, services, other []string, allocating bool) error {
	var prefixes []netip.Prefix
	for _, group := range [][]string{pods, services, other} {
		for _, v := range group {
			p, err := netip.ParsePrefix(v)
			if err != nil || p.Masked() != p || p.String() != v || p.Addr().Is4In6() || !p.Addr().IsGlobalUnicast() {
				return errors.New("use canonical unicast network ranges")
			}
			if allocating && !privateRange(p) {
				return errors.New("use private network ranges for new allocations")
			}
			for _, existing := range prefixes {
				if p.Overlaps(existing) {
					return errors.New("pod, service and host ranges must not overlap")
				}
			}
			prefixes = append(prefixes, p)
		}
	}
	return nil
}
func status(s Status) bool { return s == Verified || s == Unsupported || s == Unknown }
func (i Input) Review() (Report, error) {
	r, e := i.Request, i.Observed
	p, ok := Lookup(r.Provider)
	var result Report
	if !ok || r.Version != Version || e.Version != Version || p.ID != e.Provider || !dnsName.MatchString(r.Stack) || r.Stack != e.Target {
		return result, errors.New("unsupported or mismatched provider, target or record version")
	}
	if r.Stage != "provision" && r.Stage != "platform" && r.Stage != "inspect" {
		return result, errors.New("choose provision, platform or inspect")
	}
	if p.ID == "kubernetes" && r.Stage == "provision" || p.ID == "bare-metal" && r.Stage == "provision" {
		return result, errors.New("existing targets skip provisioning")
	}
	raw, _ := json.Marshal(i)
	result = Report{Version: Version, Provider: p.ID, Digest: fmt.Sprintf("%x", sha256.Sum256(raw)), Checks: map[string]Status{}, Charges: p.Charges, Resources: len(r.Resources)}
	for k, v := range e.Checks {
		if !name.MatchString(k) || !status(v) {
			return Report{}, errors.New("invalid capability status")
		}
	}
	check := func(key string, s Status) {
		if s == "" {
			s = Unknown
		}
		if former, ok := result.Checks[key]; ok && former != Verified {
			return
		}
		result.Checks[key] = s
		if s != Verified {
			result.Blockers = append(result.Blockers, "Verify "+strings.ReplaceAll(key, "_", " ")+" on the selected target")
		}
	}
	for _, key := range p.Checks {
		check(key, e.Checks[key])
	}
	if r.Voice {
		check("udp", e.Checks["udp"])
	}
	if len(e.Inventory) > 0 && r.Stage != "platform" {
		if err := inventory(e.Inventory, r.HA, true); err != nil {
			return Report{}, err
		}
	}
	if r.Stage == "provision" {
		if p.ID == "proxmoxve" {
			vm, template := r.Proxmox, e.Template
			if r.Size != "" || vm == nil {
				return Report{}, errors.New("specify request.proxmox and omit size for Proxmox clones")
			}
			if vm.Cores < 1 || vm.MemoryMiB < 1 || vm.DiskGiB < 1 ||
				!name.MatchString(vm.Datastore) || !name.MatchString(vm.CPUType) ||
				!regexp.MustCompile(`^(scsi([0-9]|[12][0-9]|30)|sata[0-5]|virtio([0-9]|1[0-5]))$`).MatchString(vm.Interface) {
				return Report{}, errors.New("invalid Proxmox CPU, memory, disk, datastore or interface")
			}
			if template == nil || template.Image != r.Image || template.Node != r.Region || template.Interface != vm.Interface || template.DiskGiB <= 0 || template.DiskGiB > vm.DiskGiB {
				return Report{}, errors.New("verify the Proxmox template ID, source node and boot disk interface and request at least the template disk size")
			}
			result.Proxmox = vm
		} else if r.Proxmox != nil || e.Template != nil {
			return Report{}, errors.New("Proxmox sizing and template observations require the Proxmox provider")
		}
		if p.ID == "aws" {
			zones := map[string]bool{}
			for _, subnet := range r.Subnets {
				zone := e.SubnetZones[subnet]
				if !strings.HasPrefix(zone, r.Region) || !regexp.MustCompile(`^[a-z]$`).MatchString(strings.TrimPrefix(zone, r.Region)) {
					return Report{}, errors.New("record each subnet's availability zone in observed.subnet_zones")
				}
				zones[zone] = true
			}
			if len(zones) < 2 || (r.HA && len(zones) < 3) {
				return Report{}, errors.New("verify two distinct EKS availability zones or three for HA")
			}
			result.Resources = 2
		}
		if err := r.provision(); err != nil {
			return Report{}, err
		}
	} else if p.ID == "kubernetes" || p.ID == "aws" || r.Stage == "inspect" {
		if r.Stage != "inspect" {
			return Report{}, errors.New("prepared clusters require inspect and skip K3s bootstrap")
		}
		if err := i.cluster(check); err != nil {
			return Report{}, err
		}
	} else {
		if err := inventory(e.Inventory, r.HA, true); err != nil {
			return Report{}, err
		}
		digest := regexp.MustCompile(`^[a-f0-9]{64}$`)
		if !digest.MatchString(r.K3sSHA256) || !digest.MatchString(r.CiliumSHA256) {
			return Report{}, errors.New("pin the staged K3s binary and Cilium chart digests")
		}
		if err := r.validateAddressing(e.Inventory); err != nil {
			return Report{}, err
		}
		if len(e.Inventory) > 1 {
			check("registry_peers", e.Checks["registry_peers"])
		}
		if r.HA {
			check("api_load_balancer", e.Checks["api_load_balancer"])
		}
		if r.Addressing != nil && r.Addressing.ULA != "" {
			check("dual_stack", e.Checks["dual_stack"])
		}
		for _, key := range []string{"clean_hosts", "k3s_binary", "cilium", "recovery"} {
			check(key, e.Checks[key])
		}
		result.Resources = len(e.Inventory)
	}
	sort.Strings(result.Blockers)
	return result, nil
}
func (r Request) provision() error {

	if !name.MatchString(r.Region) {
		return errors.New("provide request.region")
	}
	if r.Provider == "aws" {
		// The pinned EKS component uses the stack name for its security
		// groups and appends this suffix to the longest IAM role name.
		if len(r.Stack+"-instanceRole-role") > 64 || strings.HasPrefix(r.Stack, "sg-") {
			return errors.New("use an EKS stack name up to 46 characters without the sg- prefix")
		}
		if !regexp.MustCompile(`^arn:aws:iam::[0-9]{12}:role/([a-zA-Z0-9+=,.@_-]+/)*[a-zA-Z0-9+=,.@_-]{1,64}$`).MatchString(r.EKSRole) ||
			!regexp.MustCompile(`^sg-([0-9a-f]{8}|[0-9a-f]{17})$`).MatchString(r.OperatorGroup) {
			return errors.New("select an EKS creation role ARN and the operator host security group")
		}
		addon := regexp.MustCompile(`^v[0-9]+\.[0-9]+\.[0-9]+-eksbuild\.[0-9]+$`)
		if !addon.MatchString(r.EBSVersion) || !addon.MatchString(r.IdentityVersion) {
			return errors.New("pin compatible EBS CSI and Pod Identity agent add-on versions")
		}
		if !regexp.MustCompile(`^ami-[0-9a-f]{17}$`).MatchString(r.Image) || !regexp.MustCompile(`^1\.[1-9][0-9]$`).MatchString(r.EKSVersion) {
			return errors.New("pin the EKS Kubernetes minor version and a matching regional node AMI")
		}
		if !strings.HasPrefix(r.Network, "vpc-") || !name.MatchString(r.Network) || !name.MatchString(r.Size) || len(r.Subnets) < 2 || !unique(r.Subnets) || len(r.Resources) != 0 {
			return errors.New("check EKS network, size, subnets and empty resources")
		}
		for _, subnet := range r.Subnets {
			if !strings.HasPrefix(subnet, "subnet-") || !name.MatchString(subnet) {
				return errors.New("check each EKS subnets entry")
			}
		}
		return nil
	}
	if err := inventory(r.Resources, r.HA, false); err != nil {
		return err
	}
	for _, n := range r.Resources {
		if r.Provider != "proxmoxve" && (n.VMID != 0 || n.MACAddress != "") {
			return errors.New("vm_id and mac_address require Proxmox")
		}
		if len(n.Addresses) != 1 || !netip.MustParseAddr(n.Addresses[0]).Is4() {
			return errors.New("provisioning requires one IPv4 address per node")
		}
	}
	if !name.MatchString(r.Image) {
		return errors.New("provide request.image")
	}
	if r.Provider != "proxmoxve" {
		if !name.MatchString(r.Size) {
			return errors.New("provide request.size")
		}
		if !name.MatchString(r.SSHKey) {
			return errors.New("provide an existing key name in request.ssh_key")
		}
		if r.Gateway != "" {
			return errors.New("omit request.gateway outside Proxmox")
		}
	}
	switch r.Provider {
	case "hcloud":
		if !regexp.MustCompile(`^[1-9][0-9]{0,8}$`).MatchString(r.Firewall) {
			return errors.New("request.firewall must be a numeric Hetzner firewall ID")
		}
		network, err := netip.ParsePrefix(r.Network)
		if err != nil || !network.Addr().Is4() || network.Masked() != network || !privateRange(network) {
			return errors.New("request.network must be a private IPv4 CIDR")
		}
		if len(r.Subnets) != 1 {
			return errors.New("supply one Hetzner CIDR in request.subnets")
		}
		subnet, err := netip.ParsePrefix(r.Subnets[0])
		if err != nil || !network.Contains(subnet.Addr()) || subnet.Masked() != subnet || network.Bits() >= subnet.Bits() {
			return errors.New("request.subnets must be strictly inside the Hetzner network")
		}
		for _, node := range r.Resources {
			if !subnet.Contains(netip.MustParseAddr(node.Addresses[0])) {
				return errors.New("node IP outside Hetzner subnet")
			}
		}
	case "openstack":
		if !networkUUID.MatchString(r.Network) {
			return errors.New("provide the lowercase OpenStack network UUID in request.network")
		}
		if !name.MatchString(r.Firewall) {
			return errors.New("provide a security group name in request.firewall")
		}
		if len(r.Subnets) > 0 {
			return errors.New("omit request.subnets for OpenStack")
		}
	case "proxmoxve":
		if r.Firewall != "" {
			return errors.New("omit request.firewall and configure the Proxmox firewall separately")
		}
		if !regexp.MustCompile(`^[1-9][0-9]{2,8}$`).MatchString(r.Image) {
			return errors.New("request.image must be the numeric Proxmox template ID")
		}
		if !ValidateKey(r.SSHKey) {
			return errors.New("request.ssh_key must be a public SSH key without a comment")
		}
		if !name.MatchString(r.Network) {
			return errors.New("provide a bridge in request.network")
		}
		if len(r.Subnets) != 1 {
			return errors.New("supply one Proxmox CIDR in request.subnets")
		}
		subnet, err := netip.ParsePrefix(r.Subnets[0])
		if err != nil || !subnet.Addr().Is4() || subnet.Masked() != subnet {
			return errors.New("request.subnets must contain an IPv4 network")
		}
		if !validIP(r.Gateway) || !subnet.Contains(netip.MustParseAddr(r.Gateway)) {
			return errors.New("request.gateway must be an IPv4 address inside the Proxmox subnet")
		}
		ids := map[int]bool{}
		macs := map[string]bool{}
		for _, node := range r.Resources {
			if node.VMID < 100 || node.VMID > 999999999 || ids[node.VMID] || strconv.Itoa(node.VMID) == r.Image {
				return errors.New("assign each Proxmox resource a unique vm_id from 100 to 999999999 distinct from the template")
			}
			ids[node.VMID] = true
			if node.MACAddress != "" {
				mac, err := net.ParseMAC(node.MACAddress)
				if err != nil || len(mac) != 6 || !strings.EqualFold(mac.String(), node.MACAddress) || mac[0]&1 != 0 || mac.String() == "00:00:00:00:00:00" || macs[mac.String()] {
					return errors.New("provide unique colon-separated unicast Ethernet addresses in mac_address")
				}
				macs[mac.String()] = true
			}

			if node.Addresses[0] == r.Gateway || !subnet.Contains(netip.MustParseAddr(node.Addresses[0])) {
				return errors.New("use a Proxmox node address inside the subnet distinct from request.gateway")
			}
		}
	}
	return nil
}
func (i Input) cluster(check func(string, Status)) error {
	e, r := i.Observed, i.Request
	c := e.Cluster
	if c == nil || !name.MatchString(c.UID) || c.UID != r.ClusterUID || !dnsName.MatchString(c.Namespace) || c.Namespace != r.Namespace || c.Context == "" || c.Version == "" || c.Nodes <= 0 || len(c.Domains) < 1 || !unique(c.Domains) || len(c.Domains) > c.Nodes {
		return errors.New("provide a matching cluster identity, namespace, Kubernetes version and failure domains")
	}
	if r.HA && (c.Nodes < 3 || len(c.Domains) < 3) {
		return errors.New("HA needs three independent failure domains")
	}
	if len(c.Permissions) == 0 {
		check("permissions", Unknown)
	}
	if r.HA {
		check("recovery", e.Checks["recovery"])
	}
	n := e.Network
	if n == nil || len(n.Pods) == 0 || len(n.Services) == 0 || len(n.Families) == 0 || n.CNI == "" || n.Proxy == "" || !status(n.Policy) || !status(n.ClientIP) {
		return errors.New("provide observed networking capabilities")
	}
	if err := validateCIDRs(n.Pods, n.Services, nil, false); err != nil {
		return err
	}
	for _, ip := range append(slices.Clone(n.Media), n.LoadBalancers...) {
		if !validIP(ip) {
			return errors.New("invalid load balancer or media address")
		}
	}
	check("network_policy", n.Policy)
	check("client_ip", n.ClientIP)
	if len(n.LoadBalancers) == 0 {
		check("reachable_ingress", Unknown)
	}
	if r.Voice && len(n.Media) == 0 {
		check("media", Unknown)
	}
	found := false
	for _, offer := range e.Storage {
		if offer.Class == "" || offer.Locality == "" || !status(offer.Enforcement) || !status(offer.Expansion) || !status(offer.Snapshots) {
			return errors.New("incomplete storage offer")
		}
		if offer.Class == r.StorageClass {
			found = true
			// K3s local-path shares the host filesystem. Its PVC request
			// is not a quota, so require evidence of host free-space alerting.
			if !r.HA && c.Nodes == 1 && offer.Class == "local-path" && offer.Enforcement != Verified {
				check("free_space_alerts", e.Checks["free_space_alerts"])
			} else {
				check("capacity_enforcement", offer.Enforcement)
			}
		}
	}
	if !found {
		check("storage_class", Unknown)
	}
	if e.Platform == nil || !status(e.Platform.RegistryMirror) || len(e.Platform.Gateways) == 0 || len(e.Platform.APIs) == 0 || len(e.Platform.Issuers) == 0 || e.Platform.CNPG == "" || e.Platform.BackupPlugin == "" {
		check("platform", Unknown)
	}
	return nil
}
