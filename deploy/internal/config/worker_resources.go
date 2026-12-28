package config

import (
	"strconv"

	"go.yaml.in/yaml/v3"
)

// ResourceBudget uses integer units so previews and Kubernetes agree without
// rounding fractional CPU or interpreting decimal storage suffixes.
type ResourceBudget struct {
	CPUMillis, MemoryMiB, ScratchMiB int
}

type WorkerResources struct {
	Requests, Limits ResourceBudget
}

func workerResources(n *yaml.Node) (*WorkerResources, error) {
	var resources WorkerResources
	if n.Kind != yaml.MappingNode || len(n.Content) != 4 {
		return nil, invalid(n, "worker resources (provide requests and limits)")
	}
	for key, budget := range map[string]*ResourceBudget{"requests": &resources.Requests, "limits": &resources.Limits} {
		node := child(n, key)
		if node == nil || node.Kind != yaml.MappingNode || len(node.Content) != 6 {
			return nil, invalid(n, "worker "+key+" (provide cpu_millis, memory_mib and scratch_mib)")
		}
		for name, target := range map[string]*int{"cpu_millis": &budget.CPUMillis, "memory_mib": &budget.MemoryMiB, "scratch_mib": &budget.ScratchMiB} {
			value := child(node, name)
			if value == nil {
				return nil, invalid(node, "missing "+name)
			}
			raw, ok := scalar(value, "integer")
			count, err := strconv.ParseInt(raw, 10, 32)
			if !ok || err != nil || count < 1 {
				return nil, invalid(value, name)
			}
			*target = int(count)
		}
	}
	r, l := resources.Requests, resources.Limits
	if r.CPUMillis > l.CPUMillis || r.MemoryMiB > l.MemoryMiB || r.ScratchMiB > l.ScratchMiB {
		return nil, invalid(n, "worker request exceeds its limit")
	}
	return &resources, nil
}

func workerResourceSchema() object {
	quantity := object{"type": "integer", "minimum": 1, "maximum": 2147483647}
	budget := object{"type": "object", "required": []string{"cpu_millis", "memory_mib", "scratch_mib"}, "additionalProperties": false, "properties": object{"cpu_millis": quantity, "memory_mib": quantity, "scratch_mib": quantity}}
	return object{"type": "object", "required": []string{"requests", "limits"}, "additionalProperties": false, "properties": object{"requests": budget, "limits": budget}}
}
