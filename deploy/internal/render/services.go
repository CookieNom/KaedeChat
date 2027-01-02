package render

import (
	"fmt"
	"maps"
	"strconv"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy"
	"github.com/CookieNom/KaedeChat/deploy/internal/catalog"
	cfg "github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/legacy"
)

func (r *renderer) asset(path string) string {
	if r.Setup != nil {
		switch path {
		case "Caddyfile":
			return r.Setup.Caddyfile
		case "observability/prometheus.yml":
			return setupPrometheus
		case "observability/alerts.yml":
			return r.Setup.Alerts
		}
	}
	data, err := deploy.Assets.ReadFile(path)
	if err != nil {
		r.err = err
	}
	return strings.ReplaceAll(string(data), "\r\n", "\n")
}
func (r *renderer) dataServices() {
	v := r.values
	pg := r.add(workload{name: "postgres", stateful: true, ports: []int{5432},
		env:    settings{"POSTGRES_DB": "kaede", "POSTGRES_USER": "kaede", "POSTGRES_PASSWORD": v["POSTGRES_PASSWORD"], "PGDATA": "/var/lib/postgresql/data/pgdata"},
		mounts: []mount{pvc("data", "postgres-data", "/var/lib/postgresql/data")}})
	pg.container["readinessProbe"] = object{"exec": object{"command": []string{"pg_isready", "-U", "kaede", "-d", "kaede"}}, "periodSeconds": 3}
	threads := "2"
	if r.Development {
		threads = "1"
	}
	r.add(workload{name: "dragonfly", stateful: true, ports: []int{6379},
		command: []string{"/usr/local/bin/dragonfly", "--dir=/data", "--dbfilename=dump", "--snapshot_cron=*/5 * * * *", "--requirepass=$(REDISCLI_AUTH)", "--proactor_threads=" + threads},
		env:     settings{"REDISCLI_AUTH": v["DRAGONFLY_PASSWORD"]}, mounts: []mount{pvc("data", "dragonfly-data", "/data")}})
	if v["KAEDE_MEDIA_STORAGE_BACKEND"] == "garage" {
		cm := r.versioned("ConfigMap", "garage", settings{"garage.toml": r.asset("garage.toml")})
		cfg := config("config", cm, "/etc/garage.toml")
		cfg.subpath = "garage.toml"
		r.add(workload{name: "garage", stateful: true, ports: []int{3900, 3901}, command: []string{"/garage", "server", "--single-node", "--default-bucket"},
			env:    settings{"GARAGE_RPC_SECRET": v["GARAGE_RPC_SECRET"], "GARAGE_ADMIN_TOKEN": v["GARAGE_ADMIN_TOKEN"], "GARAGE_DEFAULT_ACCESS_KEY": v["KAEDE_MEDIA_S3_ACCESS_KEY"], "GARAGE_DEFAULT_SECRET_KEY": v["KAEDE_MEDIA_S3_SECRET_KEY"], "GARAGE_DEFAULT_BUCKET": r.value("KAEDE_MEDIA_ATTACHMENTS_BUCKET", "kaede-attachments"), "GARAGE_RPC_PUBLIC_ADDR": "garage:3901"},
			mounts: []mount{cfg, pvc("meta", "garage-meta", "/var/lib/garage/meta"), pvc("data", "garage-data", "/var/lib/garage/data")}})
	}
	if r.value("KAEDE_MEDIA_SCAN_ENABLED", "true") == "true" {
		mounts := []mount{pvc("data", "clamav-data", "/var/lib/clamav")}
		if r.Setup == nil {
			// clamd spools INSTREAM payloads, including proxy-only media, in /tmp.
			mounts = append(mounts, mount{name: "tmp", path: "/tmp", source: object{"emptyDir": object{"medium": "Memory", "sizeLimit": "512Mi"}}})
		}
		scanner := r.add(workload{name: "clamav", image: r.ClamAV, stateful: true, ports: []int{3310}, mounts: mounts})
		if r.Setup == nil && (r.Images != nil || r.ClamAV != LegacyScanner) {
			// The scanner only writes signatures and memory-backed scratch.
			// Keep the previous image's database owner on existing claims.
			scanner.pod["securityContext"] = object{"runAsNonRoot": true, "runAsUser": 1000, "runAsGroup": 1000, "fsGroup": 1000}
			scanner.container["securityContext"] = object{"allowPrivilegeEscalation": false, "readOnlyRootFilesystem": true, "capabilities": object{"drop": []string{"ALL"}}}
		}
		if r.snapshot != nil && r.snapshot.Config.Scanners["clamav"].Replicas > 1 {
			// A single RWO claim cannot be shared between scanner nodes.
			delete(r.claims, "clamav-data")
			// Replace only the data claim, keeping each pod's private scratch.
			scanner.pod["volumes"] = scanner.pod["volumes"].([]object)[1:]
			scanner.spec["replicas"] = r.snapshot.Config.Scanners["clamav"].Replicas
			scanner.spec["volumeClaimTemplates"] = []object{{"metadata": object{"name": "data"}, "spec": r.claimSpec("clamav-data")}}
		}
	}
	if r.search {
		env := settings{"MEILI_ENV": "production", "MEILI_MASTER_KEY": v["KAEDE_SEARCH_MASTER_KEY"], "MEILI_NO_ANALYTICS": "true"}
		if r.Setup == nil {
			env["MEILI_UPGRADE_DB"] = "true"
		}
		r.add(workload{name: "meilisearch", stateful: true, ports: []int{7700},
			env: env, mounts: []mount{pvc("data", "meilisearch-data", "/meili_data")}})
	}
}
func (r *renderer) application() {
	reload := r.Development && !r.DisableReload
	v := r.values
	for _, name := range r.applications() {
		role := name
		pool := r.roles(name)
		if len(pool.Roles) > 0 {
			role = "worker"
		}
		var workerProbe []string
		w := workload{name: name, image: r.Backend, hardened: true}
		if r.snapshot != nil {
			if err := r.roleFiles(&w, role, pool.Roles); err != nil {
				r.err = err
				return
			}
		} else if r.Setup != nil {
			w.env = catalog.LegacyEnvironmentForKeys(role, v, r.setupRoles[role])
		} else {
			w.env = catalog.LegacyEnvironment(role, v)
		}
		env := w.env
		if role == "public" {
			profiles := v["KAEDE_AFFILIATE_CREDENTIALS"]
			if r.snapshot == nil {
				catalog.PublicEnvironment(env, v["KAEDE_GATEWAY_SECRET_KEY"], "")
				if visible := legacy.PublicProfiles(profiles); visible != "" {
					env["KAEDE_AFFILIATE_CREDENTIALS"] = visible
				}
			} else {
				catalog.PublicEnvironment(env, v["KAEDE_GATEWAY_SECRET_KEY"], profiles)
			}
		}
		if (role == "api" || role == "public") && v["KAEDE_VENDOR_DIR"] != "" {
			env["KAEDE_VENDOR_DIR"] = "/opt/kaede/extensions"
			w.mounts = append(w.mounts, host("extensions", "/opt/kaede/extensions", v["KAEDE_VENDOR_DIR"], "Directory"))
		}
		photo := !r.dedicated && env["KAEDE_PHOTODNA_SCANNER_URL"] == "" && catalog.Needs(pool.Roles, "photodna") && v["KAEDE_PHOTODNA_ENABLED"] == "true" && v["PHOTODNA_EDGEHASHGENERATOR"] != "" && (role == "api" || role == "worker" || role == "preflight")
		if photo {
			r.sdk(&w)
		}
		switch role {
		case "api", "gateway", "public":
			module, size, port := "app.main:app", "1048576", 8000
			if role == "gateway" {
				module, size, port = "app.gateway:app", "65536", 8001
			} else if role == "public" {
				module, size, port = "app.public_app:app", "65536", 8002
			}
			w.ports = []int{port}
			w.command = []string{"uvicorn", module, "--host", "0.0.0.0", "--port", strconv.Itoa(port), "--no-access-log", "--ws-max-size", size, "--timeout-graceful-shutdown", "60"}
			if reload {
				w.command = append(w.command, "--reload")
			} else if role == "public" {
				w.command = append(w.command, "--workers", "1")
			} else if role == "api" {
				w.command = append(w.command, "--workers", r.value("KAEDE_API_WORKERS", "4"))
			}
		case "scheduler":
			w.command = []string{"taskiq", "scheduler", "app.scheduler:scheduler"}
			if r.snapshot != nil && !r.Development {
				env["KAEDE_WORKER_PROBE"] = "1"
				workerProbe = []string{"python", "-m", "app.core.worker_probe", "1", "--live"}
			}
			if reload {
				w.command = []string{"watchfiles", "--filter", "python", "taskiq scheduler app.scheduler:scheduler", "/workspace/app"}
			}
		case "worker":
			if catalog.Needs(pool.Roles, "background-removal") {
				models := pvc("models", "rembg-models", "/models/rembg")
				models.readonly = r.snapshot != nil && !r.Development && v["KAEDE_MEDIA_STICKER_BACKGROUND_REMOVAL_ENABLED"] == "true"
				w.mounts = append(w.mounts, models)
			}
			maps.Copy(env, settings{"REMBG_HOME": "/models/rembg", "VIPS_CONCURRENCY": "2", "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1", "MALLOC_ARENA_MAX": "2"})
			workers := "2"
			if r.Development {
				workers = "1"
			}
			if pool.Concurrency > 0 {
				workers = strconv.Itoa(pool.Concurrency)
			}
			if r.snapshot != nil && !r.Development {
				env["KAEDE_WORKER_PROBE"] = "1"
				workerProbe = []string{"python", "-m", "app.core.worker_probe", workers}
			}
			w.command = []string{"taskiq", "worker", "app.tasks:broker", "--workers", workers, "--max-async-tasks", "8", "--max-prefetch", "2"}
			if r.snapshot == nil && (r.Setup == nil || r.setupRoles["public"] != nil) {
				w.command = []string{"python", "-m", "app.core.worker_start"}
			} else if reload {
				w.command = append(w.command, "--reload")
			}
		case "migrate":
			w.job = true
			w.command = []string{"sh", "-ec", "alembic upgrade head && kaede bootstrap"}
		case "preflight":
			w.job = true
			w.command = []string{"kaede", "preflight"}
			if r.voice {
				w.command = append(w.command, "--voice")
			}
		case "storage-init":
			w.job = true
			w.command = []string{"python", "-m", "app.media.init_buckets"}
		}
		obj := r.add(w)
		if role == "worker" && r.snapshot == nil && (r.Setup == nil || r.setupRoles["public"] != nil) {
			for name, failures := range map[string]int{"readinessProbe": 1, "startupProbe": 30, "livenessProbe": 6} {
				obj.container[name] = object{"exec": object{"command": []string{"python", "-c", "import os,time,sys; path='/tmp/kaede-worker-ready'; sys.exit(not os.path.isfile(path) or time.time()-os.stat(path).st_mtime >= 12)"}}, "periodSeconds": 4, "timeoutSeconds": 2, "failureThreshold": failures}
			}
		}
		if workerProbe != nil {
			obj.container["readinessProbe"] = object{"exec": object{"command": workerProbe}, "periodSeconds": 5, "timeoutSeconds": 5, "failureThreshold": 2}
			live := workerProbe
			if role == "worker" {
				live = append(live, "--live")
			}
			obj.container["livenessProbe"] = object{"exec": object{"command": live}, "periodSeconds": 10, "timeoutSeconds": 5, "failureThreshold": 18}
		}
		if !w.job {
			obj.spec["minReadySeconds"] = 10
		}
		if photo {
			r.sdkGroup(obj)
		}
		if pool.Replicas > 0 {
			obj.spec["replicas"] = pool.Replicas
		}
		if role == "worker" && !r.Development {
			if r.snapshot == nil && (r.Setup == nil || r.setupRoles["public"] != nil) {
				obj.spec["replicas"] = 2
			}
			obj.container["resources"] = object{"requests": object{"cpu": "500m", "memory": "1Gi"}, "limits": object{"cpu": "4", "memory": "4Gi"}}
			if placement := pool.Placement; placement != nil {
				if len(placement.NodeSelector) > 0 {
					selector := object{}
					for key, value := range placement.NodeSelector {
						selector[key] = value
					}
					obj.pod["nodeSelector"] = selector
				}
				if len(placement.Tolerations) > 0 {
					var tolerations []object
					for _, t := range placement.Tolerations {
						tol := object{"key": t.Key, "operator": "Equal", "effect": t.Effect}
						if t.Value != "" {
							tol["value"] = t.Value
						}
						tolerations = append(tolerations, tol)
					}
					obj.pod["tolerations"] = tolerations
				}
			}
			if resources := pool.Resources; resources != nil {
				limits := workerBudget(resources.Limits)
				obj.container["resources"] = object{"requests": workerBudget(resources.Requests), "limits": limits}
				for _, volume := range obj.pod["volumes"].([]object) {
					if volume["name"] == "tmp" {
						volume["emptyDir"].(object)["sizeLimit"] = limits["ephemeral-storage"]
					}
				}
			}
		}
		if len(w.ports) > 0 {
			sleep := 5
			if role == "gateway" {
				sleep = 30
				obj.spec["replicas"] = r.integer("KAEDE_GATEWAY_WORKERS", 2)
			}
			obj.container["readinessProbe"] = object{"httpGet": object{"path": "/health/ready", "port": w.ports[0]}, "periodSeconds": 3}
			obj.container["startupProbe"] = object{"httpGet": object{"path": "/health/live", "port": w.ports[0]}, "periodSeconds": 3, "failureThreshold": 60}
			if r.snapshot != nil && !r.Development {
				obj.container["livenessProbe"] = object{"httpGet": object{"path": "/health/live", "port": w.ports[0]}, "periodSeconds": 10, "timeoutSeconds": 5, "failureThreshold": 6}
			}
			obj.container["lifecycle"] = object{"preStop": object{"exec": object{"command": []string{"python", "-c", fmt.Sprintf("import time; time.sleep(%d)", sleep)}}}}
		}
	}
}

// Match the API server's canonical quantities. The inventory compares
// strings, so equivalent units such as 1024Mi and 1Gi would signal drift.
func workerBudget(b cfg.ResourceBudget) object {
	quantity := func(value, base int, units ...string) string {
		for len(units) > 1 && value%base == 0 {
			value /= base
			units = units[1:]
		}
		return strconv.Itoa(value) + units[0]
	}
	return object{
		"cpu":               quantity(b.CPUMillis, 1000, "m", "", "k", "M"),
		"memory":            quantity(b.MemoryMiB, 1024, "Mi", "Gi", "Ti", "Pi"),
		"ephemeral-storage": quantity(b.ScratchMiB, 1024, "Mi", "Gi", "Ti", "Pi"),
	}
}
