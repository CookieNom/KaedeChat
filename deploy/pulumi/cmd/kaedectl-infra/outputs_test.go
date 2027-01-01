package main

import (
	"strings"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/infra"
	"github.com/pulumi/pulumi/sdk/v3/go/auto"
)

func TestProvisionChecksProviderOutputs(t *testing.T) {
	const ip = "10.12.0.5"
	const network = "46aa7a82-abaa-437a-a7b1-a654aff98b6c"
	for provider, link := range map[string]any{
		"openstack": map[string]any{"fixedIpV4": ip, "uuid": network},
		"hcloud":    map[string]any{"ip": ip},
		"proxmoxve": []any{ip},
	} {
		in := infra.Input{Request: infra.Request{Provider: provider, Resources: []infra.Node{{Name: "node", Zone: "a", Addresses: []string{ip}}}}}
		if provider == "openstack" {
			in.Request.Network = network
		}
		node := map[string]any{"id": "12", "zone": "a", "interfaces": []any{link}}
		out := auto.OutputMap{"inventory": {Value: map[string]any{"node": node}, Secret: true}}
		if verifyOutput(out, in) != nil {
			t.Fatalf("valid %s observation rejected", provider)
		}
		if provider == "openstack" {
			node["interfaces"] = []any{
				map[string]any{"fixedIpV4": ip, "uuid": "0f765fa3-05ae-44d4-a5ae-7d8155133154"},
				map[string]any{"fixedIpV4": "10.12.0.6", "uuid": network},
			}
			if verifyOutput(out, in) == nil {
				t.Fatal("accepted a fixed IP on the wrong OpenStack network")
			}
			node["interfaces"] = []any{link}
		}
		for field, bad := range map[string]any{"id": "", "zone": "b", "interfaces": []any{map[string]any{"address": ip}}} {
			old := node[field]
			node[field] = bad
			if verifyOutput(out, in) == nil {
				t.Errorf("invalid %s %s accepted", provider, field)
			}
			node[field] = old
		}
		if verifyOutput(auto.OutputMap{"inventory": {Value: in.Request.Resources, Secret: true}}, in) == nil {
			t.Fatal("accepted requested data as provider outputs")
		}
	}
}

func TestProvisionChecksSecretEKSConnection(t *testing.T) {
	in := infra.Input{Request: infra.Request{Provider: "aws", Stack: "demo", Region: "eu-west-1", EKSRole: "arn:aws:iam::123456789012:role/demo"}}
	const connection = `{"current-context":"test","contexts":[{"name":"test","context":{"cluster":"c","user":"u"}}],"clusters":[{"name":"c","cluster":{"server":"https://example.test","certificate-authority-data":"Y2E="}}],"users":[{"name":"u","user":{"exec":{"command":"aws","args":["--region","eu-west-1","eks","get-token","--cluster-name","demo","--output","json","--role","arn:aws:iam::123456789012:role/demo"]}}}]}`
	check := func(raw string, secret bool) error {
		return verifyOutput(auto.OutputMap{"connection": {Secret: secret, Value: raw}}, in)
	}
	if check(connection, true) != nil {
		t.Fatal("valid EKS connection rejected")
	}
	if check(connection, false) == nil {
		t.Fatal("plaintext connection accepted")
	}
	for _, bad := range []string{"", "{}", strings.Replace(connection, "demo", "other", 1), strings.Replace(connection, "role/demo", "role/other", 1), strings.Replace(connection, "https", "http", 1), strings.Replace(connection, "Y2E=", "", 1)} {
		if check(bad, true) == nil {
			t.Fatal("invalid EKS connection accepted")
		}
	}
}
