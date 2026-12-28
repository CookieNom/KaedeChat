package render

import (
	"fmt"
	"maps"
	"slices"
	"sort"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/catalog"
	cfg "github.com/CookieNom/KaedeChat/deploy/internal/config"
)

// KubernetesWithFiles renders application pods using a private Secret volume
// per service. Third-party images retain their own native credential interfaces.
func KubernetesWithFiles(s *cfg.Snapshot, opt Options) (object, error) {
	values, err := s.Environment()
	if err != nil {
		return nil, err
	}
	if len(s.Config.Workers) > 0 {
		var roles []string
		for _, pool := range s.Config.Workers {
			roles = append(roles, pool.Roles...)
		}
		sort.Strings(roles)
		values["KAEDE_TASK_ENABLED_ROLES"] = strings.Join(roles, ",")
		values["KAEDE_TASK_ROUTES"] = "roles"
	}
	if s.Config.Scanners["photodna"].Mode == "dedicated" {
		values["KAEDE_PHOTODNA_SCANNER_URL"] = "http://photodna:8310"
	}
	values["KAEDE_CAPACITY_PROTECTION_ENABLED"] = "true"
	return kubernetes(values, opt, s)
}

func (r *renderer) roleFiles(w *workload, role string, roles []string) error {
	public := maps.Clone(r.values)
	refs := maps.Clone(r.snapshot.Config.Credentials)
	for key := range refs {
		delete(public, key)
	}
	if role != "photodna" && public["KAEDE_PHOTODNA_SCANNER_URL"] != "" {
		delete(public, "PHOTODNA_EDGEHASHGENERATOR")
		delete(refs, "KAEDE_PHOTODNA_SUBSCRIPTION_KEY")
	}
	var mounts settings
	var err error
	if role == "worker" {
		w.env, mounts, err = catalog.PoolEnvironment(roles, public, refs)
	} else {
		w.env, mounts, err = catalog.RoleEnvironment(role, public, refs)
	}
	if err != nil {
		return err
	}
	w.files = settings{}
	for ref := range mounts {
		value := r.snapshot.Secrets[ref]
		if value == "" {
			return fmt.Errorf("missing credential for %s", w.name)
		}
		w.files[ref] = value
	}
	return nil
}

func (r *renderer) fileMounts(w *workload, container object) {
	if len(w.files) > 0 {
		name := r.versioned("Secret", w.name+"-credentials", w.files)
		w.mounts = append(w.mounts, mount{name: "credentials", path: "/run/secrets", readonly: true, source: object{"secret": object{"secretName": name, "defaultMode": 0440}}})
	}
	// Kubelet expands $(NAME) in env.value. Escape dollar signs to preserve
	// literal settings and avoid implicit references between variables.
	var list []object
	for _, key := range sortedKeys(w.env) {
		list = append(list, object{"name": key, "value": strings.ReplaceAll(w.env[key], "$", "$$")})
	}
	if len(list) > 0 {
		container["env"] = list
	}
}
func sortedKeys[V any](m map[string]V) []string {
	names := make([]string, 0, len(m))
	for k := range m {
		names = append(names, k)
	}
	sort.Strings(names)
	return names
}

func (r *renderer) consumers(target string, roles []string) []string {
	if r.snapshot == nil {
		return roles
	}
	if target == "dragonfly" {
		roles = append(roles, "postgres")
		if r.values["KAEDE_MEDIA_STORAGE_BACKEND"] == "garage" {
			roles = append(roles, "garage")
		}
		if r.search {
			roles = append(roles, "meilisearch")
		}
	}
	if r.dedicated && target == "dragonfly" {
		roles = append(roles, "photodna")
	}
	pools := r.snapshot.Config.Workers
	if len(pools) == 0 {
		return roles
	}
	var selected []string
	for _, name := range roles {
		if name != "worker" {
			selected = append(selected, name)
			continue
		}
		for _, pool := range sortedKeys(pools) {
			if catalog.Needs(pools[pool].Roles, target) {
				selected = append(selected, "worker-"+pool)
			}
		}
	}
	return selected
}
func (r *renderer) scanner() {
	w := workload{name: "photodna", image: r.Backend, hardened: true, ports: []int{8310},
		command: []string{"uvicorn", "app.media.scanner:app", "--host", "0.0.0.0", "--port", "8310", "--no-access-log"}}
	if err := r.roleFiles(&w, "photodna", nil); err != nil {
		r.err = err
		return
	}
	r.sdk(&w)
	obj := r.add(w)
	obj.spec["replicas"] = r.snapshot.Config.Scanners["photodna"].Replicas
	obj.container["readinessProbe"] = object{"httpGet": object{"path": "/ready", "port": 8310}, "periodSeconds": 3}
	r.sdkGroup(obj)
	r.policy("photodna", 8310, r.consumers("photodna", []string{"api", "worker"}), "", "")
}

func (r *renderer) sdk(w *workload) {
	w.env["PHOTODNA_EDGEHASHGENERATOR"] = "/opt/photodna"
	w.mounts = append(w.mounts, host("photodna", "/opt/photodna", r.values["PHOTODNA_EDGEHASHGENERATOR"], "Directory"))
}
func (r *renderer) sdkGroup(obj rendered) {
	sc, ok := obj.pod["securityContext"].(object)
	if !ok {
		sc = object{}
		obj.pod["securityContext"] = sc
	}
	sc["supplementalGroups"] = []int{r.integer("OPERATOR_ENV_GID", 1000)}
}
func (r *renderer) workers() []string {
	if r.snapshot == nil || len(r.snapshot.Config.Workers) == 0 {
		return []string{"worker"}
	}
	var names []string
	for _, k := range sortedKeys(r.snapshot.Config.Workers) {
		names = append(names, "worker-"+k)
	}
	return names
}
func (r *renderer) roles(name string) cfg.Pool {
	if name == "worker" && r.snapshot != nil {
		return r.snapshot.Config.CombinedWorker
	}
	if !strings.HasPrefix(name, "worker-") {
		return cfg.Pool{}
	}
	return r.snapshot.Config.Workers[strings.TrimPrefix(name, "worker-")]
}
func (r *renderer) applications() []string {
	web := []string{"api", "gateway"}
	if r.Setup == nil || r.setupRoles["public"] != nil {
		web = append(web, "public")
	}
	return slices.Concat(web, r.workers(), []string{"scheduler", "migrate", "preflight", "storage-init"})
}
