package platform

import (
	"encoding/json"
	"errors"
	"fmt"

	"github.com/CookieNom/KaedeChat/deploy/internal/release"
)

const KyvernoVersion = "1.20.0"
const AdmissionFailure = "kaede-release-pin"
const PolicyKind = "ImageValidatingPolicy"

// ImagePolicy protects direct application pods only. The release workflow
// signs first-party images, while vendor digests are checked by kaedectl.
// Include the previous verified release while rolling out a compatible pair.
func ImagePolicy(namespace string, enforce bool, manifests ...*release.Manifest) (Component, error) {
	component := Component{Name: "kaede-images", Version: KyvernoVersion, Requires: []string{"policies.kyverno.io/v1"}}
	if !label.MatchString(namespace) || len(manifests) < 1 || len(manifests) > 2 {
		return component, errors.New("select a namespace and one release or a compatible pair")
	}
	var identities []object
	var api, web, scanner []string
	roles := map[string]string{}
	for _, m := range manifests {
		if m == nil || !version.MatchString(m.Version) {
			return component, errors.New("expected a stable server release")
		}
		for _, role := range []string{"backend", "frontend", "clamav"} {
			ref := m.Images[role]
			if !image.MatchString(ref) || roles[ref] != "" && roles[ref] != role {
				return component, errors.New("expected distinct pinned backend, frontend and scanner images")
			}
			roles[ref] = role
		}
		api = append(api, m.Images["backend"])
		web = append(web, m.Images["frontend"])
		scanner = append(scanner, m.Images["clamav"])
		identities = append(identities, object{"subject": "https://github.com/CookieNom/KaedeChat/.github/workflows/server-release.yml@refs/tags/server-v" + m.Version, "issuer": "https://token.actions.githubusercontent.com"})
	}
	actions := []string{"Audit", "Warn"}
	if enforce {
		actions = []string{"Deny"}
	}
	backend, _ := json.Marshal(api)
	frontend, _ := json.Marshal(web)
	clamav, _ := json.Marshal(scanner)
	role := "object.metadata.labels['app']"
	match := fmt.Sprintf("('app' in object.metadata.labels) && (%s in ['api','public','frontend','clamav','gateway','photodna','worker','scheduler','migrate','preflight','storage-init','cnpg-capacity'] || %s.startsWith('worker-'))", role, role)
	pins := fmt.Sprintf("!has(object.spec.initContainers) && !has(object.spec.ephemeralContainers) && object.spec.containers.all(c, %s == 'frontend' ? c.image in %s : %s == 'clamav' ? c.image in %s : c.image in %s)", role, frontend, role, clamav, backend)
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
