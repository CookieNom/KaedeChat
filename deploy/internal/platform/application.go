package platform

import (
	"encoding/base64"
	"errors"
	"fmt"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/CookieNom/KaedeChat/deploy"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/legacy"
)

type object = map[string]any

// NightlyBackupSchedule uses CloudNativePG's six-field cron syntax.
const NightlyBackupSchedule = "0 0 2 * * *"

func item(api, kind, ns, name string, spec object) object {
	v := object{"apiVersion": api, "kind": kind, "metadata": object{"name": name, "namespace": ns, "labels": object{"app.kubernetes.io/part-of": "kaede"}}}
	if spec != nil {
		v["spec"] = spec
	}
	return v
}
func secret(ns, name, kind string, data map[string]string) object {
	v := item("v1", "Secret", ns, name, nil)
	encoded := map[string]string{}
	for key, value := range data {
		encoded[key] = base64.StdEncoding.EncodeToString([]byte(value))
	}
	v["type"] = kind
	v["data"] = encoded
	return v
}
func (s Spec) database(env, images map[string]string) ([]object, error) {
	r := s.Assessment.Request
	pg := images["cnpg-postgres"]
	if !image.MatchString(pg) {
		return nil, errors.New("release requires a digest-pinned CNPG PostgreSQL image")
	}
	owner := secret(r.Namespace, "kaede-pg-owner", "kubernetes.io/basic-auth", map[string]string{"username": "kaede", "password": env["POSTGRES_PASSWORD"]})
	db := object{
		"instances": 1, "imageName": pg,
		"storage":   object{"storageClass": r.StorageClass, "size": s.Data.Size},
		"bootstrap": object{"initdb": object{"database": "kaede", "owner": "kaede", "secret": object{"name": "kaede-pg-owner"}}},
		"plugins":   []object{{"name": "barman-cloud.cloudnative-pg.io", "isWALArchiver": true, "parameters": object{"barmanObjectName": s.Data.BackupStore}}},
	}
	if r.HA {
		db["instances"] = 3
		db["affinity"] = object{"enablePodAntiAffinity": true, "podAntiAffinityType": "required", "topologyKey": s.Data.FailureLabel}
		db["postgresql"] = object{"synchronous": object{"method": "any", "number": 1, "dataDurability": "required", "failoverQuorum": true}}
	}
	backup := object{"immediate": true, "schedule": NightlyBackupSchedule, "backupOwnerReference": "self", "cluster": object{"name": "kaede-pg"}, "method": "plugin", "pluginConfiguration": object{"name": "barman-cloud.cloudnative-pg.io"}}
	return []object{owner, item("postgresql.cnpg.io/v1", "Cluster", r.Namespace, "kaede-pg", db), item("postgresql.cnpg.io/v1", "ScheduledBackup", r.Namespace, "kaede-pg-nightly", backup)}, nil
}

