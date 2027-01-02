// Command stage-platform prepares selected upstream components for signing.
// It takes local release inputs only. It does not contact a cluster.
package main

import (
	"bytes"
	"crypto/sha256"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/platform"
	"go.yaml.in/yaml/v3"
)

const gatewayVersion = "1.4.1"
const cnpgVersion = "1.31.0"
const cnpgChecksum = "8c21ba315125dc9b32f7c7e91dd25afd417b13865d5d4b1fd924b3387a404520"
const patchedImage = "ghcr.io/cookienom/kaedechat/cnpg:" + cnpgVersion
const cnpgImage = "ghcr.io/cloudnative-pg/cloudnative-pg:" + cnpgVersion

func main() {
	if len(os.Args) != 3 && len(os.Args) != 5 {
		fmt.Fprintln(os.Stderr, "usage: stage-platform ASSETS GATEWAY_MODULE [CNPG_MANIFEST IMAGE_DIGEST]")
		os.Exit(2)
	}
	if err := stage(os.Args[1], os.Args[2], os.Args[3:]); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func stage(dest, module string, cnpg []string) error {
	files, err := filepath.Glob(filepath.Join(module, "config", "crd", "standard", "gateway.networking.k8s.io_*.yaml"))
	if err != nil || len(files) == 0 {
		return errors.New("Gateway API standard CRDs unavailable")
	}
	var raw bytes.Buffer
	for _, file := range files {
		data, err := os.ReadFile(file)
		if err != nil {
			return err
		}
		raw.WriteString("---\n")
		raw.Write(data)
		raw.WriteString("\n")
	}
	if err := packageComponent(dest, "gateway-api", gatewayVersion, "gateway-system", raw.Bytes(), false); err != nil {
		return err
	}
	if len(cnpg) == 0 {
		return nil
	}
	image, digest := cnpgImage, cnpg[1]
	if value, ok := strings.CutPrefix(digest, patchedImage+"@"); ok {
		image, digest = patchedImage, value
	}
	data, err := os.ReadFile(cnpg[0])
	if err != nil || fmt.Sprintf("%x", sha256.Sum256(data)) != cnpgChecksum || !regexp.MustCompile(`^sha256:[0-9a-f]{64}$`).MatchString(digest) {
		return errors.New("invalid CloudNativePG upstream checksum or image digest")
	}
	// Pin both the Deployment and OPERATOR_IMAGE_NAME used to bootstrap database pods.
	if bytes.Count(data, []byte(cnpgImage)) != 2 {
		return errors.New("unexpected CloudNativePG image")
	}
	data = bytes.ReplaceAll(data, []byte(cnpgImage), []byte(image+"@"+digest))
	for _, ha := range []bool{false, true} {
		if err := packageComponent(dest, "cloudnative-pg", cnpgVersion, "cnpg-system", data, ha); err != nil {
			return err
		}
	}
	return nil
}

// Drop generated status and the pre-existing Namespace itself. The installer
// only manages approved kinds in an explicitly selected existing namespace.
func packageComponent(dest, name, version, ns string, raw []byte, ha bool) error {
	decoder := yaml.NewDecoder(bytes.NewReader(raw))
	var clean bytes.Buffer
	encoder := yaml.NewEncoder(&clean)
	required := map[string]bool{}
	if name == "gateway-api" {
		for _, kind := range []string{"gatewayclasses", "gateways", "httproutes", "grpcroutes", "referencegrants"} {
			required[kind+".gateway.networking.k8s.io"] = true
		}
	} else {
		required["cnpg-controller-manager"] = true
	}
	for {
		var obj map[string]any
		err := decoder.Decode(&obj)
		if err == io.EOF {
			break
		}
		if err != nil {
			return err
		}
		if obj == nil {
			continue
		}
		meta, _ := obj["metadata"].(map[string]any)
		id, _ := meta["name"].(string)
		if name == "cloudnative-pg" && obj["kind"] == "Namespace" && id == ns {
			continue
		}
		if name == "gateway-api" && strings.HasSuffix(id, ".gateway.networking.k8s.io") || obj["kind"] == "Deployment" {
			delete(required, id)
		}
		if ha && obj["kind"] == "Deployment" && id == "cnpg-controller-manager" {
			spec, _ := obj["spec"].(map[string]any)
			template, _ := spec["template"].(map[string]any)
			pod, _ := template["spec"].(map[string]any)
			containers, _ := pod["containers"].([]any)
			leader := false
			for _, item := range containers {
				manager, _ := item.(map[string]any)
				args, _ := manager["args"].([]any)
				if manager["name"] == "manager" && slices.Contains(args, any("--leader-elect")) {
					leader = true
				}
			}
			if !leader || spec["selector"] == nil || pod["topologySpreadConstraints"] != nil {
				return errors.New("expected leader-electing CloudNativePG manager with a selector")
			}
			spec["replicas"] = 2
			pod["topologySpreadConstraints"] = []map[string]any{{"topologyKey": "kubernetes.io/hostname", "maxSkew": 1, "minDomains": 2, "nodeTaintsPolicy": "Honor", "whenUnsatisfiable": "DoNotSchedule", "labelSelector": spec["selector"]}}
		}
		delete(obj, "status")
		if err = encoder.Encode(obj); err != nil {
			return err
		}
	}
	if err := encoder.Close(); err != nil {
		return err
	}
	if len(required) != 0 {
		return errors.New("incomplete upstream platform component")
	}
	if _, err := platform.ParseComponent(name, version, ns, clean.Bytes()); err != nil {
		return err
	}
	file, err := platform.Artifact(name, version, ha)
	if err != nil {
		return err
	}
	return os.WriteFile(filepath.Join(dest, file), clean.Bytes(), 0644)
}
