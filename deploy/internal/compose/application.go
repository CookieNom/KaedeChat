package compose

import (
	"fmt"
	"github.com/CookieNom/KaedeChat/deploy/internal/catalog"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"sort"
	"strconv"
	"strings"
)

func (b *builder) hostPath(svc object, key, target string, dir bool) {
	src := b.values[key]
	if !filepath.IsAbs(src) {
		b.err = fmt.Errorf("%s requires an absolute host path", key)
		return
	}
	if key == "LIVEKIT_TURN_CERT_PATH" || key == "LIVEKIT_TURN_KEY_PATH" {
		resolved, err := filepath.EvalSymlinks(src)
		if err != nil {
			b.err = fmt.Errorf("cannot resolve %s", key)
			return
		}
		src = resolved
	}
	info, err := os.Lstat(src)
	if err != nil || (dir && !info.IsDir()) || (!dir && !info.Mode().IsRegular()) {
		b.err = fmt.Errorf("unsafe or missing host path for %s", key)
		return
	}
	bind(svc, escape(src), target)
}
func (b *builder) application() {
	b.capacity()
	pools := b.s.Config.Workers
	if len(pools) > 0 {
		var roles []string
		for _, p := range pools {
			roles = append(roles, p.Roles...)
		}
		sort.Strings(roles)
		b.values["KAEDE_TASK_ENABLED_ROLES"] = strings.Join(roles, ",")
		b.values["KAEDE_TASK_ROUTES"] = "roles"
	} else {
		pools = map[string]config.Pool{"": b.s.Config.CombinedWorker}
	}
	if b.s.Config.Scanners["photodna"].Mode == "dedicated" {
		b.values["KAEDE_PHOTODNA_SCANNER_URL"] = "http://photodna:8310"
		b.app("photodna", "photodna", config.Pool{})
	}
	for _, name := range []string{"api", "gateway", "public", "scheduler", "migrate", "preflight", "storage-init"} {
		b.app(name, name, config.Pool{})
	}
	for _, pool := range keys(pools) {
		name := "worker"
		if pool != "" {
			name += "-" + pool
		}
		b.app(name, "worker", pools[pool])
	}
}
func (b *builder) app(name, role string, pool config.Pool) {
	svc := b.service(name, "backend")
	vals := maps.Clone(b.values)
	refs := maps.Clone(b.s.Config.Credentials)
	if role != "photodna" && vals["KAEDE_PHOTODNA_SCANNER_URL"] != "" {
		delete(vals, "PHOTODNA_EDGEHASHGENERATOR")
		delete(refs, "KAEDE_PHOTODNA_SUBSCRIPTION_KEY")
	}
	var env, access settings
	var err error
	if role == "worker" {
		env, access, err = catalog.PoolEnvironment(pool.Roles, vals, refs)
	} else {
		env, access, err = catalog.RoleEnvironment(role, vals, refs)
	}
	if err != nil {
		b.err = err
		return
	}
	for ref := range access {
		b.secret(svc, ref)
	}
	// Compose bind-mounted credentials are owned by the installing UID. Run
	// unprivileged with that identity rather than making credential files public.
	svc["user"] = runtimeUser()
	svc["read_only"] = true
	// Linux charges tmpfs pages to the container. Bound scratch separately
	// so a full spool still leaves memory for the process to report it.
	scratch := "512m"
	if role == "api" || role == "worker" {
		scratch = "2g"
		svc["mem_limit"] = "4g"
	}
	svc["tmpfs"] = []string{"/tmp:rw,nosuid,nodev,mode=1777,size=" + scratch}
	svc["security_opt"] = []string{"no-new-privileges:true"}
	svc["cap_drop"] = []string{"ALL"}
	svc["init"] = true
	var networks []string
	if env["KAEDE_DRAGONFLY_URL_FILE"] != "" && role != "preflight" {
		networks = append(networks, "broker")
	}
	if env["KAEDE_DATABASE_URL_FILE"] != "" && role != "preflight" {
		networks = append(networks, "db")
	}
	if env["KAEDE_MEDIA_S3_ACCESS_KEY_FILE"] != "" && role != "preflight" && role != "migrate" {
		if b.garage() {
			networks = append(networks, "storage")
		} else {
			networks = append(networks, "out-"+name)
		}
	}
	if role == "api" || role == "worker" {
		if b.bundledSearch() && catalog.Needs(pool.Roles, "meilisearch") {
			networks = append(networks, "search")
		}
		if catalog.Needs(pool.Roles, "clamav") {
			networks = append(networks, "antivirus")
		}
		if b.s.Config.Scanners["photodna"].Mode == "dedicated" && catalog.Needs(pool.Roles, "photodna") {
			networks = append(networks, "scanner")
		}
		if b.voice() && catalog.Needs(pool.Roles, "voice") {
			svc["extra_hosts"] = []string{"host.docker.internal:host-gateway"}
		}
	}
	if env["PHOTODNA_EDGEHASHGENERATOR"] != "" && env["KAEDE_PHOTODNA_ENABLED"] == "true" {
		b.hostPath(svc, "PHOTODNA_EDGEHASHGENERATOR", "/opt/photodna", true)
		env["PHOTODNA_EDGEHASHGENERATOR"] = "/opt/photodna"
	}
	switch role {
	case "api", "gateway", "public":
		networks = append(networks, "app-"+role)
		module, port, size := "app.main:app", "8000", "1048576"
		if role == "public" {
			module, port, size = "app.public_app:app", "8002", "65536"
			catalog.PublicEnvironment(env, b.credential("KAEDE_GATEWAY_SECRET_KEY"), b.s.Secrets[refs["KAEDE_AFFILIATE_CREDENTIALS"]])
			networks = append(networks, "out-public")
			if b.bundledSearch() {
				networks = append(networks, "search")
			}
		} else if role == "api" {
			networks = append(networks, "out-api")
			if b.voice() {
				svc["ports"] = []string{fmt.Sprintf("127.0.0.1:%d:8000", b.integer("KAEDE_API_HOST_PORT", 18082))}
			}
			if b.monitoring() {
				networks = append(networks, "metrics", "monitoring")
			}
		} else {
			module, port, size = "app.gateway:app", "8001", "65536"
			svc["scale"] = b.integer("KAEDE_GATEWAY_WORKERS", 1)
		}
		if role != "gateway" && vals["KAEDE_VENDOR_DIR"] != "" {
			b.hostPath(svc, "KAEDE_VENDOR_DIR", "/opt/kaede/extensions", true)
			env["KAEDE_VENDOR_DIR"] = "/opt/kaede/extensions"
		}
		cmd := []string{"uvicorn", module, "--host", "0.0.0.0", "--port", port, "--no-access-log", "--ws-max-size", size, "--timeout-graceful-shutdown", "60"}
		if role == "api" {
			cmd = append(cmd, "--workers", strconv.Itoa(b.integer("KAEDE_API_WORKERS", 1)))
		}
		svc["command"] = cmd
		svc["healthcheck"] = httpProbe(port, "/health/ready")
	case "scheduler":
		env["KAEDE_WORKER_PROBE"] = "1"
		svc["healthcheck"] = object{"test": []string{"CMD", "python", "-m", "app.core.worker_probe", "1", "--live"}, "interval": "10s", "timeout": "5s", "start_period": "100s", "retries": 6}
	case "preflight":
		svc["network_mode"] = "none"
		if b.voice() {
			svc["command"] = []string{"kaede", "preflight", "--voice"}
		}
	case "worker":
		for _, task := range []string{"federation", "push", "bots", "email", "maintenance", "voice", "background-removal"} {
			if catalog.Needs(pool.Roles, task) {
				networks = append(networks, "out-"+name)
				break
			}
		}
		concurrency := pool.Concurrency
		if concurrency == 0 {
			concurrency = 1
		}
		svc["command"] = []string{"taskiq", "worker", "app.tasks:broker", "--workers", strconv.Itoa(concurrency), "--max-async-tasks", "8", "--max-prefetch", "2"}
		env["KAEDE_WORKER_PROBE"] = "1"
		svc["healthcheck"] = object{"test": []string{"CMD", "python", "-m", "app.core.worker_probe", strconv.Itoa(concurrency)}, "interval": "5s", "timeout": "5s", "start_period": "100s", "retries": 6}
		svc["scale"] = pool.Replicas
		svc["stop_grace_period"] = "120s"
		env["VIPS_CONCURRENCY"] = "2"
		env["OPENBLAS_NUM_THREADS"] = "1"
		env["OMP_NUM_THREADS"] = "1"
		env["MKL_NUM_THREADS"] = "1"
		env["MALLOC_ARENA_MAX"] = "2"
		if catalog.Needs(pool.Roles, "background-removal") && vals["KAEDE_MEDIA_STICKER_BACKGROUND_REMOVAL_ENABLED"] == "true" {
			env["REMBG_HOME"] = "/models/rembg"
			b.volume(svc, "rembg-models", "/models/rembg:ro")
		}
	case "photodna":
		svc["command"] = []string{"uvicorn", "app.media.scanner:app", "--host", "0.0.0.0", "--port", "8310", "--no-access-log"}
		svc["scale"] = b.s.Config.Scanners["photodna"].Replicas
		svc["healthcheck"] = httpProbe("8310", "/ready")
		networks = append(networks, "scanner", "out-scanner")
	}
	if len(networks) > 0 {
		sort.Strings(networks)
		b.network(svc, slices.Compact(networks)...)
	}
	for k, v := range env {
		env[k] = escape(v)
	}
	svc["environment"] = env
}
func httpProbe(port, path string) object {
	return object{"test": []string{"CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:" + port + path + "',timeout=3).read()"}, "interval": "5s", "timeout": "5s", "start_period": "90s", "retries": 6}
}
