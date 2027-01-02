package compose

import (
	"cmp"
	"encoding/json"
	"fmt"
	"net"
	"net/url"
	"strconv"
	"strings"
)

func (b *builder) garage() bool {
	return b.setting("KAEDE_MEDIA_STORAGE_BACKEND", "garage") == "garage"
}
func (b *builder) voice() bool      { return b.values["KAEDE_VOICE_ENABLED"] == "true" }
func (b *builder) monitoring() bool { return b.values["KAEDE_OBSERVABILITY_ENABLED"] == "true" }
func (b *builder) bundledSearch() bool {
	endpoint, err := url.Parse(b.setting("KAEDE_SEARCH_URL", "http://meilisearch:7700"))
	return err == nil && endpoint.Hostname() == "meilisearch" && b.values["KAEDE_SEARCH_ENABLED"] == "true"
}
func (b *builder) integer(key string, defaultValue int) int {
	raw, ok := b.values[key]
	if !ok {
		return defaultValue
	}
	n, err := strconv.Atoi(raw)
	if err != nil || n < 1 {
		b.err = fmt.Errorf("invalid setting %s", key)
	}
	return n
}
func (b *builder) ref(key string) string { return b.s.Config.Credentials[key] }
func (b *builder) credential(key string) string {
	value := b.s.Secrets[b.ref(key)]
	if value == "" {
		b.err = fmt.Errorf("missing credential for %s", key)
	}
	return value
}

