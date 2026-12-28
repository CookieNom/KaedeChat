package config

import (
	"regexp"
	"strings"

	"go.yaml.in/yaml/v3"
)

type WorkerPlacement struct {
	NodeSelector map[string]string `json:"node_selector,omitempty"`
	Tolerations  []Toleration      `json:"tolerations,omitempty"`
}

type Toleration struct {
	Key    string `json:"key"`
	Value  string `json:"value"`
	Effect string `json:"effect"`
}

var labelPart = regexp.MustCompile(`^[A-Za-z0-9]([A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?$`)

func labelKey(key string) bool {
	prefix, name, qualified := strings.Cut(key, "/")
	if !qualified {
		return labelPart.MatchString(key)
	}
	return len(prefix) <= 253 && domain.MatchString(prefix) && labelPart.MatchString(name)
}

// Use explicit pairs so qualified Kubernetes keys remain data and cannot
// be confused with dotted configuration paths. Never infer a wildcard.
func workerPlacement(n *yaml.Node) (*WorkerPlacement, error) {
	if n.Kind != yaml.MappingNode || len(n.Content) == 0 {
		return nil, invalid(n, "worker placement")
	}
	p := new(WorkerPlacement)
	seen := map[Toleration]bool{}
	for i := 0; i < len(n.Content); i += 2 {
		kind, list := n.Content[i].Value, n.Content[i+1]
		if (kind != "node_selector" && kind != "tolerations") || list.Kind != yaml.SequenceNode || len(list.Content) == 0 {
			return nil, invalid(list, "worker placement list")
		}
		for _, pair := range list.Content {
			if pair.Kind != yaml.MappingNode {
				return nil, invalid(pair, kind)
			}
			k, v := child(pair, "key"), child(pair, "value")
			if k == nil || v == nil || k.Tag != "!!str" || v.Tag != "!!str" || !labelKey(k.Value) || (v.Value != "" && !labelPart.MatchString(v.Value)) {
				return nil, invalid(pair, "worker placement key or value")
			}
			if kind == "node_selector" {
				if p.NodeSelector == nil {
					p.NodeSelector = map[string]string{}
				}
				if _, exists := p.NodeSelector[k.Value]; exists || len(pair.Content) != 4 {
					return nil, invalid(pair, "worker node selector")
				}
				p.NodeSelector[k.Value] = v.Value
				continue
			}
			effect := child(pair, "effect")
			if len(pair.Content) != 6 || effect == nil || (effect.Value != "NoSchedule" && effect.Value != "PreferNoSchedule" && effect.Value != "NoExecute") {
				return nil, invalid(pair, "worker toleration effect")
			}
			t := Toleration{k.Value, v.Value, effect.Value}
			if seen[t] {
				return nil, invalid(pair, "duplicate worker toleration")
			}
			seen[t] = true
			p.Tolerations = append(p.Tolerations, t)
		}
	}
	return p, nil
}

func workerPlacementSchema() object {
	list := func(taint bool) object {
		required := []string{"key", "value"}
		props := object{"key": object{"type": "string", "minLength": 1, "maxLength": 317}, "value": object{"type": "string", "maxLength": 63}}
		if taint {
			required = append(required, "effect")
			props["effect"] = object{"enum": []string{"NoSchedule", "PreferNoSchedule", "NoExecute"}}
		}
		return object{"type": "array", "minItems": 1, "uniqueItems": true, "items": object{"type": "object", "required": required, "additionalProperties": false, "properties": props}}
	}
	return object{"type": "object", "minProperties": 1, "additionalProperties": false, "properties": object{"node_selector": list(false), "tolerations": list(true)}}
}
