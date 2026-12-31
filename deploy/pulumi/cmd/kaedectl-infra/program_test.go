package main

import (
	"encoding/json"
	"fmt"
	"strings"
	"sync"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/infra"
	res "github.com/pulumi/pulumi/sdk/v3/go/common/resource"
	p "github.com/pulumi/pulumi/sdk/v3/go/pulumi"
)

type monitor struct {
	mu        sync.Mutex
	resources []p.MockResourceArgs
}

func (m *monitor) Call(_ p.MockCallArgs) (res.PropertyMap, error) { return nil, invalid }
func (m *monitor) NewResource(a p.MockResourceArgs) (string, res.PropertyMap, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.resources = append(m.resources, a)
	out := a.Inputs.Copy()
	if a.TypeToken == "command:remote:Command" {
		out["stdout"] = res.MakeSecret(res.NewStringProperty("DO_NOT_PRINT"))
	}
	if a.TypeToken == "aws:iam/role:Role" {
		out["arn"] = res.NewStringProperty("arn:aws:iam::123456789012:role/kaede-test-ebs")
	}
	if a.TypeToken == "eks:index:Cluster" {
		out["clusterSecurityGroupId"] = res.NewStringProperty("sg-87654321")
		out["kubeconfigJson"] = res.MakeSecret(res.NewStringProperty("DO_NOT_PRINT"))
	}
	return "123", out, nil
}

