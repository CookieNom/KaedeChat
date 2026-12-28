package cli

import (
	"encoding/json"
	"errors"
	"slices"

	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
	"github.com/spf13/cobra"
	"go.yaml.in/yaml/v3"
)

type switchRole struct {
	Image       string   `yaml:"image" json:"image"`
	Credentials []string `yaml:"secrets" json:"credential_references"`
}
type roleSet map[string]switchRole

func composeRoles(raw []byte) roleSet {
	var doc struct {
		Services roleSet `yaml:"services"`
	}
	if yaml.Unmarshal(raw, &doc) != nil {
		return nil
	}
	return doc.Services
}

type switchContainer struct {
	Name, Image  string
	VolumeMounts []struct{ Name string }
	EnvFrom      []struct{ SecretRef struct{ Name string } }
	Env          []struct {
		ValueFrom struct{ SecretKeyRef struct{ Name, Key string } }
	}
}

// Normalize typed and reloaded inventories alike. Only project names and
// references into the report, never commands, environment values or Secret data.
func clusterRoles(items []kubernetes.Object) roleSet {
	var resources []struct {
		Kind     string
		Metadata struct{ Name string }
		Data     map[string]json.RawMessage
		Spec     struct {
			Template struct {
				Spec struct {
					Volumes []struct {
						Name   string
						Secret struct{ SecretName string }
					}
					Containers, InitContainers []switchContainer
				}
			}
		}
	}
	raw, err := json.Marshal(items)
	if err != nil || json.Unmarshal(raw, &resources) != nil {
		return nil
	}
	secrets := map[string][]string{}
	for _, r := range resources {
		if r.Kind == "Secret" {
			for key := range r.Data {
				secrets[r.Metadata.Name] = append(secrets[r.Metadata.Name], key)
			}
		}
	}
	roles := roleSet{}
	for _, r := range resources {
		switch r.Kind {
		case "Deployment", "StatefulSet", "Job":
		default:
			continue
		}
		pod := r.Spec.Template.Spec
		volumes := map[string]string{}
		for _, v := range pod.Volumes {
			volumes[v.Name] = v.Secret.SecretName
		}
		for _, c := range append(pod.Containers, pod.InitContainers...) {
			role := switchRole{Image: c.Image}
			add := func(name string) {
				if name == "" {
					return
				}
				if len(secrets[name]) == 0 {
					role.Credentials = append(role.Credentials, name)
					return
				}
				for _, key := range secrets[name] {
					role.Credentials = append(role.Credentials, name+"/"+key)
				}
			}
			for _, mount := range c.VolumeMounts {
				add(volumes[mount.Name])
			}
			for _, env := range c.EnvFrom {
				add(env.SecretRef.Name)
			}
			for _, env := range c.Env {
				if ref := env.ValueFrom.SecretKeyRef; ref.Name != "" {
					role.Credentials = append(role.Credentials, ref.Name+"/"+ref.Key)
				}
			}
			slices.Sort(role.Credentials)
			roles[r.Kind+"/"+r.Metadata.Name+"/"+c.Name] = role
		}
	}
	return roles
}

func (o *options) previewSwitch(cmd *cobra.Command, old, next *release.Manifest, rollback, maintenance bool, before, after roleSet) error {
	if len(before) == 0 || len(after) == 0 {
		return errors.New("cannot compare release workload inventories")
	}
	mode := "online"
	interruption := "application restarts may interrupt connections"
	if maintenance {
		interruption = "stop writers and verify a fresh backup before switching"
	}
	revisions := []string{}
	if rollback {
		mode = "application rollback without database downgrade"
	} else if path, ok := next.MaintenancePaths[old.Digest]; ok {
		mode = "offline"
		revisions = path.Revisions
	} else {
		for _, path := range next.Paths {
			if path.Baseline == old.MigrationSHA256 {
				revisions = path.Revisions
				break
			}
		}
		if len(revisions) == 0 {
			mode = "unchanged"
		}
	}
	changes := map[string]string{}
	for name, role := range before {
		candidate, ok := after[name]
		switch {
		case !ok:
			changes[name] = "removed"
		case !slices.Equal(role.Credentials, candidate.Credentials):
			changes[name] = "credential access changed"
		case role.Image != candidate.Image:
			changes[name] = "image changed"
		}
	}
	for name := range after {
		if _, ok := before[name]; !ok {
			changes[name] = "added"
		}
	}
	return o.recoveryOutput(cmd, map[string]any{
		"from": old.Version, "to": next.Version, "maintenance": maintenance, "migration": mode, "revisions": revisions, "interruption": interruption,
		"changes": changes, "before": before, "after": after, "scope": "signed release comparison only, excludes live drift, rollout readiness and backup verification",
	})
}