// Configure operates only on a freshly rendered inventory. It never alters
// the saved configuration, adopts an existing database or deletes a PVC.
func (s Spec) Configure(snapshot *config.Snapshot, list object, images map[string]string) ([]object, error) {
	if err := s.Validate(); err != nil {
		return nil, err
	}
	env, err := snapshot.Environment()
	if err != nil {
		return nil, err
	}
	original, ok := list["items"].([]object)
	if !ok {
		return nil, errors.New("invalid application render")
	}
	r := s.Assessment.Request
	result, err := s.database(env, images)
	if err != nil {
		return nil, err
	}
	if s.Edge.Mode == "envoy" {
		edge, err := s.edge(env, images)
		if err != nil {
			return nil, err
		}
		original = append(original, edge...)
	}
	reporters, policies := 0, 0
	for _, obj := range original {
		meta := obj["metadata"].(object)
		name := meta["name"].(string)
		kind := obj["kind"].(string)
		if kind != "Namespace" && meta["namespace"] != r.Namespace {
			return nil, errors.New("application inventory escaped the chosen namespace")
		}
		if kind == "Secret" && strings.HasPrefix(name, "capacity-postgres-") {
			result = append(result, s.capacityReporter(name, images["backend"]))
			reporters++
			if !r.HA {
				result = append(result, policy(r.Namespace, "dragonfly", "", object{"app": "cnpg-capacity"}, 6379))
			}
		}
		if kind == "NetworkPolicy" && name == "postgres-ingress-5432" {
			// Keep the renderer's application role list, including split worker pools.
			spec := obj["spec"].(object)
			peers := object{"matchLabels": object{"cnpg.io/cluster": "kaede-pg"}}
			spec["podSelector"] = peers
			rules := spec["ingress"].([]object)
			rules[0]["from"] = append(rules[0]["from"].([]object), object{"podSelector": peers})
			controller := object{
				"namespaceSelector": object{"matchLabels": object{"kubernetes.io/metadata.name": s.Data.CNPGNamespace()}},
				"podSelector":       object{"matchLabels": object{"app.kubernetes.io/name": "cloudnative-pg"}},
			}
			spec["ingress"] = append(rules, object{"from": []object{controller}, "ports": []object{{"protocol": "TCP", "port": 8000}}})
			policies++
		}
		if name == "postgres" || name == "postgres-data" || strings.HasPrefix(name, "postgres-env-") {
			continue
		}
		if r.HA && (name == "dragonfly" || name == "dragonfly-data" || name == "dragonfly-ingress-6379" || strings.HasPrefix(name, "dragonfly-env-") || name == "caddy-data" || name == "rembg-models") {
			continue
		}
		if kind == "Deployment" || kind == "StatefulSet" {
			spec := obj["spec"].(object)
			pod := spec["template"].(object)["spec"].(object)
			if name == "livekit" {
				pod["nodeSelector"] = object{"kaede.media": "true"}
			}
			replicated := name == "edge-limits" || name == "api" || name == "caddy" || name == "frontend" || name == "gateway" || name == "public" || name == "worker" || strings.HasPrefix(name, "worker-") || name == "clamav" || name == "photodna"
			if !r.HA && kind == "Deployment" {
				// A surge Pod must attach the RWO claim on its current
				// node. Each claim has one consumer Deployment. Kubernetes
				// permits the first self-matching Pod on an eligible node.
				volumes, _ := pod["volumes"].([]object)
				for _, vol := range volumes {
					claim, _ := vol["persistentVolumeClaim"].(object)
					if claim["claimName"] == "rembg-models" || claim["claimName"] == "caddy-data" {
						pod["affinity"] = object{"podAffinity": object{
							"requiredDuringSchedulingIgnoredDuringExecution": []object{{
								"topologyKey":   "kubernetes.io/hostname",
								"labelSelector": spec["selector"],
							}},
						}}
						break
					}
				}
			}
			if replicated && r.HA {
				volumes, _ := pod["volumes"].([]object)
				for _, vol := range volumes {
					pvc, ok := vol["persistentVolumeClaim"].(object)
					if !ok {
						continue
					}
					switch pvc["claimName"] {
					case "rembg-models":
						if env["KAEDE_MEDIA_STICKER_BACKGROUND_REMOVAL_ENABLED"] == "true" {
							// The operator seeds a separate shared claim. Never
							// provision, replace or restore it as application data.
							pvc["readOnly"] = true
							continue
						}
						fallthrough
					case "caddy-data":
						delete(vol, "persistentVolumeClaim")
						vol["emptyDir"] = object{}
					default:
						return nil, fmt.Errorf("workload %s cannot share a single-writer volume", name)
					}
				}
				count, _ := spec["replicas"].(int)
				count = max(count, 2)
				spec["replicas"] = count
				selector := object{"matchLabels": object{"app": name}}
				// Exclude domains whose nodes the Pod cannot tolerate. Otherwise
				// a drained domain at zero replicas can block the rollout surge.
				pod["topologySpreadConstraints"] = []object{{"nodeTaintsPolicy": "Honor", "maxSkew": 1, "minDomains": 2, "topologyKey": s.Data.FailureLabel, "whenUnsatisfiable": "DoNotSchedule", "labelSelector": selector}}
				result = append(result, item("policy/v1", "PodDisruptionBudget", r.Namespace, name, object{"minAvailable": count - 1, "selector": selector}))
			}
		}
		result = append(result, obj)
	}
	if policies != 1 {
		return nil, errors.New("managed PostgreSQL requires exactly one application ingress policy")
	}
	if reporters != 1 || !image.MatchString(images["backend"]) {
		return nil, errors.New("managed database requires one capacity reporter and a pinned backend image")
	}
	return result, nil
}

func policy(ns, target, sourceNS string, source object, port int) object {
	from := object{"podSelector": object{"matchLabels": source}}
	if sourceNS != "" {
		from["namespaceSelector"] = object{"matchLabels": object{"kubernetes.io/metadata.name": sourceNS}}
	}
	return item("networking.k8s.io/v1", "NetworkPolicy", ns, "isolate-"+target, object{"podSelector": object{"matchLabels": object{"app": target}}, "policyTypes": []string{"Ingress"}, "ingress": []object{{"from": []object{from}, "ports": []object{{"protocol": "TCP", "port": port}}}}})
}

var edgeToken = regexp.MustCompile(`^[a-zA-Z0-9_-]{32,256}$`)

