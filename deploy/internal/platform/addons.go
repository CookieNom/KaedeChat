package platform

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"regexp"
	"sort"
	"strings"

	"go.yaml.in/yaml/v3"
)

// One signed component per request. Discovery and webhook prerequisites are
// rechecked between components, before unrelated controllers can be installed.
type Component struct {
	Name     string
	Version  string
	Objects  []object
	Requires []string
}

var prerequisites = map[string][]string{
	"gateway-api":                {},
	"cert-manager":               {},
	"envoy-gateway":              {"gateway.networking.k8s.io/v1", "cert-manager.io/v1"},
	"cloudnative-pg":             {"cert-manager.io/v1"},
	"plugin-barman-cloud":        {"postgresql.cnpg.io/v1", "cert-manager.io/v1"},
	"infisical-secrets-operator": {},
	"kyverno":                    {},
	"monitoring":                 {},
	"opentelemetry":              {"cert-manager.io/v1"},
}
var version = regexp.MustCompile(`^[0-9]+\.[0-9]+\.[0-9]+$`)
var resourceName = regexp.MustCompile(`^[a-z0-9][a-z0-9.-]{0,251}[a-z0-9]$`)

func Artifact(name, v string, ha bool) (string, error) {
	if _, ok := prerequisites[name]; !ok || !version.MatchString(v) {
		return "", errors.New("select a supported component with an exact X.Y.Z version")
	}
	if ha {
		if name != "cloudnative-pg" {
			return "", errors.New("the HA component variant requires cloudnative-pg")
		}
		name += "-ha"
	}
	return "platform-" + name + "-" + v + ".yaml", nil
}
func scope(kind string) (bool, int) {
	switch kind {
	case "CustomResourceDefinition":
		return true, 1
	case "ClusterRole", "ClusterRoleBinding":
		return true, 2
	case "ServiceAccount", "Role", "RoleBinding", "ConfigMap", "NetworkPolicy", "Service":
		return false, 3
	case "Deployment", "StatefulSet", "DaemonSet":
		return false, 4
	case "MutatingWebhookConfiguration", "ValidatingWebhookConfiguration":
		return true, 5
	case "HorizontalPodAutoscaler", "PodDisruptionBudget":
		return false, 6
	}
	return false, 0
}
func parseImages(v any) error {
	switch o := v.(type) {
	case object:
		for k, child := range o {
			if k == "image" {
				ref, ok := child.(string)
				if !ok || !image.MatchString(ref) {
					return errors.New("component images must be digest pinned")
				}
			}
			if err := parseImages(child); err != nil {
				return err
			}
		}
	case []any:
		for _, child := range o {
			if err := parseImages(child); err != nil {
				return err
			}
		}
	}
	return nil
}

const Owner = "kaede.chat/platform-component"
const Release = "kaede.chat/platform-version"

func ParseComponent(name, v, namespace string, raw []byte) (Component, error) {
	out := Component{Name: name, Version: v, Requires: prerequisites[name]}
	if _, err := Artifact(name, v, false); err != nil {
		return out, err
	}
	if !label.MatchString(namespace) || len(raw) > 64<<20 {
		return out, errors.New("invalid component target or asset size")
	}
	d := yaml.NewDecoder(bytes.NewReader(raw))
	seen := map[string]bool{}
	for {
		var doc object
		err := d.Decode(&doc)
		if err == io.EOF {
			break
		}
		if err != nil {
			return out, errors.New("invalid component YAML")
		}
		if doc == nil {
			continue
		}
		kind, _ := doc["kind"].(string)
		cluster, order := scope(kind)
		meta, _ := doc["metadata"].(object)
		id, _ := meta["name"].(string)
		ns, _ := meta["namespace"].(string)
		key := kind + "/" + id
		if order == 0 || !resourceName.MatchString(id) || seen[key] || cluster && ns != "" || !cluster && ns != namespace {
			return out, errors.New("unapproved, out-of-scope or duplicate component object")
		}
		if name == "gateway-api" && (kind != "CustomResourceDefinition" || !strings.HasSuffix(id, ".gateway.networking.k8s.io")) {
			return out, errors.New("gateway-api accepts only Gateway API CRDs")
		}
		if meta["ownerReferences"] != nil || meta["resourceVersion"] != nil || doc["status"] != nil {
			return out, errors.New("remove live ownership information before packaging")
		}
		if kind != "CustomResourceDefinition" {
			if err = parseImages(doc); err != nil {
				return out, err
			}
		}
		labels, _ := meta["labels"].(object)
		if labels == nil {
			labels = object{}
			meta["labels"] = labels
		}
		if labels[Owner] != nil && labels[Owner] != name {
			return out, errors.New("unexpected component ownership")
		}
		labels[Owner] = name
		labels[Release] = v
		seen[key] = true
		out.Objects = append(out.Objects, doc)
	}
	if len(out.Objects) == 0 {
		return out, fmt.Errorf("empty component %s", name)
	}
	sort.SliceStable(out.Objects, func(i, j int) bool {
		_, a := scope(out.Objects[i]["kind"].(string))
		_, b := scope(out.Objects[j]["kind"].(string))
		return a < b
	})
	return out, nil
}
