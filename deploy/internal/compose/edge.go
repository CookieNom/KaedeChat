package compose

import (
	"errors"
	"fmt"
	"strconv"
	"strings"
)

func (b *builder) caddy(svc object, conf string, external bool) {
	script := "set -eu\n"
	for _, key := range []string{"KAEDE_EDGE_SECRET", "KAEDE_PROXY_SECRET"} {
		if external && key == "KAEDE_PROXY_SECRET" {
			continue
		}
		path := b.secret(svc, b.ref(key))
		script += fmt.Sprintf("%[1]s=\"$(cat %[2]s)\"\ntest -n \"$%[1]s\"\nexport %[1]s\n", key, path)
	}
	script += "exec caddy run --config /etc/caddy/Caddyfile --adapter caddyfile"
	svc["entrypoint"] = []string{"/bin/sh", "-ec", escape(script)}
	svc["command"] = []string{}
	name := "Caddyfile"
	if external {
		name = "edge.caddy"
	}
	b.file(svc, name, "/etc/caddy/Caddyfile", []byte(conf))
}
func (b *builder) edge() {
	front := b.service("frontend", "frontend")
	b.network(front, "web")
	caddy := b.service("caddy", "caddy")
	networks := []string{"web", "app-api", "app-gateway", "app-public", "edge"}
	routes := b.asset("Caddyfile")
	routes = strings.Replace(routes, "auto_https off", "auto_https off\n\tadmin off\n\tpersist_config off", 1)
	routes = strings.Replace(routes, "\t\troot * /srv/frontend/current\n\t\ttry_files {path} /index.html\n\t\tfile_server", "\t\treverse_proxy frontend:8080", 1)
	if strings.Contains(routes, "/srv/frontend/current") || !strings.Contains(routes, "@api path /health/ready") {
		b.err = errors.New("incompatible Caddy template")
		return
	}
	hosts := []string{b.s.Config.Domain}
	if b.garage() {
		networks = append(networks, "storage")
		hosts = append(hosts, "media."+b.s.Config.Domain)
	} else {
		prefix, _, ok := strings.Cut(routes, "http://media.")
		_, tail, exists := strings.Cut(routes, "# Only the configured relay operator")
		if !ok || !exists {
			b.err = errors.New("missing media route markers")
			return
		}
		routes = prefix + "# Only the configured relay operator" + tail
	}
	if b.values["KAEDE_PUSH_RELAY_SERVICE_ENABLED"] == "true" {
		hosts = append(hosts, "push."+b.s.Config.Domain)
	} else {
		routes, _, _ = strings.Cut(routes, "# Only the configured relay operator")
	}
	if b.voice() {
		caddy["extra_hosts"] = []string{"host.docker.internal:host-gateway"}
		if b.PublicTLS {
			networks = append(networks, "out-caddy")
		}
	}
	caddy["environment"] = settings{"KAEDE_DOMAIN": b.s.Config.Domain, "KAEDE_VOICE_ENABLED": b.setting("KAEDE_VOICE_ENABLED", "false"), "LIVEKIT_CONTROL_PORT": b.setting("LIVEKIT_CONTROL_PORT", "7880")}
	b.caddy(caddy, routes, false)
	if !b.PublicTLS {
		port := b.EdgePort
		if port == 0 {
			port = b.integer("KAEDE_CADDY_HOST_PORT", 18081)
		}
		if port < 1024 || port > 65535 {
			b.err = errors.New("invalid loopback edge port")
			return
		}
		caddy["ports"] = []string{fmt.Sprintf("127.0.0.1:%d:80", port)}
		// A Docker internal network cannot publish host ports reliably.
		networks = append(networks, "out-caddy")
	} else {
		limits := b.service("limits", "nginx")
		b.network(limits, "edge", "ingress")
		nginx := strings.NewReplacer("DOMAIN", b.s.Config.Domain, "MEDIA_BYTES", strconv.Itoa(b.integer("KAEDE_MEDIA_MAX_ATTACHMENT_BYTES", 15<<20)+(1<<20))).Replace(b.asset("compose/nginx.conf"))
		b.file(limits, "nginx.conf", "/etc/nginx/nginx.conf", []byte(nginx))
		tls := b.service("tls", "caddy")
		b.network(tls, "ingress", "out-tls")
		tls["ports"] = []string{"80:80", "443:443", "443:443/udp"}
		b.volume(tls, "tls-data", "/data")
		b.volume(tls, "tls-state", "/config")
		b.caddy(tls, strings.Replace(b.asset("compose/edge.caddy"), "HOSTS", strings.Join(hosts, ", "), 1), true)
	}
	b.network(caddy, networks...)
}

// InstalledEdge reads the immutable model, including overrides supplied only
// on the original deploy command line.
func (p *Project) InstalledEdge() (bool, int, error) {
	m, err := p.model()
	if err != nil {
		return false, 0, err
	}
	ports, _ := m.Services["caddy"]["ports"].([]any)
	if m.Services["tls"] != nil && m.Services["limits"] != nil && len(ports) == 0 {
		return true, 0, nil
	}
	if m.Services["tls"] == nil && len(ports) == 1 {
		var port int
		if n, _ := fmt.Sscanf(fmt.Sprint(ports[0]), "127.0.0.1:%d:80", &port); n == 1 && port >= 1024 && port <= 65535 && ports[0] == fmt.Sprintf("127.0.0.1:%d:80", port) {
			return false, port, nil
		}
	}
	return false, 0, errors.New("unknown installed Community edge layout")
}