func (s Spec) edge(env, images map[string]string) ([]object, error) {
	if !image.MatchString(images["nginx"]) || !edgeToken.MatchString(env["KAEDE_EDGE_SECRET"]) {
		return nil, errors.New("edge limits require a pinned nginx image and a URL-safe edge credential")
	}
	template, err := deploy.Assets.ReadFile("compose/nginx.conf")
	if err != nil {
		return nil, err
	}
	// The trusted Gateway supplies one address. Reject forwarded chains rather
	// than allowing an arbitrary prefix to bypass per-client limits.
	host := env["KAEDE_DOMAIN"]
	bytes := 15 << 20
	if raw := env["KAEDE_MEDIA_MAX_ATTACHMENT_BYTES"]; raw != "" {
		bytes, err = strconv.Atoi(raw)
		if err != nil || bytes < 1 || bytes > 1<<40 {
			return nil, errors.New("invalid media limit")
		}
	}
	conf := strings.NewReplacer("DOMAIN", host, "MEDIA_BYTES", strconv.Itoa(bytes+(1<<20)),
		"resolver 127.0.0.11 valid=5s ipv6=off;", "",
		"map $host $internal { default http://caddy:80; }", `proxy_set_header X-Kaede-Edge-Secret "`+env["KAEDE_EDGE_SECRET"]+`";
    proxy_set_header X-Forwarded-For $http_x_forwarded_for;`,
		"listen 8080;", `listen 8080;
        if ($http_x_forwarded_for !~ "^[0-9A-Fa-f:.]+$") { return 400; }`,
		"proxy_pass $internal;", "proxy_pass http://caddy:80;").Replace(string(template))
	ns := s.Assessment.Request.Namespace
	data := map[string]string{"nginx.conf": conf}
	digest, err := legacy.Digest(data)
	if err != nil {
		return nil, err
	}
	// subPath mounts retain their original contents until the Pod is replaced.
	name := "edge-limits-" + digest
	cfg := secret(ns, name, "Opaque", data)
	labels := object{"app": "edge-limits"}
	pod := object{"automountServiceAccountToken": false, "enableServiceLinks": false,
		"volumes":    []object{{"name": "settings", "secret": object{"secretName": name, "defaultMode": 0400}}},
		"containers": []object{{"name": "nginx", "image": images["nginx"], "command": []string{"nginx", "-g", "daemon off;"}, "ports": []object{{"containerPort": 8080}}, "volumeMounts": []object{{"name": "settings", "mountPath": "/etc/nginx/nginx.conf", "subPath": "nginx.conf", "readOnly": true}}, "readinessProbe": object{"tcpSocket": object{"port": 8080}}}},
	}
	deployment := item("apps/v1", "Deployment", ns, "edge-limits", object{"replicas": 1, "selector": object{"matchLabels": labels}, "template": object{"metadata": object{"labels": labels}, "spec": pod}})
	service := item("v1", "Service", ns, "edge-limits", object{"selector": labels, "ports": []object{{"port": 8080, "targetPort": 8080}}})
	hosts := []string{host}
	if env["KAEDE_MEDIA_STORAGE_BACKEND"] == "garage" {
		hosts = append(hosts, "media."+host)
	}
	if env["KAEDE_PUSH_RELAY_SERVICE_ENABLED"] == "true" {
		hosts = append(hosts, "push."+host)
	}
	route := item("gateway.networking.k8s.io/v1", "HTTPRoute", ns, "kaede", object{"parentRefs": []object{{"name": s.Edge.Gateway, "namespace": s.Edge.Namespace, "sectionName": s.Edge.Listener}}, "hostnames": hosts,
		"rules": []object{{"backendRefs": []object{{"name": "edge-limits", "port": 8080}}, "timeouts": object{"request": "0s"}}}})
	gateway := object{"gateway.envoyproxy.io/owning-gateway-name": s.Edge.Gateway, "gateway.envoyproxy.io/owning-gateway-namespace": s.Edge.Namespace}
	return []object{cfg, deployment, service, route, policy(ns, "caddy", "", labels, 80), policy(ns, "edge-limits", s.Edge.ProxyNamespace, gateway, 8080)}, nil
}

// RecoveryCluster reads the original kaede-pg archive into a separate
// database. Do not configure WAL writes against the source prefix.
func RecoveryCluster(namespace, store, class, capacity, pg string, target time.Time) (object, error) {
	if !label.MatchString(namespace) || !label.MatchString(store) || !label.MatchString(class) || !size.MatchString(capacity) || !image.MatchString(pg) || target.IsZero() {
		return nil, errors.New("database recovery requires a namespace, ObjectStore, storage class, volume size, target time and pinned CNPG image")
	}
	return object{
		"apiVersion": "postgresql.cnpg.io/v1", "kind": "Cluster",
		"metadata": object{"namespace": namespace, "name": "kaede-recovery"},
		"spec": object{
			"instances": 1, "imageName": pg,
			"storage": object{"storageClass": class, "size": capacity},
			"bootstrap": object{"recovery": object{
				"source": "archived", "database": "kaede", "owner": "kaede",
				"recoveryTarget": object{"targetTime": target.UTC().Format("2006-01-02 15:04:05.000000+00")},
			}},
			"externalClusters": []object{{"name": "archived", "plugin": object{
				"name":       "barman-cloud.cloudnative-pg.io",
				"parameters": object{"barmanObjectName": store, "serverName": "kaede-pg"},
			}}},
		},
	}, nil
}
