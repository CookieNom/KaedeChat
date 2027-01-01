package infra

import (
	"context"
	"crypto/ed25519"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/release"
	"golang.org/x/crypto/ssh"
)

func host(t *testing.T, i int) Node {
	t.Helper()
	pub, _, err := ed25519.GenerateKey(nil)
	if err != nil {
		t.Fatal(err)
	}
	key, err := ssh.NewPublicKey(pub)
	if err != nil {
		t.Fatal(err)
	}
	return Node{Name: fmt.Sprintf("node-%d", i), Zone: fmt.Sprintf("zone-%d", i), Addresses: []string{fmt.Sprintf("10.3.1.%d", 10+i)}, User: "operator", Disks: []string{"/dev/nvme0n1"}, HostKey: strings.TrimSpace(string(ssh.MarshalAuthorizedKey(key))), Roles: []string{"server"}}
}

func setup(t *testing.T, id, stage string) Input {
	t.Helper()
	p, ok := Lookup(id)
	if !ok {
		t.Fatal(id)
	}
	r := Request{Version: 1, Provider: id, Stack: "chat-lab", Stage: stage, Region: "eu", Image: "101", Size: "small", Network: "internal", Firewall: "123", SSHKey: "provision", PodCIDR: "10.42.0.0/16", ServiceCIDR: "10.43.0.0/16", K3sSHA256: strings.Repeat("1", 64), CiliumSHA256: strings.Repeat("2", 64)}
	e := Evidence{Version: 1, Provider: id, Target: r.Stack, Checks: map[string]Status{}}
	for _, k := range append(append([]string{}, p.Checks...), "clean_hosts", "k3s_binary", "cilium", "recovery") {
		e.Checks[k] = Verified
	}
	if stage == "provision" {
		r.Resources = []Node{host(t, 0)}
	} else if stage == "platform" {
		e.Inventory = []Node{host(t, 0)}
	}
	switch id {
	case "openstack":
		r.Network = "46aa7a82-abaa-437a-a7b1-a654aff98b6c"
	case "proxmoxve":
		r.Firewall = ""
		r.Size = ""
		if stage == "provision" {
			r.Resources[0].VMID = 201
		}
		r.Proxmox = &ProxmoxVM{Cores: 6, CPUType: "host", MemoryMiB: 18432, DiskGiB: 90, Interface: "scsi0", Datastore: "pool"}
		e.Template = &ProxmoxTemplate{Image: r.Image, Node: r.Region, Interface: "scsi0", DiskGiB: 32}
		r.Subnets = []string{"10.3.1.0/24"}
		r.Gateway = "10.3.1.1"
		r.SSHKey = host(t, 4).HostKey
	case "aws":
		r.EKSRole = "arn:aws:iam::123456789012:role/kaede-lab"
		r.OperatorGroup = "sg-12345678"
		r.Subnets = []string{"subnet-1", "subnet-2"}
		r.Network = "vpc-demo"
		r.Region = "eu-west-1"
		r.EKSVersion = "1.35"
		r.EBSVersion = "v1.52.0-eksbuild.1"
		r.IdentityVersion = "v1.3.10-eksbuild.1"
		r.Image = "ami-0123456789abcdef0"
		e.SubnetZones = map[string]string{"subnet-1": "eu-west-1a", "subnet-2": "eu-west-1b"}
		r.Resources = nil
	case "hcloud":
		r.Network = "10.3.0.0/16"
		r.Subnets = []string{"10.3.1.0/24"}
	}
	return Input{Request: r, Observed: e}
}

func TestBootstrapAddress(t *testing.T) {
	in := setup(t, "hcloud", "platform")
	base, err := in.Review()
	if err != nil {
		t.Fatal(err)
	}
	in.Observed.Inventory[0].SSHAddress = "192.0.2.31"
	plan, err := in.Review()
	if err != nil || plan.Digest == base.Digest {
		t.Fatal("SSH target missing from approval", err)
	}
	in.Observed.Inventory[0].SSHAddress = "127.0.0.1"
	if _, err := in.Review(); err == nil {
		t.Fatal("loopback SSH accepted")
	}
	in = setup(t, "hcloud", "provision")
	in.Request.Resources[0].SSHAddress = "192.0.2.31"
	if _, err := in.Review(); err == nil {
		t.Fatal("unobserved SSH override accepted")
	}
}

