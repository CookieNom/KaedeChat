package platform

import (
	"encoding/json"
	"errors"
	"fmt"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/release"
)

const KyvernoVersion = "1.20.0"
const AdmissionFailure = "kaede-release-pin"
const PolicyKind = "ImageValidatingPolicy"

// SignedServices lists optional workloads whose upstream images were replaced
// by the release workflow. Older releases still use upstream digests.
func SignedServices(m *release.Manifest) []string {
	var roles []string
	for _, role := range []string{"livekit", "prometheus"} {
		if strings.HasPrefix(m.Images[role], "ghcr.io/cookienom/kaedechat/"+role+"@sha256:") {
			roles = append(roles, role)
		}
	}
	return roles
}

// ImagePolicy protects direct application pods only. The release workflow
// signs first-party images, while vendor digests are checked by kaedectl.
// Include the previous verified release while rolling out a compatible pair.
func ImagePolicy(namespace string, enforce bool, manifests ...*release.Manifest) (Component, error) {
	component := Component{Name: "kaede-images", Version: KyvernoVersion, Requires: []string{"policies.kyverno.io/v1"}}
	if !label.MatchString(namespace) || len(manifests) < 1 || len(manifests) > 2 {
		return component, errors.New("select a namespace and one release or a compatible pair")
	}
	var identities []object
	allowed := map[string][]string{}
	roles := map[string]string{}
	for _, m := range manifests {
		if m == nil || !version.MatchString(m.Version) {
			return component, errors.New("expected a stable server release")
		}
		for _, role := range append([]string{"backend", "frontend", "clamav"}, SignedServices(m)...) {
			ref := m.Images[role]
			if !image.MatchString(ref) || roles[ref] != "" && roles[ref] != role {
				return component, errors.New("expected distinct pinned application images")
			}
			roles[ref] = role
			allowed[role] = append(allowed[role], ref)
		}
		identities = append(identities, object{"subject": "https://github.com/CookieNom/KaedeChat/.github/workflows/server-release.yml@refs/tags/server-v" + m.Version, "issuer": "https://token.actions.githubusercontent.com"})
	}
	actions := []string{"Audit", "Warn"}
	if enforce {
		actions = []string{"Deny"}
	}
	role := "object.metadata.labels['app']"
	apps := "'api','public','frontend','clamav','gateway','photodna','worker','scheduler','migrate','preflight','storage-init','cnpg-capacity'"
	var selectImage strings.Builder
	for _, name := range []string{"frontend", "clamav", "livekit", "prometheus"} {
		if len(allowed[name]) == 0 {
			continue
		}
		if name != "frontend" && name != "clamav" {
			apps += ",'" + name + "'"
		}
		refs, _ := json.Marshal(allowed[name])
		fmt.Fprintf(&selectImage, "%s == '%s' ? c.image in %s : ", role, name, refs)
	}
	backend, _ := json.Marshal(allowed["backend"])
	match := fmt.Sprintf("('app' in object.metadata.labels) && (%s in [%s] || %s.startsWith('worker-'))", role, apps, role)
	pins := fmt.Sprintf("!has(object.spec.initContainers) && !has(object.spec.ephemeralContainers) && object.spec.containers.all(c, %sc.image in %s)", selectImage.String(), backend)
	spec := object{
		// Kyverno's background scanner cannot list the ephemeralcontainers
		// subresource. Keep its admission rule without requiring extra RBAC.
		"evaluation":               object{"background": object{"enabled": false}},
		"validationActions":        actions,
		"failurePolicy":            "Fail",
		"validationConfigurations": object{"mutateDigest": false, "verifyDigest": true, "required": true},
		"matchConstraints": object{
			"namespaceSelector": object{"matchLabels": object{"kubernetes.io/metadata.name": namespace}},
			"objectSelector":    object{"matchLabels": object{"app.kubernetes.io/part-of": "kaede"}},
			"resourceRules":     []object{{"apiGroups": []string{""}, "apiVersions": []string{"v1"}, "operations": []string{"CREATE", "UPDATE"}, "resources": []string{"pods", "pods/ephemeralcontainers"}}},
		},
		"matchConditions":      []object{{"name": "application", "expression": match}},
		"autogen":              object{"podControllers": object{"controllers": []string{}}},
		"matchImageReferences": []object{{"glob": "*"}},
		"attestors":            []object{{"name": "kaede", "cosign": object{"keyless": object{"identities": identities}, "ctlog": object{"url": "https://rekor.sigstore.dev"}}}},
		"validations": []object{
			{"expression": pins, "message": AdmissionFailure},
			{"expression": "images.containers.all(image, verifyImageSignatures(image, [attestors.kaede]) > 0)", "message": "kaede-release-signer"},
		},
	}
	component.Objects = []object{{"apiVersion": "policies.kyverno.io/v1", "kind": PolicyKind, "metadata": object{"name": "kaede-images-" + namespace, "labels": object{Owner: component.Name, Release: KyvernoVersion}}, "spec": spec}}
	return component, nil
}
