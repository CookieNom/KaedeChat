package kubernetes

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
)

var probeDigest = regexp.MustCompile(`@sha256:[a-f0-9]{64}$`)

// CheckImages starts short-lived Jobs on the same scheduling constraints as
// each selected workload. Never run entrypoints or copy application mounts,
// environment, host networking, ports or serving labels into these Pods.
func (c *Client) CheckImages(ctx context.Context, items []Object, images map[string]string) error {
	wanted := map[string]string{}
	for role, image := range images {
		switch role {
		case "postgres", "garage", "cnpg-postgres":
			continue
		}
		if image != "" {
			wanted[image] = role
		}
	}
	seen := map[string]bool{}
	checked := map[string]bool{}
	for _, item := range items {
		if item["kind"] != "Deployment" && item["kind"] != "StatefulSet" {
			continue
		}
		spec, _ := item["spec"].(Object)
		template, _ := spec["template"].(Object)
		source, _ := template["spec"].(Object)
		var containers []struct{ Image, ImagePullPolicy string }
		raw, err := json.Marshal(source["containers"])
		if err != nil || json.Unmarshal(raw, &containers) != nil || len(containers) == 0 {
			return errors.New("invalid image check template")
		}
		for _, ctr := range containers {
			role := wanted[ctr.Image]
			if role == "" {
				continue
			}
			checked[ctr.Image] = true
			command := []string{"/bin/sh", "-ec", ":"}
			switch role {
			case "livekit":
				command = []string{"/livekit-server", "--version"}
			case "prometheus":
				command = []string{"/bin/prometheus", "--version"}
			case "grafana":
				// The distroless image does not include a shell.
				command = []string{"/usr/share/grafana/bin/grafana", "--version"}
			case "loki":
				command = []string{"/usr/bin/loki", "-version"}
			case "dragonfly":
				// Recovery mounts the broker volume before capture but
				// cannot start the broker until its snapshot is in place.
				command = []string{"/usr/local/bin/dragonfly", "--version"}
			}
			container := Object{"name": "probe", "image": ctr.Image, "command": command,
				"securityContext": Object{"allowPrivilegeEscalation": false, "readOnlyRootFilesystem": true, "runAsNonRoot": true, "runAsUser": 10001, "capabilities": Object{"drop": []string{"ALL"}}, "seccompProfile": Object{"type": "RuntimeDefault"}}}
			if ctr.ImagePullPolicy != "" {
				container["imagePullPolicy"] = ctr.ImagePullPolicy
			}
			pod := Object{"restartPolicy": "Never", "automountServiceAccountToken": false, "enableServiceLinks": false, "containers": []Object{container}}
			for _, key := range []string{"imagePullSecrets", "serviceAccountName", "nodeSelector", "nodeName", "affinity", "tolerations", "runtimeClassName", "schedulerName", "topologySpreadConstraints"} {
				if value, ok := source[key]; ok {
					pod[key] = value
				}
			}
			key, err := json.Marshal(pod)
			if err != nil {
				return err
			}
			if seen[string(key)] {
				continue
			}
			seen[string(key)] = true
			job := Object{"kind": "Job", "apiVersion": "batch/v1", "metadata": Object{"namespace": c.target.Namespace},
				"spec": Object{"backoffLimit": 0, "activeDeadlineSeconds": 180, "ttlSecondsAfterFinished": 300, "template": Object{"spec": pod}}}
			if _, err = c.oneOff(ctx, "image-check", job); err != nil {
				digest := probeDigest.FindString(ctr.Image)
				return fmt.Errorf("image availability check for %s%s failed: %w", role, digest, err)
			}
		}
	}
	for _, role := range []string{"frontend", "backend"} {
		if image := images[role]; image != "" && !checked[image] {
			return fmt.Errorf("target %s image missing from the workload inventory", role)
		}
	}
	return nil
}
