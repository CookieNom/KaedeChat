package main

import (
	"errors"
	"fmt"
	"net/netip"
	"strconv"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/infra"
	p "github.com/pulumi/pulumi/sdk/v3/go/pulumi"
)

// Use Pulumi's wire tokens for the pinned provider schemas. Only the selected
// provider plugin needs to be present on the operator host.
type resource struct {
	p.CustomResourceState
	Networks         p.ArrayOutput  `pulumi:"networks"`
	IPv4Address      p.StringOutput `pulumi:"ipv4Address"`
	IPv4Addresses    p.ArrayOutput  `pulumi:"ipv4Addresses"`
	Location         p.StringOutput `pulumi:"location"`
	AvailabilityZone p.StringOutput `pulumi:"availabilityZone"`
	NodeName         p.StringOutput `pulumi:"nodeName"`
}
type awsProvider struct{ p.ProviderResourceState }
type managedCluster struct {
	p.ResourceState
	SecurityGroup p.StringOutput `pulumi:"clusterSecurityGroupId"`
	Connection    p.StringOutput `pulumi:"kubeconfigJson"`
}

func register(ctx *p.Context, plugin, token, name string, inputs p.Map) (*resource, error) {
	var res resource
	opts := []p.ResourceOption{p.Version(infra.Plugins[plugin]), p.Protect(true)}
	if token == "proxmoxve:index/vmLegacy:VmLegacy" {
		// The provider defaults an unset speed to zero but reads it back as null.
		// Leave throughput limits to the operator. Keep disk sizing under review.
		opts = append(opts, p.IgnoreChanges([]string{"disks[0].speed"}))
	}
	err := ctx.RegisterResource(token, name, inputs, &res, opts...)
	return &res, err
}
func provision(ctx *p.Context, r infra.Request) error {
	labels := p.StringMap{"managed-by": p.String("kaedectl"), "kaede-stack": p.String(r.Stack)}
	switch r.Provider {
	case "aws":
		var provider awsProvider
		// The EKS component does not propagate its tags to the node launch template.
		config := p.Map{
			"region":      p.String(r.Region),
			"assumeRoles": p.Array{p.Map{"roleArn": p.String(r.EKSRole)}},
			"defaultTags": p.Map{"tags": labels},
		}
		if err := ctx.RegisterResource("pulumi:providers:aws", "region", config, &provider, p.Version(infra.Plugins["aws"]), p.Protect(true)); err != nil {
			return err
		}
		var cluster managedCluster
		count := 2
		if r.HA {
			count = 3
		}
		inputs := p.Map{"name": p.String(r.Stack), "vpcId": p.String(r.Network), "privateSubnetIds": p.ToStringArray(r.Subnets), "instanceType": p.String(r.Size), "minSize": p.Int(count), "desiredCapacity": p.Int(count), "maxSize": p.Int(count + 1), "endpointPrivateAccess": p.Bool(true), "endpointPublicAccess": p.Bool(false), "nodeRootVolumeEncrypted": p.Bool(true), "deletionProtection": p.Bool(true)}
		// The pinned component grants cluster admin to the creating role.
		// Use AWS access entries so bootstrap does not need aws-auth writes.
		inputs["version"] = p.String(r.EKSVersion)
		inputs["nodeAmiId"] = p.String(r.Image)
		inputs["nodeAssociatePublicIpAddress"] = p.Bool(false)
		inputs["authenticationMode"] = p.String("API")
		inputs["providerCredentialOpts"] = p.Map{"roleArn": p.String(r.EKSRole)}
		inputs["tags"] = labels
		if err := ctx.RegisterRemoteComponentResource("eks:index:Cluster", r.Stack, inputs, &cluster, p.Version(infra.Plugins["eks"]), p.Providers(&provider), p.Protect(true), p.AdditionalSecretOutputs([]string{"kubeconfig", "kubeconfigJson"})); err != nil {
			return err
		}
		var api resource
		rule := p.Map{
			"type": p.String("ingress"), "protocol": p.String("tcp"),
			"fromPort": p.Int(443), "toPort": p.Int(443),
			"securityGroupId":       cluster.SecurityGroup,
			"sourceSecurityGroupId": p.String(r.OperatorGroup),
		}
		if err := ctx.RegisterResource("aws:ec2/securityGroupRule:SecurityGroupRule", r.Stack+"-operator-api", rule, &api, p.Provider(&provider), p.Version(infra.Plugins["aws"]), p.Protect(true)); err != nil {
			return err
		}
		if err := storage(ctx, r, &provider, &cluster, labels); err != nil {
			return err
		}
		ctx.Export("connection", p.ToSecret(cluster.Connection))
		return nil
	}
	var subnet *resource
	if r.Provider == "hcloud" {
		network, err := register(ctx, "hcloud", "hcloud:index/network:Network", r.Stack, p.Map{"labels": labels, "ipRange": p.String(r.Network), "name": p.String(r.Stack), "deleteProtection": p.Bool(true)})
		if err != nil {
			return err
		}
		subnet, err = register(ctx, "hcloud", "hcloud:index/networkSubnet:NetworkSubnet", r.Stack+"-nodes", p.Map{"networkId": network.ID().ApplyT(func(id p.ID) (int, error) { return strconv.Atoi(string(id)) }), "networkZone": p.String(r.Region), "type": p.String("cloud"), "ipRange": p.String(r.Subnets[0])})
		if err != nil {
			return err
		}
	}
	observations := p.Map{}
	for _, n := range r.Resources {
		name := r.Stack + "-" + n.Name
		args := p.Map{"name": p.String(name)}
		var token string
		switch r.Provider {
		case "proxmoxve":
			token = "proxmoxve:index/vmLegacy:VmLegacy"
			template, _ := strconv.Atoi(r.Image)
			vm := r.Proxmox
			if vm == nil {
				return errors.New("missing Proxmox VM sizing")
			}
			store := p.String(vm.Datastore)
			args["tags"] = p.ToStringArray([]string{"kaede-stack-" + r.Stack, "managed-by-kaedectl"})
			args["vmId"] = p.Int(n.VMID)
			args["operatingSystem"] = p.Map{"type": p.String("l26")}
			// An empty fileId selects the host's physical drive and requires Sys.Console.
			args["cdrom"] = p.Map{"fileId": p.String("none"), "interface": p.String("ide3")}
			args["clone"] = p.Map{"vmId": p.Int(template), "full": p.Bool(true), "nodeName": p.String(r.Region), "datastoreId": store}
			args["cpu"] = p.Map{"cores": p.Int(vm.Cores), "sockets": p.Int(1), "type": p.String(vm.CPUType)}
			args["memory"] = p.Map{"dedicated": p.Int(vm.MemoryMiB)}
			args["disks"] = p.Array{p.Map{"interface": p.String(vm.Interface), "size": p.Int(vm.DiskGiB), "datastoreId": store}}
			args["nodeName"] = p.String(n.Zone)
			device := p.Map{"bridge": p.String(r.Network), "firewall": p.Bool(true)}
			if n.MACAddress != "" {
				device["macAddress"] = p.String(strings.ToUpper(n.MACAddress))
			}
			args["networkDevices"] = p.Array{device}
			bits := netip.MustParsePrefix(r.Subnets[0]).Bits()
			args["initialization"] = p.Map{"datastoreId": store, "userAccount": p.Map{"username": p.String(n.User), "keys": p.StringArray{p.String(r.SSHKey)}}, "ipConfigs": p.Array{p.Map{"ipv4": p.Map{"address": p.String(fmt.Sprintf("%s/%d", n.Addresses[0], bits)), "gateway": p.String(r.Gateway)}}}}
			args["protection"] = p.Bool(true)
			args["agent"] = p.Map{"enabled": p.Bool(true)}
		case "openstack":
			token = "openstack:compute/instance:Instance"
			args["metadata"] = labels
			args["imageId"] = p.String(r.Image)
			args["region"] = p.String(r.Region)
			args["flavorId"] = p.String(r.Size)
			args["availabilityZone"] = p.String(n.Zone)
			args["keyPair"] = p.String(r.SSHKey)
			args["securityGroups"] = p.StringArray{p.String(r.Firewall)}
			args["networks"] = p.Array{p.Map{"uuid": p.String(r.Network), "fixedIpV4": p.String(n.Addresses[0])}}
		case "hcloud":
			token = "hcloud:index/server:Server"
			firewall, _ := strconv.Atoi(r.Firewall)
			args["location"] = p.String(n.Zone)
			args["labels"] = labels
			args["serverType"] = p.String(r.Size)
			args["image"] = p.String(r.Image)
			args["sshKeys"] = p.StringArray{p.String(r.SSHKey)}
			args["networks"] = p.Array{p.Map{"subnetId": subnet.ID(), "ip": p.String(n.Addresses[0]), "aliasIps": p.StringArray{}}}
			args["firewallIds"] = p.IntArray{p.Int(firewall)}
			args["deleteProtection"] = p.Bool(true)
			args["rebuildProtection"] = p.Bool(true)
		default:
			return errors.New("unknown provisioning adapter")
		}
		node, err := register(ctx, r.Provider, token, name, args)
		if err != nil {
			return err
		}
		// Keep routing details in encrypted stack state. SSH host keys,
		// disks and reachability still require independent observation.
		observed := p.Map{"id": node.ID()}
		switch r.Provider {
		case "proxmoxve":
			observed["zone"] = node.NodeName
			observed["interfaces"] = node.IPv4Addresses
		case "openstack":
			observed["zone"] = node.AvailabilityZone
			observed["interfaces"] = node.Networks
		case "hcloud":
			observed["ssh_address"] = node.IPv4Address
			observed["zone"] = node.Location
			observed["interfaces"] = node.Networks
		}
		observations[n.Name] = observed
	}
	ctx.Export("inventory", p.ToSecret(observations))
	return nil
}
