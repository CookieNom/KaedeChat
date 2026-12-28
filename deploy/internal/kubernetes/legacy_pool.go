package kubernetes

import (
	"context"
	"encoding/json"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

var combined = Resource{"Deployment", "worker"}

func routingOnly(old, next Object) bool {
	strip := func(obj Object, want bool) Object {
		raw, _ := json.Marshal(obj)
		var copy Object
		if json.Unmarshal(raw, &copy) != nil {
			return nil
		}
		spec, _ := copy["spec"].(Object)
		template, _ := spec["template"].(Object)
		pod, _ := template["spec"].(Object)
		containers, _ := pod["containers"].([]any)
		if len(containers) != 1 {
			return nil
		}
		ctr, _ := containers[0].(Object)
		env, _ := ctr["env"].([]any)
		var filtered []any
		routes, roles := false, false
		for _, item := range env {
			field, _ := item.(Object)
			switch field["name"] {
			case "KAEDE_TASK_ROUTES":
				if !want || routes || field["value"] != "roles" || len(field) != 2 {
					return nil
				}
				routes = true
			case "KAEDE_TASK_ENABLED_ROLES":
				if !want || roles || field["value"] == nil || len(field) != 2 {
					return nil
				}
				roles = true
			default:
				filtered = append(filtered, item)
			}
		}
		if routes != want || roles != want {
			return nil
		}
		ctr["env"] = filtered
		return copy
	}
	a, b := strip(old, false), strip(next, true)
	return a != nil && b != nil && sameResource(a, b)
}

func (c *Client) switchPublishers(ctx context.Context, m poolMove) error {
	for _, r := range m.publishers {
		if err := c.write(ctx, "apply", m.next[r]); err != nil {
			return err
		}
		if err := c.wait(ctx, r); err != nil {
			return err
		}
	}
	return config.AwaitDrain(ctx, c.Probe, m.next[combined] != nil)
}

func drainingWorker(original Object) Object {
	raw, _ := json.Marshal(original)
	var worker Object
	if json.Unmarshal(raw, &worker) != nil {
		return nil
	}
	spec, _ := worker["spec"].(Object)
	template, _ := spec["template"].(Object)
	pod, _ := template["spec"].(Object)
	containers, _ := pod["containers"].([]any)
	if len(containers) != 1 {
		return nil
	}
	ctr, _ := containers[0].(Object)
	env, _ := ctr["env"].([]any)
	if len(env) == 0 {
		return nil
	}
	for _, v := range env {
		field, _ := v.(Object)
		switch field["name"] {
		case "KAEDE_TASK_ROUTES", "KAEDE_TASK_ENABLED_ROLES", "KAEDE_WORKER_DRAIN_LEGACY", "KAEDE_WORKER_ROLES":
			return nil
		}
	}
	ctr["env"] = append(env, Object{"name": "KAEDE_TASK_ROUTES", "value": "roles"}, Object{"name": "KAEDE_WORKER_DRAIN_LEGACY", "value": "true"})
	return worker
}
