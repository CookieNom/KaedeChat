// Package render produces Kubernetes resources without contacting a cluster.
package render

import (
	"cmp"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"net/url"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"

	cfg "github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/legacy"
)

type object = map[string]any
type settings = map[string]string

// SetupLayout reproduces the pre-kaedectl renderer for adoption only.
// Never use these assets to provision or update platform components.
type SetupLayout struct{ Caddyfile, Alerts, Prometheus, EnvironmentKeys string }

// LegacyScanner reproduces pre-scanner-build manage.py installations for adoption.
const LegacyScanner = "clamav/clamav:1.5.5-debian"

type Options struct {
	ClamAV                                                                   string
	Setup                                                                    *SetupLayout
	Bundled                                                                  *Bundled
	Images                                                                   map[string]string
	Namespace, Backend, Frontend, StorageClass, StorageSize, ImagePullSecret string
	Development, DisableReload                                               bool
	EdgePort, APIPort                                                        int
	K3D                                                                      bool
}

var namespace = regexp.MustCompile(`^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$`)
var images = settings{
	"postgres":    "postgres:16.16-alpine",
	"dragonfly":   "docker.dragonflydb.io/dragonflydb/dragonfly:v2.2.3",
	"garage":      "dxflrs/garage:v2.6.0",
	"clamav":      "kaede-clamav:development",
	"meilisearch": "getmeili/meilisearch:v1.60.2",
	"caddy":       "caddy:2.11.9-alpine",
	"livekit":     "livekit/livekit-server:v1.14.1",
	"prometheus":  "prom/prometheus:v3.17.0",
	"grafana":     "grafana/grafana:13.1.13-distroless",
	"loki":        "grafana/loki:3.7.11",
}

type renderer struct {
	setupRoles map[string][]string
	sized      map[string]bool
	snapshot   *cfg.Snapshot
	dedicated  bool
	Options
	values                    settings
	items                     []object
	claims, stateful          map[string]bool
	voice, monitoring, search bool
	err                       error
}

func (r *renderer) value(key, fallback string) string {
	if v, ok := r.values[key]; ok {
		return v
	}
	return fallback
}
func (r *renderer) integer(key string, fallback int) int {
	raw, ok := r.values[key]
	if !ok {
		return fallback
	}
	n, err := strconv.Atoi(raw)
	if err != nil {
		r.err = fmt.Errorf("invalid integer for %s", key)
	}
	return n
}

