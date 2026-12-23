// Package deploy provides immutable release inputs for offline rendering.
package deploy

import "embed"

//go:embed revoked.json Caddyfile garage.toml observability/*.yml observability/grafana compose
var Assets embed.FS
