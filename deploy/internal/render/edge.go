package render

import (
	"cmp"
	"fmt"
	"path"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy"
	"github.com/CookieNom/KaedeChat/deploy/internal/legacy"
)

func (w rendered) hostNetwork() {
	w.spec["strategy"] = object{"type": "Recreate"}
	w.pod["hostNetwork"] = true
	w.pod["dnsPolicy"] = "ClusterFirstWithHostNet"
}
func (r *renderer) edge() {
	v := r.values
	frontend := workload{name: "frontend", image: r.Frontend, ports: []int{8080}}
	if r.Development {
		frontend.ports = []int{5173}
		frontend.env = settings{"__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS": v["KAEDE_DOMAIN"]}
	}
	r.add(frontend)
	caddy := strings.ReplaceAll(r.asset("Caddyfile"), "\t\troot * /srv/frontend/current\n\t\ttry_files {path} /index.html\n\t\tfile_server", fmt.Sprintf("\t\treverse_proxy frontend:%d", frontend.ports[0]))
	caddy = strings.ReplaceAll(caddy, "host.docker.internal:", "livekit:")
	if r.Development {
		caddy = strings.ReplaceAll(caddy, "\t\t@untrusted_edge not header X-Kaede-Edge-Secret {$KAEDE_EDGE_SECRET}\n\t\trespond @untrusted_edge 403\n", "")
	}
	caddy += "\n:8081 {\n respond /health 200\n}\n"
	cm := r.versioned("ConfigMap", "caddy", settings{"Caddyfile": caddy})
	edge := r.add(workload{name: "caddy", ports: []int{80, 8081},
		env:    settings{"KAEDE_DOMAIN": v["KAEDE_DOMAIN"], "KAEDE_PROXY_SECRET": v["KAEDE_PROXY_SECRET"], "KAEDE_EDGE_SECRET": v["KAEDE_EDGE_SECRET"], "KAEDE_VOICE_ENABLED": r.value("KAEDE_VOICE_ENABLED", "false"), "LIVEKIT_CONTROL_PORT": r.value("LIVEKIT_CONTROL_PORT", "7880")},
		mounts: []mount{config("config", cm, "/etc/caddy"), pvc("data", "caddy-data", "/data"), scratch("state", "/config")}})
	edge.container["readinessProbe"] = object{"httpGet": object{"path": "/health", "port": 8081}}
	if r.EdgePort != 0 {
		r.bridge("caddy", r.EdgePort, 80)
	}
	if r.APIPort != 0 {
		r.bridge("api", r.APIPort, 8000)
	}
	if r.EdgePort != 0 && r.monitoring && r.Bundled == nil {
		if port := r.integer("KAEDE_GRAFANA_HOST_PORT", 18084); port != 0 {
			r.bridge("grafana", port, 3000)
		}
	}
}
func (r *renderer) bridge(name string, port, target int) {
	file := fmt.Sprintf(`{
 admin off
 auto_https off
 log default {
  exclude http.log.error http.handlers.reverse_proxy
 }
}
http://:%d {
 bind 127.0.0.1
 reverse_proxy %s.%s.svc.cluster.local:%d {
 header_up X-Forwarded-For {http.request.header.X-Forwarded-For}
 header_up X-Forwarded-Proto {http.request.header.X-Forwarded-Proto}
 }
}
`, port, name, r.Namespace, target)
	if r.Setup != nil {
		file = strings.Replace(file, " log default {\n  exclude http.log.error http.handlers.reverse_proxy\n }\n", "", 1)
	}
	name += "-bridge"
	cm := r.versioned("ConfigMap", name, settings{"Caddyfile": file})
	w := r.add(workload{name: name, image: images["caddy"], mounts: []mount{config("config", cm, "/etc/caddy"), scratch("state", "/config"), scratch("data", "/data")}})
	w.hostNetwork()
	w.container["readinessProbe"] = object{"tcpSocket": object{"host": "127.0.0.1", "port": port}, "periodSeconds": 3}
}

// Struct field order affects the legacy LiveKit Secret name.
type livekitConfig struct {
	Port    int         `json:"port"`
	Bind    []string    `json:"bind_addresses"`
	RTC     object      `json:"rtc"`
	Keys    settings    `json:"keys"`
	Webhook object      `json:"webhook"`
	Room    object      `json:"room"`
	Turn    *turnConfig `json:"turn,omitempty"`
}
type turnConfig struct {
	Enabled bool   `json:"enabled"`
	Domain  string `json:"domain"`
	UDP     int    `json:"udp_port"`
	TLS     int    `json:"tls_port"`
	Cert    string `json:"cert_file"`
	Key     string `json:"key_file"`
}