func TestProvisionAdapters(t *testing.T) {
	for _, id := range []string{"aws", "proxmoxve", "openstack", "hcloud"} {
		t.Run(id, func(t *testing.T) {
			m := new(monitor)
			r := infra.Request{Stack: "kaede-test", Provider: id, Region: "default", Image: "125", Subnets: []string{"10.3.1.0/24"}, Network: "10.3.0.0/16", Gateway: "10.3.1.1", Firewall: "15", Resources: []infra.Node{{Name: "server", Addresses: []string{"10.3.1.10"}}}}
			if id == "aws" {
				r.Image = "ami-0123456789abcdef0"
				r.EKSVersion = "1.35"
				r.EBSVersion = "v1.52.0-eksbuild.1"
				r.IdentityVersion = "v1.3.10-eksbuild.1"
				r.OperatorGroup = "sg-12345678"
				r.EKSRole = "arn:aws:iam::123456789012:role/demo"
			}
			if id == "proxmoxve" {
				r.Network = "vmbr0"
				r.Resources[0].Zone = "lab"
				r.Resources[0].VMID = 201
				r.Resources[0].MACAddress = "02:00:00:00:00:af"
				r.Resources[0].User = "operator"
				r.Proxmox = &infra.ProxmoxVM{Cores: 6, CPUType: "host", MemoryMiB: 18432, DiskGiB: 90, Interface: "scsi0", Datastore: "pool"}
			}
			err := p.RunErr(func(ctx *p.Context) error { return provision(ctx, r) }, p.WithMocks("kaede-provision", r.Stack, m))
			if err != nil {
				t.Fatal(err)
			}
			expected := map[string]int{"aws": 7, "hcloud": 3, "proxmoxve": 1, "openstack": 1}[id]
			if len(m.resources) != expected {
				t.Fatalf("got %d resources", len(m.resources))
			}
			for _, a := range m.resources {
				if id == "proxmoxve" {
					if a.Inputs["vmId"].NumberValue() != 201 {
						t.Fatal("unstable VM ID")
					}
					if a.Inputs["cdrom"].ObjectValue()["fileId"].StringValue() != "none" {
						t.Fatal("clone must not request the host CD drive")
					}
					if a.Inputs["operatingSystem"].ObjectValue()["type"].StringValue() != "l26" {
						t.Fatal("clone must preserve the Linux guest type")
					}
					nic := a.Inputs["networkDevices"].ArrayValue()[0].ObjectValue()
					if nic["macAddress"].StringValue() != "02:00:00:00:00:AF" || !nic["firewall"].BoolValue() || nic["bridge"].StringValue() != "vmbr0" {
						t.Fatal("clone changed the assigned network device")
					}
					cpu := a.Inputs["cpu"].ObjectValue()
					disk := a.Inputs["disks"].ArrayValue()[0].ObjectValue()
					if cpu["cores"].NumberValue() != 6 || cpu["sockets"].NumberValue() != 1 || cpu["type"].StringValue() != "host" || a.Inputs["memory"].ObjectValue()["dedicated"].NumberValue() != 18432 || disk["interface"].StringValue() != "scsi0" || disk["size"].NumberValue() != 90 {
						t.Fatal("clone changed VM sizing")
					}
					for _, block := range []res.PropertyMap{disk, a.Inputs["clone"].ObjectValue(), a.Inputs["initialization"].ObjectValue()} {
						if block["datastoreId"].StringValue() != "pool" {
							t.Fatal("clone uses a default datastore")
						}
					}
				}
				switch a.TypeToken {
				case "pulumi:providers:aws":
					tags := a.Inputs["defaultTags"].ObjectValue()["tags"].ObjectValue()
					if tags["kaede-stack"].StringValue() != r.Stack || tags["managed-by"].StringValue() != "kaedectl" {
						t.Fatal("generated AWS resources must inherit ownership tags")
					}
				case "eks:index:Cluster":
					if a.Inputs["version"].StringValue() != r.EKSVersion || a.Inputs["nodeAmiId"].StringValue() != r.Image {
						t.Fatal("unpinned EKS nodes")
					}
					if public := a.Inputs["nodeAssociatePublicIpAddress"]; !public.IsBool() || public.BoolValue() {
						t.Fatal("private nodes must explicitly disable public IP assignment")
					}
					if a.Inputs["authenticationMode"].StringValue() != "API" || a.Inputs["endpointPublicAccess"].BoolValue() || a.Inputs["providerCredentialOpts"].ObjectValue()["roleArn"].StringValue() != r.EKSRole {
						t.Fatal("invalid private cluster access")
					}
				case "aws:iam/role:Role":
					policy := a.Inputs["assumeRolePolicy"].StringValue()
					for _, s := range []string{"pods.eks.amazonaws.com", "arn:aws:eks:default:123456789012:cluster/kaede-test", "kube-system", "ebs-csi-controller-sa"} {
						if !strings.Contains(policy, s) {
							t.Fatal("unscoped storage role")
						}
					}
				case "aws:eks/addon:Addon":
					if a.Inputs["addonName"].StringValue() == "aws-ebs-csi-driver" {
						association := a.Inputs["podIdentityAssociations"].ArrayValue()[0].ObjectValue()
						if a.Inputs["addonVersion"].StringValue() != r.EBSVersion || association["roleArn"].StringValue() != "arn:aws:iam::123456789012:role/kaede-test-ebs" || association["serviceAccount"].StringValue() != "ebs-csi-controller-sa" {
							t.Fatal("wrong EBS driver identity")
						}
					} else if a.Inputs["addonName"].StringValue() != "eks-pod-identity-agent" || a.Inputs["addonVersion"].StringValue() != r.IdentityVersion {
						t.Fatal("unexpected Pod Identity agent")
					}
				case "aws:ec2/securityGroupRule:SecurityGroupRule":
					if a.Inputs["fromPort"].NumberValue() != 443 || a.Inputs["toPort"].NumberValue() != 443 || a.Inputs["sourceSecurityGroupId"].StringValue() != r.OperatorGroup || a.Inputs["securityGroupId"].StringValue() != "sg-87654321" {
						t.Fatal("wrong EKS access boundary")
					}
				case "hcloud:index/network:Network", "hcloud:index/server:Server", "openstack:compute/instance:Instance":
					key := res.PropertyKey("labels")
					if id == "openstack" {
						key = "metadata"
					}
					labels := a.Inputs[key].ObjectValue()
					if labels["managed-by"].StringValue() != "kaedectl" || labels["kaede-stack"].StringValue() != r.Stack {
						t.Fatal("missing ownership labels")
					}
				case "proxmoxve:index/vmLegacy:VmLegacy":
					tags := a.Inputs["tags"].ArrayValue()
					if tags[0].StringValue() != "kaede-stack-"+r.Stack || tags[1].StringValue() != "managed-by-kaedectl" {
						t.Fatal("missing ownership tags")
					}
				}
				if !a.RegisterRPC.GetProtect() || a.RegisterRPC.GetVersion() == "" {
					t.Fatal("resource unprotected or plugin not pinned")
				}
				if _, ok := a.Inputs["userData"]; ok {
					t.Fatal("provider received bootstrap data")
				}
			}
		})
	}
}