// Some vendor images only accept direct values. Give each only its own
// credentials in a protected raw file. Never interpolate them into the model.
func (b *builder) vendor(svc object, name string, secrets settings) {
	var lines strings.Builder
	for _, k := range keys(secrets) {
		if strings.ContainsAny(secrets[k], "\r\n\x00") {
			b.err = fmt.Errorf("%s requires a single-line credential", name)
			return
		}
		fmt.Fprintf(&lines, "%s=%s\n", k, secrets[k])
	}
	b.files[name+".env"] = []byte(lines.String())
	svc["env_file"] = []object{{"path": "./" + name + ".env", "format": "raw"}}
}
func (b *builder) infrastructure() {
	pg := b.service("postgres", "postgres")
	pg["environment"].(object)["POSTGRES_PASSWORD_FILE"] = b.secret(pg, b.ref("POSTGRES_PASSWORD"))
	b.network(pg, "db")
	broker := b.service("dragonfly", "dragonfly")
	b.vendor(broker, "dragonfly", settings{"DFLY_requirepass": b.credential("DRAGONFLY_PASSWORD")})
	b.network(broker, "broker")
	av := b.service("clamav", "clamav")
	b.network(av, "antivirus", "out-clamav")
	if count := b.s.Config.Scanners["clamav"].Replicas; count > 1 {
		av["scale"] = count
		av["volumes"] = []string{"/var/lib/clamav"}
		delete(b.volumes, "clamav-data")
	}
	if b.garage() {
		garage := b.service("garage", "garage")
		b.network(garage, "storage")
		garage["command"] = []string{"/garage", "server", "--single-node", "--default-bucket"}
		garage["environment"] = settings{"RUST_LOG": "warn,garage_api_common::generic_server=off", "GARAGE_DEFAULT_BUCKET": escape(b.setting("KAEDE_MEDIA_ATTACHMENTS_BUCKET", "kaede-attachments")), "GARAGE_RPC_PUBLIC_ADDR": "garage:3901"}
		b.vendor(garage, "garage", settings{"GARAGE_RPC_SECRET": b.credential("GARAGE_RPC_SECRET"), "GARAGE_ADMIN_TOKEN": b.credential("GARAGE_ADMIN_TOKEN"), "GARAGE_DEFAULT_ACCESS_KEY": b.credential("KAEDE_MEDIA_S3_ACCESS_KEY"), "GARAGE_DEFAULT_SECRET_KEY": b.credential("KAEDE_MEDIA_S3_SECRET_KEY")})
		b.file(garage, "garage.toml", "/etc/garage.toml", []byte(b.asset("garage.toml")))
		b.volume(garage, "garage-meta", "/var/lib/garage/meta")
		b.volume(garage, "garage-data", "/var/lib/garage/data")
	}
	if b.bundledSearch() {
		search := b.service("meilisearch", "meilisearch")
		b.network(search, "search")
		b.volume(search, "meilisearch-data", "/meili_data")
		search["environment"] = settings{"MEILI_ENV": "production", "MEILI_NO_ANALYTICS": "true", "MEILI_UPGRADE_DB": "true"}
		b.vendor(search, "meilisearch", settings{"MEILI_MASTER_KEY": b.credential("KAEDE_SEARCH_MASTER_KEY")})
	}
	if b.voice() {
		b.livekit()
	}
	if b.monitoring() {
		b.observability()
	}
}
func (b *builder) livekit() {
	ip := net.ParseIP(b.DockerGateway)
	if ip == nil || !ip.IsPrivate() {
		b.err = fmt.Errorf("voice requires an explicit private Docker bridge address")
		return
	}
	svc := b.service("livekit", "livekit")
	svc["network_mode"] = "host"
	key := b.credential("LIVEKIT_API_KEY")
	port := b.integer("LIVEKIT_CONTROL_PORT", 7880)
	b.values["LIVEKIT_CONTROL_PORT"] = strconv.Itoa(port)
	b.values["KAEDE_VOICE_LIVEKIT_URL"] = "http://host.docker.internal:" + strconv.Itoa(port)
	config := object{
		"port": port, "bind_addresses": []string{"127.0.0.1", b.DockerGateway},
		"rtc":     object{"tcp_port": b.integer("LIVEKIT_RTC_TCP_PORT", 7881), "udp_port": b.integer("LIVEKIT_RTC_UDP_PORT", 7882), "use_external_ip": true},
		"keys":    settings{key: b.credential("LIVEKIT_API_SECRET")},
		"webhook": object{"api_key": key, "urls": []string{"http://127.0.0.1:" + strconv.Itoa(b.integer("KAEDE_API_HOST_PORT", 18082)) + "/internal/livekit/webhook"}},
		"room":    object{"empty_timeout": 300},
	}
	if b.values["LIVEKIT_TURN_CERT_PATH"] != "" || b.values["LIVEKIT_TURN_KEY_PATH"] != "" {
		b.hostPath(svc, "LIVEKIT_TURN_CERT_PATH", "/tls/tls.crt", false)
		b.hostPath(svc, "LIVEKIT_TURN_KEY_PATH", "/tls/tls.key", false)
		config["turn"] = object{"enabled": true, "domain": cmp.Or(b.values["LIVEKIT_TURN_DOMAIN"], b.s.Config.Domain), "udp_port": b.integer("KAEDE_TURN_UDP_PORT", 13478), "tls_port": b.integer("LIVEKIT_TURN_TLS_PORT", 5349), "cert_file": "/tls/tls.crt", "key_file": "/tls/tls.key"}
	}
	data, err := json.Marshal(config)
	if err != nil {
		b.err = err
		return
	}
	b.file(svc, "livekit.json", "/etc/kaede/livekit.json", data)
	svc["command"] = []string{"--config", "/etc/kaede/livekit.json"}
}
func (b *builder) observability() {
	b.values["KAEDE_METRICS_ENABLED"] = "true"
	prom := b.service("prometheus", "prometheus")
	networks := []string{"metrics", "monitoring"}
	if b.values["PROMETHEUS_ALERTMANAGER"] != "" {
		networks = append(networks, "out-prometheus")
	}
	b.network(prom, networks...)
	for _, f := range []string{"prometheus.yml", "alerts.yml"} {
		b.config(prom, f, "/etc/prometheus/"+f, "observability/"+f)
	}
	b.volume(prom, "prometheus-data", "/prometheus")
	loki := b.service("loki", "loki")
	b.network(loki, "monitoring")
	grafana := b.service("grafana", "grafana")
	b.network(grafana, "monitoring", "out-grafana")
	b.volume(grafana, "grafana-data", "/var/lib/grafana")
	grafana["ports"] = []string{fmt.Sprintf("127.0.0.1:%d:3000", b.integer("KAEDE_GRAFANA_HOST_PORT", 18084))}
	grafana["environment"] = settings{"GF_SECURITY_ADMIN_USER": escape(b.setting("GRAFANA_ADMIN_USER", "admin")), "GF_USERS_ALLOW_SIGN_UP": "false", "GF_AUTH_ANONYMOUS_ENABLED": "false"}
	b.vendor(grafana, "grafana", settings{"GF_SECURITY_ADMIN_PASSWORD": b.credential("GRAFANA_ADMIN_PASSWORD")})
	for _, folder := range []string{"datasources", "dashboards"} {
		rel := "provisioning/" + folder + "/kaede.yml"
		b.config(grafana, folder, "/etc/grafana/"+rel, "observability/grafana/"+rel)
	}
	b.config(grafana, "overview", "/var/lib/grafana/dashboards/kaede-overview.json", "observability/grafana/dashboards/kaede-overview.json")
}
func (b *builder) config(svc object, key, target, src string) {
	content := b.asset(src)
	if src == "observability/prometheus.yml" {
		content = b.s.Config.Prometheus(content)
	}
	b.configs[key] = object{"content": escape(content)}
	mounts, _ := svc["configs"].([]object)
	svc["configs"] = append(mounts, object{"source": key, "target": target})
}