func (r *renderer) livekit() {
	v := r.values
	cfg := livekitConfig{
		Port: r.integer("LIVEKIT_CONTROL_PORT", 7880), Bind: []string{"0.0.0.0"},
		RTC:     object{"tcp_port": r.integer("LIVEKIT_RTC_TCP_PORT", 7881), "udp_port": r.integer("LIVEKIT_RTC_UDP_PORT", 7882), "use_external_ip": true},
		Keys:    settings{v["LIVEKIT_API_KEY"]: v["LIVEKIT_API_SECRET"]},
		Webhook: object{"api_key": v["LIVEKIT_API_KEY"], "urls": []string{"http://api." + r.Namespace + ".svc.cluster.local:8000/internal/livekit/webhook"}},
		Room:    object{"empty_timeout": 300},
	}
	tls, udp := r.integer("LIVEKIT_TURN_TLS_PORT", 5349), r.integer("KAEDE_TURN_UDP_PORT", 13478)
	var mounts []mount
	if v["LIVEKIT_TURN_CERT_PATH"] != "" && v["LIVEKIT_TURN_KEY_PATH"] != "" {
		cfg.Turn = &turnConfig{true, cmp.Or(v["LIVEKIT_TURN_DOMAIN"], v["KAEDE_DOMAIN"]), udp, tls, "/tls/tls.crt", "/tls/tls.key"}
		mounts = []mount{host("cert", cfg.Turn.Cert, v["LIVEKIT_TURN_CERT_PATH"], "File"), host("key", cfg.Turn.Key, v["LIVEKIT_TURN_KEY_PATH"], "File")}
	}
	data, err := legacy.Marshal(cfg)
	if err != nil {
		r.err = err
		return
	}
	w := r.add(workload{name: "livekit", ports: []int{cfg.Port}, env: settings{"LIVEKIT_CONFIG": string(data)}, mounts: mounts})
	w.hostNetwork()
}
func (r *renderer) directory(dir, suffix string) settings {
	entries, err := deploy.Assets.ReadDir(dir)
	if err != nil {
		r.err = err
		return nil
	}
	files := settings{}
	for _, e := range entries {
		if !e.IsDir() && strings.HasSuffix(e.Name(), suffix) {
			files[e.Name()] = r.asset(path.Join(dir, e.Name()))
		}
	}
	return files
}
func (r *renderer) observability() {
	files := r.directory("observability", ".yml")
	if r.snapshot != nil {
		// Discover unready API pods without sending any client traffic to them.
		r.resource("Service", "api-metrics", object{"spec": object{
			"clusterIP": "None", "publishNotReadyAddresses": true,
			"selector": object{"app": "api", "app.kubernetes.io/part-of": "kaede"},
			"ports":    []object{{"name": "metrics", "port": 8000, "targetPort": 8000}},
		}})
		const static = "    static_configs:\n      - targets: [\"api:8000\"]"
		const discover = `    dns_sd_configs:
      - names: ["_metrics._tcp.api-metrics"]
        type: SRV
        refresh_interval: 15s`
		if strings.Count(files["prometheus.yml"], static) != 2 {
			r.err = fmt.Errorf("unexpected Prometheus API scrape configuration")
			return
		}
		files["prometheus.yml"] = r.snapshot.Config.Prometheus(strings.ReplaceAll(files["prometheus.yml"], static, discover))
	}
	cm := r.versioned("ConfigMap", "prometheus", files)
	r.add(workload{name: "prometheus", ports: []int{9090}, stateful: true, mounts: []mount{config("config", cm, "/etc/prometheus"), pvc("data", "prometheus-data", "/prometheus")}})
	r.add(workload{name: "loki", ports: []int{3100}, command: []string{"/usr/bin/loki", "-config.file=/etc/loki/local-config.yaml"}})
	mounts := []mount{pvc("data", "grafana-data", "/var/lib/grafana")}
	for _, dir := range []string{"provisioning/datasources", "provisioning/dashboards", "dashboards"} {
		cm := r.versioned("ConfigMap", "grafana-"+path.Base(dir), r.directory("observability/grafana/"+dir, ""))
		dest := "/etc/grafana/" + dir
		if dir == "dashboards" {
			dest = "/var/lib/grafana/dashboards"
		}
		mounts = append(mounts, config(strings.ReplaceAll(dir, "/", "-"), cm, dest))
	}
	r.add(workload{name: "grafana", ports: []int{3000}, stateful: true, mounts: mounts, env: settings{"GF_SECURITY_ADMIN_USER": r.value("GRAFANA_ADMIN_USER", "admin"), "GF_SECURITY_ADMIN_PASSWORD": r.values["GRAFANA_ADMIN_PASSWORD"], "GF_USERS_ALLOW_SIGN_UP": "false", "GF_AUTH_ANONYMOUS_ENABLED": "false"}})
}
