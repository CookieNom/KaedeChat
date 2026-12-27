package render

import (
	"fmt"
	"github.com/CookieNom/KaedeChat/deploy/internal/capacity"
)

// A sidecar measures the same PVC as its consumer, including ReadWriteOnce
// volumes that cannot be attached to a separate reporter on another node.
func (r *renderer) capacity(name string, pod object) {
	volumes := capacity.Volumes(name)
	if r.snapshot == nil || len(volumes) == 0 {
		return
	}
	image := r.Backend
	if r.Images != nil {
		image = capacity.Image(r.Images)
	}
	url := r.values["KAEDE_DRAGONFLY_URL"]
	if url == "" || image == "" {
		r.err = fmt.Errorf("capacity reporter requires a reporter image and broker credential")
		return
	}
	// This Secret is mounted only by the non-root sidecar. Avoid setting
	// pod fsGroup, which can change ownership of data-service volumes.
	secret := r.versioned("Secret", "capacity-"+name, settings{"broker": url})
	pod["volumes"] = append(pod["volumes"].([]object), object{"name": "capacity-credentials", "secret": object{"secretName": secret, "defaultMode": 0444}})
	mounts := []object{{"name": "capacity-credentials", "mountPath": "/run/secrets", "readOnly": true}}
	for _, v := range volumes {
		mounts = append(mounts, object{"name": v.Mount, "mountPath": v.Path(), "readOnly": true})
	}
	reporter := object{"name": "capacity", "image": image, "imagePullPolicy": "IfNotPresent", "command": capacity.Command(volumes),
		// A readiness probe on this sidecar would remove PostgreSQL from
		// service during a broker outage. Only restart a stuck reporter.
		"livenessProbe":   object{"exec": object{"command": append(capacity.Command(volumes), "--check")}, "periodSeconds": 30, "timeoutSeconds": 5, "failureThreshold": 6},
		"volumeMounts":    mounts,
		"resources":       object{"requests": object{"cpu": "10m", "memory": "32Mi"}},
		"securityContext": object{"allowPrivilegeEscalation": false, "readOnlyRootFilesystem": true, "runAsNonRoot": true, "runAsUser": 10001, "runAsGroup": 10001, "capabilities": object{"drop": []string{"ALL"}}},
		"env":             []object{{"name": "KAEDE_DRAGONFLY_URL_FILE", "value": "/run/secrets/broker"}, {"name": "CAPACITY_NODE", "valueFrom": object{"fieldRef": object{"apiVersion": "v1", "fieldPath": "spec.nodeName"}}}},
	}
	pod["containers"] = append(pod["containers"].([]object), reporter)
}
