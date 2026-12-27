package platform

import "strconv"

// The reporter never mounts PGDATA. Attaching a second pod to an RWO
// claim could keep the old node attached during a CNPG failover.
func (s Spec) capacityReporter(credential, image string) object {
	r := s.Assessment.Request
	instances := 1
	if r.HA {
		instances = 3
	}
	labels := object{"app": "cnpg-capacity", "app.kubernetes.io/part-of": "kaede"}
	command := []string{"python", "-m", "app.core.cnpg_capacity"}
	container := object{
		"name": "capacity", "image": image, "command": command, "imagePullPolicy": "IfNotPresent",
		"env": []object{
			{"name": "CNPG_INSTANCES", "value": strconv.Itoa(instances)},
			{"name": "KAEDE_DRAGONFLY_URL_FILE", "value": "/run/secrets/broker"},
		},
		"volumeMounts": []object{
			{"name": "api", "mountPath": "/etc/kaede/api", "readOnly": true},
			{"name": "capacity-credentials", "mountPath": "/run/secrets", "readOnly": true},
			{"name": "kubelet-ca", "mountPath": "/etc/kaede/kubelet", "readOnly": true},
		},
		"resources":       object{"requests": object{"cpu": "10m", "memory": "64Mi"}},
		"securityContext": object{"allowPrivilegeEscalation": false, "readOnlyRootFilesystem": true, "capabilities": object{"drop": []string{"ALL"}}},
		"readinessProbe":  object{"exec": object{"command": append(command, "--check")}, "periodSeconds": 10, "timeoutSeconds": 5, "failureThreshold": 1},
		"livenessProbe":   object{"exec": object{"command": append(command, "--check")}, "periodSeconds": 30, "timeoutSeconds": 5, "failureThreshold": 8},
	}
	pod := object{
		"serviceAccountName": "kaede-cnpg-capacity", "enableServiceLinks": false, "automountServiceAccountToken": false,
		"securityContext": object{"runAsNonRoot": true, "runAsUser": 10001, "runAsGroup": 10001, "seccompProfile": object{"type": "RuntimeDefault"}},
		"containers":      []object{container},
		"volumes": []object{
			{"name": "api", "projected": object{"defaultMode": 0444, "sources": []object{
				{"serviceAccountToken": object{"path": "token", "expirationSeconds": 3600}},
				{"configMap": object{"name": "kube-root-ca.crt", "items": []object{{"key": "ca.crt", "path": "ca.crt"}}}},
				{"downwardAPI": object{"items": []object{{"path": "namespace", "fieldRef": object{"apiVersion": "v1", "fieldPath": "metadata.namespace"}}}}},
			}}},
			{"name": "capacity-credentials", "secret": object{"secretName": credential, "defaultMode": 0444}},
			{"name": "kubelet-ca", "configMap": object{"name": "kaede-kubelet-ca", "optional": true}},
		},
	}
	return item("apps/v1", "Deployment", r.Namespace, "cnpg-capacity", object{
		"replicas": 1, "strategy": object{"type": "Recreate"}, "selector": object{"matchLabels": labels},
		"template": object{"metadata": object{"labels": labels}, "spec": pod},
	})
}