// Kubernetes returns the legacy Kubernetes List, including Secret objects.
// Never print the result in diagnostics or plan output.
func Kubernetes(input settings, opt Options) (object, error) {
	return kubernetes(input, opt, nil)
}
func kubernetes(input settings, opt Options, snapshot *cfg.Snapshot) (object, error) {
	if opt.Setup != nil && (snapshot != nil || opt.Development || opt.Bundled != nil || opt.Images != nil || !opt.Setup.supported()) {
		return nil, errors.New("unsupported legacy setup assets")
	}
	if !namespace.MatchString(opt.Namespace) {
		return nil, errors.New("namespace must be a Kubernetes DNS label")
	}
	if opt.Bundled != nil {
		if snapshot == nil || snapshot.Config.Profile != "production" {
			return nil, errors.New("bundled options require native Production")
		}
		if err := opt.Bundled.configure(&opt); err != nil {
			return nil, err
		}
	}
	opt.Backend = cmp.Or(opt.Backend, "kaede-backend:development")
	opt.Frontend = cmp.Or(opt.Frontend, "kaede-frontend:development")
	opt.StorageClass = cmp.Or(opt.StorageClass, "local-path")
	opt.StorageSize = cmp.Or(opt.StorageSize, "20Gi")
	values := settings{"KAEDE_MEDIA_STORAGE_BACKEND": "garage", "KAEDE_MEDIA_S3_ENDPOINT": "http://garage:3900"}
	maps.Copy(values, input)
	r := renderer{Options: opt, values: values, claims: map[string]bool{}, stateful: map[string]bool{}}
	if opt.Setup != nil {
		if err := json.Unmarshal([]byte(opt.Setup.EnvironmentKeys), &r.setupRoles); err != nil {
			return nil, err
		}
	}
	r.snapshot = snapshot
	r.dedicated = snapshot != nil && snapshot.Config.Scanners["photodna"].Mode == "dedicated"
	r.voice = values["KAEDE_VOICE_ENABLED"] == "true"
	r.monitoring = values["KAEDE_OBSERVABILITY_ENABLED"] == "true" || slices.Contains(strings.Split(values["COMPOSE_PROFILES"], ","), "observability")
	if opt.Development {
		values["KAEDE_API_WORKERS"] = "1"
		values["KAEDE_GATEWAY_WORKERS"] = "1"
	}
	required := []string{"POSTGRES_PASSWORD", "DRAGONFLY_PASSWORD", "KAEDE_GATEWAY_SECRET_KEY"}
	if r.voice {
		values["KAEDE_VOICE_LIVEKIT_URL"] = "http://livekit:" + r.value("LIVEKIT_CONTROL_PORT", "7880")
		required = append(required, "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
	}
	if opt.Development || (r.voice && values["LIVEKIT_TURN_CERT_PATH"] != "" && values["LIVEKIT_TURN_KEY_PATH"] != "") {
		required = append(required, "KAEDE_DOMAIN")
	}
	if values["KAEDE_MEDIA_STORAGE_BACKEND"] == "garage" {
		required = append(required, "GARAGE_RPC_SECRET", "GARAGE_ADMIN_TOKEN", "KAEDE_MEDIA_S3_ACCESS_KEY", "KAEDE_MEDIA_S3_SECRET_KEY")
	}
	if r.monitoring {
		if snapshot != nil {
			values["KAEDE_METRICS_ENABLED"] = "true"
		}
		required = append(required, "GRAFANA_ADMIN_PASSWORD")
	}
	if values["KAEDE_SEARCH_ENABLED"] == "true" {
		u, err := url.Parse(r.value("KAEDE_SEARCH_URL", "http://meilisearch:7700"))
		if err != nil {
			return nil, errors.New("invalid search URL")
		}
		r.search = strings.EqualFold(u.Hostname(), "meilisearch")
		if r.search {
			required = append(required, "KAEDE_SEARCH_MASTER_KEY")
		}
	}
	for _, k := range required {
		if _, ok := values[k]; !ok {
			return nil, fmt.Errorf("missing %s", k)
		}
	}
	r.resource("Namespace", opt.Namespace, nil)
	r.dataServices()
	r.application()
	if r.dedicated {
		r.scanner()
	}
	r.edge()
	if r.voice {
		r.livekit()
	}
	if r.monitoring {
		if snapshot != nil {
			r.policy("prometheus", 9090, []string{"grafana", "api"}, "", "")
			r.policy("loki", 3100, []string{"grafana", "api"}, "", "")
			r.policy("grafana", 3000, []string{"api", "grafana-bridge"}, "", "")
		}
		r.observability()
	}
	r.storageAndPolicies()
	if err := r.verifyVolumes(); err != nil {
		return nil, err
	}
	if r.err != nil {
		return nil, r.err
	}
	return object{"apiVersion": "v1", "kind": "List", "items": r.items}, nil
}

func (r *renderer) resource(kind, name string, fields object) object {
	version := map[string]string{"Deployment": "apps/v1", "StatefulSet": "apps/v1", "Job": "batch/v1", "NetworkPolicy": "networking.k8s.io/v1"}[kind]
	meta := object{"name": name, "labels": object{"app.kubernetes.io/part-of": "kaede"}}
	if kind != "Namespace" {
		meta["namespace"] = r.Namespace
	}
	obj := object{"apiVersion": cmp.Or(version, "v1"), "kind": kind, "metadata": meta}
	maps.Copy(obj, fields)
	r.items = append(r.items, obj)
	return obj
}

func (r *renderer) versioned(kind, name string, data settings) string {
	hash, err := legacy.Digest(data)
	if err != nil {
		r.err = err
		return ""
	}
	name += "-" + hash
	if kind == "Secret" {
		encoded := settings{}
		for k, v := range data {
			encoded[k] = base64.StdEncoding.EncodeToString([]byte(v))
		}
		r.resource(kind, name, object{"type": "Opaque", "data": encoded})
	} else {
		r.resource(kind, name, object{"data": data})
	}
	return name
}

type mount struct {
	name, path string
	source     object
	readonly   bool
	subpath    string
}

func pvc(name, claim, path string) mount {
	return mount{name: name, path: path, source: object{"persistentVolumeClaim": object{"claimName": claim}}}
}
func config(name, cm, path string) mount {
	return mount{name: name, path: path, source: object{"configMap": object{"name": cm}}, readonly: true}
}
func scratch(name, path string) mount {
	return mount{name: name, path: path, source: object{"emptyDir": object{}}}
}
func host(name, path, src, kind string) mount {
	return mount{name: name, path: path, source: object{"hostPath": object{"path": src, "type": kind}}, readonly: true}
}

type workload struct {
	files                   settings
	name, image             string
	ports                   []int
	command                 []string
	env                     settings
	mounts                  []mount
	stateful, hardened, job bool
}
type rendered struct{ spec, pod, container object }

func (r *renderer) add(w workload) rendered {
	name := w.name
	image := cmp.Or(w.image, images[name])
	if r.Setup != nil {
		switch image {
		case images["dragonfly"]:
			image = "docker.dragonflydb.io/dragonflydb/dragonfly:v1.39.0"
		case images["meilisearch"]:
			image = "getmeili/meilisearch:v1.51.0"
		case images["garage"]:
			image = "dxflrs/garage:v2.3.0"
		case images["postgres"]:
			image = "postgres:16.14-alpine"
		case images["clamav"]:
			image = "clamav/clamav:1.5.3"
		case images["prometheus"]:
			image = "prom/prometheus:v3.13.1"
		case images["loki"]:
			image = "grafana/loki:3.7.3"
		case images["grafana"]:
			image = "grafana/grafana:13.1.0"
		case images["caddy"]:
			image = "caddy:2.11.4-alpine"
		case images["livekit"]:
			image = "livekit/livekit-server:v1.13.3"
		}
	}
	if r.Images != nil {
		key := name
		switch image {
		case r.Backend:
			key = "backend"
		case r.Frontend:
			key = "frontend"
		case images["caddy"]:
			key = "caddy"
		}
		image = r.Images[key]
		if image == "" {
			r.err = fmt.Errorf("release is missing the %s image", key)
		}
	}
	c := object{"name": name, "image": image, "imagePullPolicy": "IfNotPresent", "resources": object{"requests": object{"cpu": "25m", "memory": "64Mi"}}}
	if len(w.command) > 0 {
		c["command"] = w.command
	}
	if w.files != nil {
		r.fileMounts(&w, c)
	} else if len(w.env) > 0 {
		c["envFrom"] = []object{{"secretRef": object{"name": r.versioned("Secret", name+"-env", w.env)}}}
	}
	pod := object{"automountServiceAccountToken": false, "enableServiceLinks": false, "terminationGracePeriodSeconds": 120, "containers": []object{c}}
	if r.ImagePullSecret != "" {
		pod["imagePullSecrets"] = []object{{"name": r.ImagePullSecret}}
	}
	if w.hardened {
		c["securityContext"] = object{"allowPrivilegeEscalation": false, "readOnlyRootFilesystem": !r.Development, "capabilities": object{"drop": []string{"ALL"}}}
		if !r.Development {
			pod["securityContext"] = object{"runAsNonRoot": true, "runAsUser": 10001, "runAsGroup": 10001, "fsGroup": 10001}
		}
		w.mounts = append(w.mounts, scratch("tmp", "/tmp"))
	}
	var volumes, mounts []object
	for _, m := range w.mounts {
		v := object{"name": m.name}
		maps.Copy(v, m.source)
		if source, ok := v["persistentVolumeClaim"].(object); ok {
			r.claims[source["claimName"].(string)] = true
		}
		volumes = append(volumes, v)
		item := object{"name": m.name, "mountPath": m.path}
		if m.readonly {
			item["readOnly"] = true
		}
		if m.subpath != "" {
			item["subPath"] = m.subpath
		}
		mounts = append(mounts, item)
	}
	if len(volumes) > 0 {
		pod["volumes"] = volumes
		c["volumeMounts"] = mounts
	}
	r.capacity(name, pod)
	if len(w.ports) > 0 {
		var cp, sp []object
		for _, port := range w.ports {
			cp = append(cp, object{"containerPort": port})
			sp = append(sp, object{"name": fmt.Sprintf("tcp-%d", port), "port": port, "targetPort": port})
		}
		c["ports"] = cp
		c["readinessProbe"] = object{"tcpSocket": object{"port": w.ports[0]}, "periodSeconds": 3}
		service := object{"selector": object{"app": name}, "ports": sp}
		if r.Development && r.K3D && (name == "api" || name == "caddy") {
			port := 30080
			if r.Namespace == "kaede-beta" {
				port += 100
			}
			if name == "api" {
				port += 2
			}
			sp[0]["nodePort"] = port
			service["type"] = "NodePort"
			service["ports"] = sp[:1]
		}
		r.resource("Service", name, object{"spec": service})
	}
	template := object{"metadata": object{"labels": object{"app": name, "app.kubernetes.io/part-of": "kaede"}}, "spec": pod}
	spec := object{"template": template, "replicas": 1, "selector": object{"matchLabels": object{"app": name}}}
	kind := "Deployment"
	switch {
	case w.stateful:
		kind = "StatefulSet"
		spec["serviceName"] = name
		r.stateful[name] = true
	case w.job:
		kind = "Job"
		spec = object{"backoffLimit": 0, "activeDeadlineSeconds": 600, "template": template}
		pod["restartPolicy"] = "Never"
	default:
		if r.Development {
			spec["revisionHistoryLimit"] = 2
		}
		spec["strategy"] = object{"type": "RollingUpdate", "rollingUpdate": object{"maxUnavailable": 0, "maxSurge": 1}}
		if name == "scheduler" {
			spec["strategy"] = object{"type": "Recreate"}
		}
	}
	r.resource(kind, name, object{"spec": spec})
	return rendered{spec, pod, c}
}

func (r *renderer) storageAndPolicies() {
	var claims []string
	for claim := range r.claims {
		claims = append(claims, claim)
	}
	sort.Strings(claims)
	for _, claim := range claims {
		r.resource("PersistentVolumeClaim", claim, object{"spec": r.claimSpec(claim)})
	}
	r.resource("NetworkPolicy", "private-data", object{"spec": object{"podSelector": selector([]string{"postgres", "dragonfly", "garage", "meilisearch", "clamav"}), "policyTypes": []string{"Ingress"}, "ingress": []object{}}})
	for _, rule := range []struct {
		target string
		port   int
		roles  string
	}{
		{"postgres", 5432, "api gateway worker migrate"}, {"dragonfly", 6379, "api gateway worker scheduler"}, {"garage", 3900, "api worker caddy storage-init"}, {"clamav", 3310, "api worker"}, {"meilisearch", 7700, "api worker"}, {"garage", 3901, "garage"},
	} {
		if r.Setup == nil || r.setupRoles["public"] != nil {
			switch rule.target {
			case "postgres", "dragonfly":
				rule.roles = strings.Replace(rule.roles, "gateway worker", "gateway public worker", 1)
			case "garage", "meilisearch":
				rule.roles = strings.Replace(rule.roles, "api worker", "api public worker", 1)
			}
		}
		if r.stateful[rule.target] {
			r.policy(rule.target, rule.port, r.consumers(rule.target, strings.Fields(rule.roles)), "", "")
		}
	}
}
func selector(roles []string) object {
	return object{"matchExpressions": []object{{"key": "app", "operator": "In", "values": roles}}}
}
func (r *renderer) policy(target string, port int, roles []string, sourceNamespace, name string) {
	source := object{"podSelector": selector(roles)}
	if sourceNamespace != "" {
		source["namespaceSelector"] = object{"matchLabels": object{"kubernetes.io/metadata.name": sourceNamespace}}
	}
	if name == "" {
		name = fmt.Sprintf("%s-ingress-%d", target, port)
	}
	r.resource("NetworkPolicy", name, object{"spec": object{"podSelector": object{"matchLabels": object{"app": target}}, "policyTypes": []string{"Ingress"}, "ingress": []object{{"from": []object{source}, "ports": []object{{"protocol": "TCP", "port": port}}}}}})
}

func (r *renderer) claimSpec(name string) object {
	size := r.StorageSize
	if r.Bundled != nil {
		if r.sized == nil {
			r.sized = map[string]bool{}
		}
		r.sized[name] = true
		size = cmp.Or(r.Bundled.VolumeSizes[name], size)
	}
	return object{"accessModes": []string{"ReadWriteOnce"}, "storageClassName": r.StorageClass, "resources": object{"requests": object{"storage": size}}}
}