func TestEKSAccess(t *testing.T) {
	for _, stack := range []string{strings.Repeat("a", 46), strings.Repeat("a", 47), "sg-lab"} {
		in := setup(t, "aws", "provision")
		in.Request.Stack, in.Observed.Target = stack, stack
		if _, err := in.Review(); (err == nil) != (len(stack) == 46) {
			t.Fatalf("unexpected EKS naming decision for %s: %v", stack, err)
		}
	}
	ha := setup(t, "aws", "provision")
	ha.Request.HA = true
	ha.Request.Subnets = append(ha.Request.Subnets, "subnet-3")
	ha.Observed.SubnetZones["subnet-3"] = "eu-west-1a"
	if _, err := ha.Review(); err == nil {
		t.Fatal("three subnets in two zones qualified for HA")
	}
	ha.Observed.SubnetZones["subnet-3"] = "eu-west-1c"
	if _, err := ha.Review(); err != nil {
		t.Fatal(err)
	}
	for _, change := range []func(*Request){
		func(r *Request) { r.EKSRole = "arn:aws:iam::123456789012:root" },
		func(r *Request) { r.OperatorGroup = "0.0.0.0/0" },
		func(r *Request) { r.HA = true },
		func(r *Request) { r.Image = "latest" },
		func(r *Request) { r.EKSVersion = "" },
		func(r *Request) { r.EBSVersion = "latest" },
		func(r *Request) { r.IdentityVersion = "" },
	} {
		in := setup(t, "aws", "provision")
		change(&in.Request)
		if _, err := in.Review(); err == nil {
			t.Fatal("unsafe EKS request accepted")
		}
	}
}

func TestProxmoxSizing(t *testing.T) {
	in := setup(t, "proxmoxve", "provision")
	plan, err := in.Review()
	if err != nil || plan.Proxmox == nil || *plan.Proxmox != *in.Request.Proxmox {
		t.Fatal("missing reviewed VM sizing", err)
	}
	in.Request.Proxmox.Cores--
	if changed, err := in.Review(); err != nil || changed.Digest == plan.Digest {
		t.Fatal("VM sizing must be covered by approval")
	}
	for _, change := range []func(*Input){
		func(i *Input) { i.Request.Size = "small" },
		func(i *Input) { i.Request.Proxmox = nil },
		func(i *Input) { i.Request.Resources[0].VMID = 0 },
		func(i *Input) { i.Request.Resources[0].VMID = 101 },
		func(i *Input) { i.Request.Resources[0].MACAddress = "00:00:00:00:00:00" },
		func(i *Input) { i.Request.Resources[0].MACAddress = "01:00:00:00:00:01" },
		func(i *Input) { i.Request.Resources[0].MACAddress = "02:00:00:00:00:01:02:03" },
		func(i *Input) {
			i.Request.Resources[0].MACAddress = "02:00:00:00:00:af"
			n := host(t, 1)
			n.VMID = 202
			n.MACAddress = "02:00:00:00:00:AF"
			n.Roles = []string{"agent"}
			i.Request.Resources = append(i.Request.Resources, n)
		},
		func(i *Input) { n := host(t, 1); n.VMID = 201; i.Request.Resources = append(i.Request.Resources, n) },
		func(i *Input) { i.Request.Proxmox.Cores = 0 },
		func(i *Input) { i.Request.Proxmox.MemoryMiB = -1 },
		func(i *Input) { i.Request.Proxmox.Datastore = "" },
		func(i *Input) { i.Request.Proxmox.DiskGiB = 31 },
		func(i *Input) { i.Observed.Template = nil },
		func(i *Input) { i.Observed.Template.Image = "102" },
		func(i *Input) { i.Observed.Template.Node = "other" },
		func(i *Input) { i.Observed.Template.Interface = "virtio0" },
	} {
		in := setup(t, "proxmoxve", "provision")
		change(&in)
		if _, err := in.Review(); err == nil {
			t.Fatal("unsafe clone accepted")
		}
	}
}

