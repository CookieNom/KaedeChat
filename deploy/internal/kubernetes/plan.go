package kubernetes

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"maps"
	"reflect"
	"regexp"
	"sort"
	"strconv"
)

type Object = map[string]any

type Resource struct {
	Kind string `json:"kind"`
	Name string `json:"name"`
}

type Change struct {
	Resource
	Action      string `json:"action"`
	Drift       bool   `json:"drift"`
	Maintenance bool   `json:"maintenance"`
}

func (r Resource) qualifiedKind() string {
	switch r.Kind {
	case "Cluster", "ScheduledBackup":
		return r.Kind + ".postgresql.cnpg.io"
	case "HTTPRoute":
		return "httproutes.gateway.networking.k8s.io"
	default:
		return r.Kind
	}
}
func (r Resource) protected() bool {
	switch r.Kind {
	case "Namespace", "PersistentVolumeClaim", "StatefulSet", "Cluster", "ScheduledBackup":
		return true
	}
	return false
}
func (r Resource) disruptive() bool {
	if r.protected() {
		return true
	}
	switch r.Name {
	case "livekit", "api-bridge", "caddy-bridge", "grafana-bridge", "loki":
		return true
	}
	return false
}

func index(ns string, items []Object) (map[Resource]Object, error) {
	result := map[Resource]Object{}
	for _, item := range items {
		meta, _ := item["metadata"].(Object)
		name, _ := meta["name"].(string)
		kind, _ := item["kind"].(string)
		switch kind {
		case "Namespace":
			if name != ns {
				return nil, errors.New("unexpected namespace")
			}
		case "Deployment", "StatefulSet", "Job", "Service", "ConfigMap", "Secret", "PersistentVolumeClaim", "NetworkPolicy", "Ingress", "ServiceAccount", "Cluster", "ScheduledBackup", "PodDisruptionBudget", "HTTPRoute":
			if meta["namespace"] != ns {
				return nil, errors.New("resource outside target namespace")
			}
		default:
			return nil, errors.New("unsupported resource kind")
		}
		key := Resource{kind, name}
		if !label.MatchString(name) || result[key] != nil {
			return nil, errors.New("invalid or duplicate resource")
		}
		result[key] = item
	}
	return result, nil
}

// Compare only exact binary quantities Kubernetes emits for these claims.
// Unknown formats continue through ordinary drift detection.
var storageQuantity = regexp.MustCompile(`^([1-9][0-9]{0,8})(Mi|Gi|Ti|Pi)$`)

func storageMi(raw string) int64 {
	m := storageQuantity.FindStringSubmatch(raw)
	if m == nil {
		return 0
	}
	value, _ := strconv.ParseInt(m[1], 10, 64)
	return value * map[string]int64{"Mi": 1, "Gi": 1024, "Ti": 1 << 20, "Pi": 1 << 30}[m[2]]
}
func storageRequest(obj Object) string {
	for _, k := range []string{"spec", "resources", "requests"} {
		obj, _ = obj[k].(Object)
	}
	value, _ := obj["storage"].(string)
	return value
}
func withStorage(obj Object, value string) Object {
	result := maps.Clone(obj)
	part := result
	for _, k := range []string{"spec", "resources", "requests"} {
		nested := maps.Clone(part[k].(Object))
		part[k] = nested
		part = nested
	}
	part["storage"] = value
	return result
}

func normalize(item Object) Object {
	delete(item, "status")
	metadata, _ := item["metadata"].(Object)
	for _, key := range []string{"managedFields", "resourceVersion", "generation", "creationTimestamp", "uid"} {
		delete(metadata, key)
	}
	return item
}

// projected compares only fields owned by the previous release, ignoring
// API defaults and controller status in a live object.
func projected(want, live any) bool {
	switch v := want.(type) {
	case Object:
		got, ok := live.(Object)
		if v["kind"] == "Secret" || v["kind"] == "ConfigMap" {
			if !reflect.DeepEqual(v["data"], got["data"]) || !reflect.DeepEqual(v["binaryData"], got["binaryData"]) {
				return false
			}
		}
		if !ok {
			return false
		}
		// Server-side apply preserves extra fields owned by a different manager.
		// Added startup commands and credential inputs can change behavior even
		// when the server's dry run shows no patch from our field manager.
		if v["image"] != nil && v["name"] != nil {
			for _, key := range []string{"command", "args", "env", "envFrom", "volumeMounts", "volumeDevices", "lifecycle"} {
				if _, owned := v[key]; !owned && got[key] != nil {
					return false
				}
			}
		}
		// NetworkPolicySpec omits empty rule lists when read back.
		for key, value := range v {
			actual, present := got[key]
			if !present && (key == "ingress" || key == "egress") && v["podSelector"] != nil {
				if rules, ok := value.([]any); ok && len(rules) == 0 {
					continue
				}
			}
			if !present || !projected(value, actual) {
				return false
			}
		}
		return true
	case []any:
		got, ok := live.([]any)
		if !ok || len(got) != len(v) {
			return false
		}
		for i := range v {
			if !projected(v[i], got[i]) {
				return false
			}
		}
		return true
	default:
		return reflect.DeepEqual(want, live)
	}
}