func TestBootstrap(t *testing.T) {
	m := new(monitor)
	in := infra.Input{Request: infra.Request{Stack: "kaede-test", PodCIDR: "10.8.0.0/16", ServiceCIDR: "10.9.0.0/16"}, Observed: infra.Evidence{Inventory: []infra.Node{{Name: "first", Addresses: []string{"10.0.1.2"}, Roles: []string{"server"}, HostKey: "host-public-key"}, {Name: "media", SSHAddress: "192.0.2.31", Addresses: []string{"10.0.1.3"}, Roles: []string{"media"}, HostKey: "second-host-key"}}}}
	err := p.RunErr(func(ctx *p.Context) error { return platform(ctx, in) }, p.WithMocks("kaede-platform", "kaede-test", m))
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(bootstrap(in.Request, in.Observed.Inventory[0], "10.0.1.2", true, false), "registr") {
		t.Fatal("single-node bootstrap changed registry settings")
	}
	if len(m.resources) != 4 {
		t.Fatalf("expected init, issue, join and verify, got %d", len(m.resources))
	}
	for _, a := range m.resources {
		script := a.Inputs["create"].StringValue()
		if strings.Contains(script, "DO_NOT_PRINT") || a.Inputs["logging"].StringValue() != "none" || a.Inputs["connection"].ObjectValue()["hostKey"].StringValue() == "" {
			t.Fatal("unsafe bootstrap")
		}
		if a.Name == "join-media" && (a.Inputs["connection"].ObjectValue()["host"].StringValue() != "192.0.2.31" || strings.Contains(script, "192.0.2.31") || !strings.Contains(script, "node-ip: 10.0.1.3") || !strings.Contains(script, "10.0.1.2")) {
			t.Fatal("SSH transport and cluster addresses were confused")
		}
		if a.Name == "bootstrap-first" || a.Name == "join-media" {
			if !strings.Contains(script, peerRegistries) || strings.Contains(script, "embedded-registry: true") != (a.Name == "bootstrap-first") {
				t.Fatal("incorrect server or agent mirror settings")
			}
		}
		if a.Name == "join-media" && !a.Inputs["stdin"].IsSecret() {
			t.Fatal("agent join credential must be secret")
		}
		if a.Name == "bootstrap-first" && (!strings.Contains(script, "flannel-backend: none") || !strings.Contains(script, "secrets-encryption: true") || !strings.Contains(script, "helm install cilium")) {
			t.Fatal("incomplete K3s configuration")
		}
	}
}

func TestHARegistration(t *testing.T) {
	in := infra.Input{Request: infra.Request{Stack: "lab", HA: true, K3sAPIIP: "10.3.1.100", PodCIDR: "10.42.0.0/16", ServiceCIDR: "10.43.0.0/16"}}
	for i, name := range []string{"first", "second", "third", "worker"} {
		role := "server"
		if name == "worker" {
			role = "agent"
		}
		in.Observed.Inventory = append(in.Observed.Inventory, infra.Node{Name: name, Roles: []string{role}, Addresses: []string{fmt.Sprintf("10.3.1.%d", 11+i)}})
	}
	m := new(monitor)
	if err := p.RunErr(func(ctx *p.Context) error { return platform(ctx, in) }, p.WithMocks("kaede-platform", "lab", m)); err != nil {
		t.Fatal(err)
	}
	seen := 0
	dns := false
	for _, a := range m.resources {
		if a.Name == "spread-coredns" {
			script := a.Inputs["create"].StringValue()
			dns = strings.Contains(script, `"replicas":2`) && strings.Contains(script, "kubernetes.io/hostname") && strings.Contains(script, "rollout status deployment/coredns")
		}
		if !strings.HasPrefix(a.Name, "join-") && a.Name != "bootstrap-first" {
			continue
		}
		seen++
		script := a.Inputs["create"].StringValue()
		if !strings.Contains(script, peerRegistries) || strings.Contains(script, "embedded-registry: true") != (a.Name != "join-worker") {
			t.Fatal("inconsistent HA peer sharing", a.Name)
		}
		if strings.Contains(script, "tls-san: [10.3.1.100]") != (a.Name != "join-worker") {
			t.Fatalf("wrong server certificate for %s", a.Name)
		}
		if a.Name == "bootstrap-first" {
			if !strings.Contains(script, "k8sServiceHost=10.3.1.100 ") || !strings.Contains(script, "cluster-init: true") || strings.Contains(script, "server: https://") {
				t.Fatal("unsafe first server configuration")
			}
		} else if !strings.Contains(script, "server: https://10.3.1.100:6443") || strings.Contains(script, "cluster-init: true") {
			t.Fatalf("unsafe registration for %s", a.Name)
		}
	}
	if !dns {
		t.Fatal("missing DNS spread or readiness gate")
	}
	if seen != 4 {
		t.Fatalf("configured %d of 4 hosts", seen)
	}
}

