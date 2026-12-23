// Package deploy provides immutable release inputs for offline rendering.
package deploy

import "embed"

//go:embed Caddyfile garage.toml observability/*.yml observability/grafana
var Assets embed.FS