var versionedInput = regexp.MustCompile("-[0-9a-f]{16}$")

// Failed preflights and prior revisions retain their inputs. Only reuse
// unchanged, content-addressed Kaede inputs. Never write to a retained input.
func reusableInput(r Resource, want, live Object) bool {
	if (r.Kind != "Secret" && r.Kind != "ConfigMap") || !versionedInput.MatchString(r.Name) {
		return false
	}
	meta, _ := live["metadata"].(Object)
	labels, _ := meta["labels"].(Object)
	if labels["app.kubernetes.io/part-of"] != "kaede" || meta["deletionTimestamp"] != nil || meta["ownerReferences"] != nil {
		return false
	}
	raw, e := json.Marshal(want)
	var normalized Object
	return e == nil && json.Unmarshal(raw, &normalized) == nil && projected(normalized, live)
}

func (c *Client) Preview(ctx context.Context, previous, target []Object) ([]Change, error) {
	if err := c.verify(ctx); err != nil {
		return nil, err
	}
	// Normalize typed maps and slices in renderer output before comparing
	// against JSON returned by the API server.
	raw, err := json.Marshal(previous)
	if err != nil {
		return nil, err
	}
	var saved []Object
	if err = json.Unmarshal(raw, &saved); err != nil {
		return nil, err
	}
	old, err := index(c.target.Namespace, saved)
	if err != nil {
		return nil, err
	}
	next, err := index(c.target.Namespace, target)
	if err != nil {
		return nil, err
	}
	keys := make([]Resource, 0, len(next)+len(old))
	for r := range next {
		keys = append(keys, r)
	}
	for r := range old {
		if next[r] == nil {
			keys = append(keys, r)
		}
	}
	sort.Slice(keys, func(i, j int) bool {
		if keys[i].Kind == keys[j].Kind {
			return keys[i].Name < keys[j].Name
		}
		return keys[i].Kind < keys[j].Kind
	})
	changes := []Change{}
	for _, r := range keys {
		var live Object
		exists, err := c.get(ctx, r.qualifiedKind(), r.Name, &live)
		if err != nil {
			return nil, err
		}
		// Preserve a supervised expansion when both releases still ask for
		// the same minimum. Never edit either release inventory or mask a shrink.
		if r.Kind == "PersistentVolumeClaim" && exists && old[r] != nil && next[r] != nil {
			minimum, actual := storageRequest(old[r]), storageRequest(live)
			if minimum == storageRequest(next[r]) && storageMi(minimum) > 0 && storageMi(actual) >= storageMi(minimum) && actual != minimum {
				old[r] = withStorage(old[r], actual)
				next[r] = withStorage(next[r], actual)
			}
		}
		change := Change{Resource: r, Maintenance: r.disruptive() && len(old) > 0, Drift: old[r] != nil && (!exists || !projected(old[r], live))}
		switch {
		case next[r] == nil:
			if !exists {
				continue
			}
			change.Action = "delete"
			if r.protected() || r.Kind == "Secret" || r.Kind == "ConfigMap" {
				change.Action = "retain"
			}
		case !exists:
			change.Action = "create"
		case old[r] == nil && r.Kind != "Namespace":
			change.Action = "ownership-conflict"
			if len(old) > 0 && reusableInput(r, next[r], live) {
				change.Action = "reuse"
			}
		default:
			data, err := json.Marshal(next[r])
			if err != nil {
				return nil, err
			}
			out, err := c.run(ctx, data, "apply", "--dry-run=server", "--server-side", "--field-manager=kaede", "-f", "-", "-o", "json")
			if err != nil {
				return nil, err
			}
			var proposed Object
			if json.Unmarshal(bytes.TrimSpace(out), &proposed) != nil || proposed == nil {
				return nil, errors.New("invalid server-side preview")
			}
			if reflect.DeepEqual(normalize(live), normalize(proposed)) && !change.Drift {
				continue
			}
			change.Action = "update"
		}
		changes = append(changes, change)
	}
	return changes, nil
}
