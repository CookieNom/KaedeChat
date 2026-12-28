package main

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestStageGateway(t *testing.T) {
	dest, source := t.TempDir(), t.TempDir()
	dir := filepath.Join(source, "config", "crd", "standard")
	if err := os.MkdirAll(dir, 0700); err != nil {
		t.Fatal(err)
	}
	for _, kind := range []string{"gateways", "gatewayclasses", "httproutes", "grpcroutes", "referencegrants"} {
		doc := fmt.Sprintf("apiVersion: apiextensions.k8s.io/v1\nkind: CustomResourceDefinition\nmetadata:\n  name: %s.gateway.networking.k8s.io\nstatus: {}\n", kind)
		if err := os.WriteFile(filepath.Join(dir, "gateway.networking.k8s.io_"+kind+".yaml"), []byte(doc), 0600); err != nil {
			t.Fatal(err)
		}
	}
	if err := stage(dest, source, nil); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(filepath.Join(dest, "platform-gateway-api-"+gatewayVersion+".yaml"))
	if err != nil || strings.Contains(string(data), "status:") || strings.Count(string(data), "kind: CustomResourceDefinition") != 5 {
		t.Fatal("incomplete gateway release")
	}
	if err = stage(dest, source, []string{filepath.Join(dest, "platform-gateway-api-"+gatewayVersion+".yaml"), "sha256:" + strings.Repeat("2", 64)}); err == nil {
		t.Fatal("unverified CNPG source accepted")
	}
	if err = os.Remove(filepath.Join(dir, "gateway.networking.k8s.io_gateways.yaml")); err != nil {
		t.Fatal(err)
	}
	if err = stage(dest, source, nil); err == nil {
		t.Fatal("partial gateway release accepted")
	}
}

func TestStageCloudNativePG(t *testing.T) {
	raw := "kind: Namespace\nmetadata: {name: cnpg-system}\n---\nkind: Deployment\nmetadata: {name: cnpg-controller-manager, namespace: cnpg-system}\nspec:\n  template:\n    spec:\n      containers:\n      - image: " + cnpgImage
	dest := t.TempDir()
	stage := func(image string) error {
		return packageComponent(dest, "cloudnative-pg", cnpgVersion, "cnpg-system", []byte(image), false)
	}
	if stage(raw) == nil {
		t.Fatal("tag-only image accepted")
	}
	pinned := raw + "@sha256:" + strings.Repeat("1", 64)
	if err := packageComponent(dest, "cloudnative-pg", cnpgVersion, "cnpg-system", []byte(pinned), true); err == nil {
		t.Fatal("replicated manager without leader election")
	}
	ha := strings.Replace(pinned, "spec:\n  template:", "spec:\n  selector: {matchLabels: {app: cnpg}}\n  template:", 1) + "\n        name: manager\n        args: [controller, --leader-elect]\n"
	if err := packageComponent(dest, "cloudnative-pg", cnpgVersion, "cnpg-system", []byte(ha), true); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(filepath.Join(dest, "platform-cloudnative-pg-ha-"+cnpgVersion+".yaml"))
	if err != nil || !strings.Contains(string(data), "replicas: 2") || !strings.Contains(string(data), "nodeTaintsPolicy: Honor") {
		t.Fatal("missing HA operator spread", err)
	}
	if err := stage(pinned); err != nil {
		t.Fatal(err)
	}
}
