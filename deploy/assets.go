// Package deploy provides immutable release inputs for offline rendering.
package deploy

import "embed"

//go:embed server-images.json revoked.json Caddyfile garage.toml observability/*.yml observability/grafana compose nginx/kaede.conf.example
var Assets embed.FS
