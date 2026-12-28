package config

import (
	"errors"
	"fmt"
	"net"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

var placeholder = regexp.MustCompile(`(?i)[\x00-\x1f\x7f\[\]]|change-me|changeme|not-configured|not-used|replace[-_]`)
var email = regexp.MustCompile(`^[^\s@]+@[^\s@]+\.[^\s@]+$`)

func (c *Config) validatePublic() error {
	values := c.Settings
	if target := values["PROMETHEUS_ALERTMANAGER"]; target != "" {
		host, raw, err := net.SplitHostPort(target)
		port, e := strconv.Atoi(raw)
		if err != nil || len(host) > 253 || !domain.MatchString(host) || net.ParseIP(host) != nil || e != nil || port < 1 || port > 65535 || strconv.Itoa(port) != raw {
			return errors.New("PROMETHEUS_ALERTMANAGER requires a DNS hostname and TCP port, for example alerts.example.org:443")
		}
		if values["KAEDE_OBSERVABILITY_ENABLED"] != "true" {
			return errors.New("enable monitoring before setting PROMETHEUS_ALERTMANAGER")
		}
	}
	if host := values["LIVEKIT_TURN_DOMAIN"]; host != "" {
		if len(host) > 253 || !domain.MatchString(host) || !strings.Contains(host, ".") || net.ParseIP(host) != nil || strings.HasSuffix(host, ".localhost") {
			return errors.New("LIVEKIT_TURN_DOMAIN requires a public DNS hostname")
		}
	}
	for _, raw := range strings.Fields(strings.ReplaceAll(values["KAEDE_MEDIA_UPLOAD_ORIGINS"], ",", " ")) {
		u, err := url.Parse(raw)
		if err != nil || u.User != nil || u.RawQuery != "" || u.Fragment != "" || u.Path != "" && u.Path != "/" {
			return errors.New("invalid media upload origin")
		}
		host := strings.ToLower(u.Hostname())
		ip := net.ParseIP(host)
		local := host == "localhost" || strings.HasSuffix(host, ".localhost") || ip.IsLoopback()
		port, err := strconv.Atoi(u.Port())
		if (!domain.MatchString(host) && ip == nil) || (u.Port() != "" && (err != nil || port < 1 || port > 65535)) ||
			(u.Scheme != "https" && (u.Scheme != "http" || c.Profile != "development" || !local)) {
			return errors.New("expected HTTPS upload origin or local development host")
		}
	}
	landing := values["KAEDE_LANDING_PAGE"]
	if landing != "" && landing != "default" && landing != "custom" {
		return errors.New("invalid landing page")
	}
	limits := map[string]int{"INSTANCE_NAME": 200, "OPERATOR_NAME": 300, "JURISDICTION": 300, "EFFECTIVE_DATE": 10, "MINIMUM_AGE": 3, "CONTACT_EMAIL": 254}
	required := landing == "custom"
	for name := range limits {
		if name != "CONTACT_EMAIL" && values["KAEDE_LEGAL_"+name] != "" {
			required = true
		}
	}
	for name, limit := range limits {
		key := "KAEDE_LEGAL_" + name
		v := strings.TrimSpace(values[key])
		if !required && v == "" {
			continue
		}
		if v == "" || utf8.RuneCountInString(v) > limit || placeholder.MatchString(v) {
			return fmt.Errorf("invalid %s", key)
		}
		switch name {
		case "CONTACT_EMAIL":
			if !email.MatchString(v) {
				return errors.New("invalid legal contact address")
			}
		case "EFFECTIVE_DATE":
			if _, err := time.Parse("2006-01-02", v); err != nil {
				return errors.New("invalid legal effective date")
			}
		case "MINIMUM_AGE":
			age, err := strconv.Atoi(v)
			if err != nil || age < 1 || age > 120 {
				return errors.New("invalid legal minimum age")
			}
		}
	}
	return nil
}

// Prometheus keeps the original configuration byte-for-byte unless the
// operator has configured an independent HTTPS notification destination.
func (c *Config) Prometheus(base string) string {
	target := c.Settings["PROMETHEUS_ALERTMANAGER"]
	if target == "" {
		return base
	}
	return base + fmt.Sprintf(`
alerting:
  alert_relabel_configs:
    - target_label: kaede_domain
      replacement: %q
  alertmanagers:
    - scheme: https
      api_version: v2
      follow_redirects: false
      static_configs:
        - targets: [%q]
`, c.Domain, target)
}
