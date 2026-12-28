package render

import (
	"crypto/sha256"
	"fmt"
)

// Baselines recorded before Prometheus configuration was captured used
// the same single scrape job. Never substitute the current scrape targets.
const setupPrometheus = `global:
  scrape_interval: 15s
rule_files:
  - /etc/prometheus/alerts.yml
scrape_configs:
  - job_name: kaede-api
    metrics_path: /metrics
    static_configs:
      - targets: ["api:8000"]
`

func (s SetupLayout) supported() bool {
	digest := func(text string) string { return fmt.Sprintf("%x", sha256.Sum256([]byte(text))) }
	if s.Prometheus != "" && s.Prometheus != setupPrometheus || digest(s.Alerts) != "5a1d9e4ff1c04866fa70137b61c7c7f703af3d084e56eb74113f6c0fc2f42809" {
		return false
	}
	// The public service, role environment and Caddy routes must agree.
	switch digest(s.EnvironmentKeys) {
	case "61a231c7c2bf27d0e4b8082d36108a0829a3b0b6393990598daac1f1bfa74392":
		return digest(s.Caddyfile) == "025d4e5d1d64b0b766eb854782f347c2f8fcf3cbdf8ced8d80b71915a351ab0e"
	case "bfa0ce1517645a5056381bf03ac1548fe2d8eb45802bdf0f2f8eb855c2f5d2e2":
		return digest(s.Caddyfile) == "c62dc4857e83ba672e71d053f787f7203a9f996ae64a138ccd3975edfe94bbc6"
	}
	return false
}