func TestProviderRecords(t *testing.T) {
	for _, id := range []string{"proxmoxve", "hcloud", "openstack", "aws", "bare-metal"} {
		t.Run(id, func(t *testing.T) {
			stage := "provision"
			if id == "bare-metal" {
				stage = "platform"
			}
			input := setup(t, id, stage)
			plan, err := input.Review()
			if err != nil || len(plan.Blockers) != 0 {
				t.Fatalf("unexpected preflight failure %v, %v", err, plan.Blockers)
			}
			if id != "bare-metal" && plan.Charges == "" {
				t.Error("missing cost warning")
			}
			input.Request.Voice = true
			plan, err = input.Review()
			if err != nil || plan.Checks["udp"] != Unknown || len(plan.Blockers) == 0 {
				t.Fatal("unverified voice allowed")
			}
			input.Observed.Checks["udp"] = Unsupported
			plan, err = input.Review()
			if err != nil || plan.Checks["udp"] != Unsupported || len(plan.Blockers) == 0 {
				t.Fatal("unsupported UDP allowed")
			}
			input.Observed.Version++
			if _, err = input.Review(); err == nil {
				t.Fatal("incompatible observation accepted")
			}
		})
	}
}
func TestHostPinAndFailureDomains(t *testing.T) {
	in := setup(t, "bare-metal", "platform")
	in.Request.HA = true
	in.Observed.Inventory = append(in.Observed.Inventory, host(t, 1), host(t, 2))
	for _, address := range []string{"", "127.0.0.1", "10.42.0.3", "10.43.0.3", in.Observed.Inventory[0].Addresses[0]} {
		in.Request.K3sAPIIP = address
		if _, err := in.Review(); err == nil {
			t.Fatal("invalid HA API endpoint accepted", address)
		}
	}
	in.Request.K3sAPIIP = "10.3.1.100"
	if plan, err := in.Review(); err != nil || len(plan.Blockers) == 0 {
		t.Fatal("unverified load balancer accepted", err)
	}
	in.Observed.Checks["api_load_balancer"] = Verified
	if plan, err := in.Review(); err != nil || len(plan.Blockers) == 0 {
		t.Fatal("missing peer trust and firewall review accepted", err)
	}
	in.Observed.Checks["registry_peers"] = Verified
	result, err := in.Review()
	if err != nil || len(result.Blockers) > 0 {
		t.Fatal(err, result.Blockers)
	}
	raw, _ := json.Marshal(result)
	n := &in.Observed.Inventory[2]
	if strings.Contains(string(raw), n.HostKey) || strings.Contains(string(raw), n.Addresses[0]) {
		t.Fatal("exposed raw inventory in printable report")
	}
	for _, field := range []struct {
		key   *string
		value string
	}{{&n.Zone, "zone-1"}, {&n.HostKey, ""}, {&n.HostKey, in.Observed.Inventory[0].HostKey}, {&n.HostKey, n.HostKey + " comment"}, {&n.Addresses[0], "10.42.1.2"}, {&n.Addresses[0], "127.0.0.1"}, {&n.Disks[0], "/dev/../root"}, {&in.Request.ServiceCIDR, "10.42.3.0/24"}, {&in.Request.K3sSHA256, "unknown"}} {
		saved := *field.key
		*field.key = field.value
		if _, err = in.Review(); err == nil {
			t.Fatal("unsafe inventory accepted")
		}
		*field.key = saved
	}
}
func TestExistingCluster(t *testing.T) {
	in := setup(t, "kubernetes", "inspect")
	r, e := &in.Request, &in.Observed
	r.ClusterUID, r.Namespace, r.StorageClass = "uid", "kaede", "ssd"
	e.Cluster = &Cluster{Context: "private", UID: "uid", Namespace: "kaede", Version: "1.34", Permissions: []string{"list"}, Nodes: 3, Domains: []string{"rack"}}
	e.Network = &Network{Pods: []string{r.PodCIDR}, Services: []string{r.ServiceCIDR}, Families: []string{"IPv4"}, CNI: "original", Proxy: "iptables", Policy: Verified, ClientIP: Verified, LoadBalancers: []string{"10.2.2.2"}}
	e.Platform = &Platform{RegistryMirror: Unknown, Gateways: []string{"existing"}, APIs: []string{"v1"}, Issuers: []string{"issuer"}, CNPG: "1", BackupPlugin: "1"}
	e.Storage = []Storage{{Class: "ssd", Locality: "zone", Enforcement: Verified, Expansion: Unsupported, Snapshots: Unknown}}
	plan, err := in.Review()
	if err != nil || len(plan.Blockers) > 0 {
		t.Fatalf("unexpected blockers %v, %v", err, plan.Blockers)
	}
	e.Network.Pods = []string{"100.64.0.0/16"}
	e.Network.Services = []string{"34.118.224.0/20"}
	if plan, err = in.Review(); err != nil || len(plan.Blockers) != 0 {
		t.Fatal("refused existing provider ranges", err, plan.Blockers)
	}
	for _, bad := range []string{"100.64.0.0/24", "34.118.224.1/20", "127.0.0.0/8", "::ffff:10.0.0.0/120", "::/0"} {
		e.Network.Services[0] = bad
		if _, err = in.Review(); err == nil {
			t.Fatal("accepted invalid service network", bad)
		}
	}
	e.Network.Services[0] = "34.118.224.0/20"
	for _, bad := range []string{"100.64.0.0/16", "34.118.224.0/20", "192.168.0.0/13"} {
		bootstrap := Request{PodCIDR: "10.10.0.0/16", ServiceCIDR: bad}
		if err = bootstrap.validateAddressing(nil); err == nil {
			t.Fatal("allocated nonprivate service network", bad)
		}
	}
	r.HA = true
	if _, err = in.Review(); err == nil {
		t.Fatal("accepted false HA")
	}
	r.HA = false
	e.Cluster.UID = "other"
	if _, err = in.Review(); err == nil {
		t.Fatal("accepted cluster mismatch")
	}
	e.Cluster.UID = "uid"
	r.Stage = "platform"
	if _, err = in.Review(); err == nil {
		t.Fatal("accepted K3s bootstrap on existing cluster")
	}
}
func TestRejectUnverifiedHelper(t *testing.T) {
	t.Setenv("PULUMI_BACKEND_URL", "s3://test-state?region=garage&s3ForcePathStyle=true")
	for _, data := range []string{`{"request":{},"Request":{}}`, `{"request":{"provider":"aws","provider":"hcloud"}}`, `{"provider_token":"fake"}`, `{} {}`} {
		if err := Decode([]byte(data), new(Input)); err == nil {
			t.Fatal("ambiguous input accepted")
		}
	}
	run := Run{Input: setup(t, "bare-metal", "platform"), Release: "1.0.0"}
	bundle := t.TempDir()
	for filename := range Assets(run.Input.Request) {
		if err := os.WriteFile(filepath.Join(bundle, filename), []byte("invalid"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := Execute(context.Background(), bundle, &release.Manifest{Version: run.Release}, run); err == nil || !strings.Contains(err.Error(), "unverified") {
		t.Fatalf("unsigned program reached execution %v", err)
	}
}

func TestDualStackProposal(t *testing.T) {
	r, err := ProposeNetwork(true, 23, []string{"192.168.0.0/16"})
	if err != nil {
		t.Fatal(err)
	}
	pods, services, id := r.Networks()
	if id != 23 || !strings.Contains(pods, ",fd") || !strings.Contains(services, ",fd") || !strings.HasSuffix(services, "/112") {
		t.Fatal("incomplete dual-stack allocation")
	}
	node := host(t, 1)
	if err = r.validateAddressing([]Node{node}); err == nil {
		t.Fatal("missing node IPv6 accepted")
	}
	node.Addresses = append(node.Addresses, "2001:db8::1")
	if err = r.validateAddressing([]Node{node}); err != nil {
		t.Fatal(err)
	}
	for _, reserved := range []string{r.Addressing.ULA, "10.240.1.0/24", "10.101.1.0/24", "10.201.0.0/16"} {
		r.Addressing.Reserved = []string{reserved}
		if err = r.validateAddressing(nil); err == nil {
			t.Fatal("overlap accepted")
		}
	}
}

func TestProvisionFieldErrors(t *testing.T) {
	for _, id := range []string{"hcloud", "openstack", "proxmoxve"} {
		t.Run(id, func(t *testing.T) {
			in := setup(t, id, "provision")
			r := in.Request
			fields := map[string]*string{"region": &r.Region, "network": &r.Network, "ssh_key": &r.SSHKey, "firewall": &r.Firewall}
			if id == "proxmoxve" {
				fields["gateway"] = &r.Gateway
			} else {
				fields["size"] = &r.Size
			}
			for field, value := range fields {
				orig := *value
				*value = "invalid value"
				if err := r.provision(); err == nil || !strings.Contains(err.Error(), "request."+field) {
					t.Errorf("missing %s diagnostic: %v", field, err)
				}
				*value = orig
			}
			if id == "openstack" {
				for _, network := range []string{"internal", "46aa7a82-abaa-437a-a7b1-a654aff98b6z"} {
					bad := in
					bad.Request.Network = network
					if _, err := bad.Review(); err == nil || !strings.Contains(err.Error(), "request.network") {
						t.Errorf("expected network UUID error for %q, got %v", network, err)
					}
				}
			}
			r.Subnets = []string{"invalid"}
			if err := r.provision(); err == nil || !strings.Contains(err.Error(), "request.subnets") {
				t.Errorf("missing subnets diagnostic: %v", err)
			}
		})
	}
}