func TestPlanPolicy(t *testing.T) {
	plan := func(action string, protect bool) []byte {
		data, _ := json.Marshal(map[string]any{"resourcePlans": map[string]any{"test": map[string]any{"goal": map[string]any{"type": "aws:ec2/instance:Instance", "protect": protect}, "steps": []string{action}}}})
		return data
	}
	original, err := reviewPlan(plan("create", true), "input", "backend", "1")
	if err != nil {
		t.Fatal(err)
	}
	changed, err := reviewPlan(plan("create", true), "newinput", "backend", "1")
	if err != nil || original == changed {
		t.Fatal("approval not bound to request")
	}
	for _, op := range []string{"update", "replace", "delete", "delete-replaced", "import", "refresh"} {
		if digest, err := reviewPlan(plan(op, true), "input", "backend", "1"); err != blockedChange || digest != "" {
			t.Fatalf("expected blocked %s without approval digest, got %q, %v", op, digest, err)
		}
	}
	if _, err := reviewPlan([]byte(`{"resourcePlans":{"vm":{"steps":["delete"]}}}`), "input", "backend", "1"); err != blockedChange {
		t.Fatalf("deletion with no target state should report a blocked change, got %v", err)
	}
	if _, err = reviewPlan(plan("create", false), "input", "backend", "1"); err == nil {
		t.Fatal("unprotected resource accepted")
	}
}

func TestCommandApprovalBindsInventoryAndScriptAcrossReencryption(t *testing.T) {
	digest := func(input, script, ciphertext, field string) string {
		goal := map[string]any{"type": "command:remote:Command", "name": "bootstrap-node", "protect": true,
			"inputDiff": map[string]any{"adds": map[string]any{
				"create": script, field: map[string]any{res.SigKey: res.SecretSig, "ciphertext": ciphertext},
			}},
		}
		plan, _ := json.Marshal(map[string]any{"resourcePlans": map[string]any{"node": map[string]any{"goal": goal, "steps": []string{"create"}}}})
		d, err := reviewPlan(plan, input, "backend", "1")
		if err != nil {
			t.Fatal(err)
		}
		return d
	}
	first := digest("inventory", "script", "one", "connection")
	if first != digest("inventory", "script", "two", "connection") {
		t.Fatal("approval changed on re-encryption")
	}
	if first == digest("changed", "script", "one", "connection") || first == digest("inventory", "changed", "one", "connection") {
		t.Fatal("approval failed to bind host or script")
	}
	if digest("inventory", "script", "one", "other") == digest("inventory", "script", "two", "other") {
		t.Fatal("unrelated secret ignored")
	}
}

func TestPlanApprovalTreatsOnlyDependenciesAsSets(t *testing.T) {
	digest := func(dependencies, subnets []string) string {
		t.Helper()
		goal := map[string]any{
			"type": "aws:autoscaling/group:Group", "protect": true,
			"dependencies":         dependencies,
			"propertyDependencies": map[string][]string{"tags": dependencies},
			"inputDiff":            map[string]any{"adds": map[string]any{"vpcZoneIdentifiers": subnets}},
		}
		plan, _ := json.Marshal(map[string]any{"resourcePlans": map[string]any{"nodes": map[string]any{"goal": goal, "steps": []string{"create"}}}})
		d, err := reviewPlan(plan, "request", "backend", "1")
		if err != nil {
			t.Fatal(err)
		}
		return d
	}
	a, b := []string{"first", "second"}, []string{"second", "first"}
	want := digest(a, a)
	if digest(b, a) != want || digest(a[:1], a) == want || digest(a, b) == want {
		t.Fatal("approval must bind every dependency and ordered provider input")
	}
}

func TestStackApprovalIgnoresOnlyEncryptedExportPredictions(t *testing.T) {
	digest := func(diff, field, ciphertext string) string {
		t.Helper()
		goal := map[string]any{"type": "pulumi:pulumi:Stack", diff: map[string]any{
			"adds": map[string]any{field: map[string]any{res.SigKey: res.SecretSig, "ciphertext": ciphertext}},
		}}
		plan, _ := json.Marshal(map[string]any{"resourcePlans": map[string]any{"stack": map[string]any{"goal": goal, "steps": []string{"create"}}}})
		d, err := reviewPlan(plan, "inventory", "backend", "1")
		if err != nil {
			t.Fatal(err)
		}
		return d
	}
	for _, field := range []string{"inventory", "connection", "other"} {
		if digest("inputDiff", field, "one") == digest("inputDiff", field, "two") {
			t.Fatalf("ignored stack input %s", field)
		}
		stable := digest("outputDiff", field, "one") == digest("outputDiff", field, "two")
		if stable != (field != "other") {
			t.Fatalf("unexpected handling of stack export %s", field)
		}
	}
}
