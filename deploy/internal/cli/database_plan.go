package cli

import (
	"strconv"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
)

// SQLAlchemy pools belong to individual server processes. Worker tasks,
// migrations and operator sessions also use PostgreSQL outside these pools.
type databasePlan struct {
	PublicProcesses    int `json:"public_processes"`
	APIProcesses       int `json:"api_processes"`
	GatewayProcesses   int `json:"gateway_processes"`
	APIConnections     int `json:"api_connections_per_process"`
	GatewayConnections int `json:"gateway_connections_per_process"`
	WebTotal           int `json:"web_pool_ceiling"`
	WithSurge          int `json:"web_with_surge"`
}

func webConnections(c *config.Config, items []kubernetes.Object) *databasePlan {
	value := func(key string, fallback int) int {
		if v, e := strconv.Atoi(c.Settings[key]); e == nil {
			return v
		}
		return fallback
	}
	api := value("KAEDE_API_WORKERS", 1)
	gateway := value("KAEDE_GATEWAY_WORKERS", 1)
	replicas := 1
	public := 1
	if len(items) > 0 {
		api = value("KAEDE_API_WORKERS", 4)
		if c.Profile == "development" {
			api = 1
		}
		for _, item := range items {
			if item["kind"] != "Deployment" {
				continue
			}
			count, _ := item["spec"].(kubernetes.Object)["replicas"].(int)
			switch item["metadata"].(kubernetes.Object)["name"] {
			case "api":
				replicas = count
			case "public":
				public = count
			case "gateway":
				gateway = count
			}
		}
	}
	d := &databasePlan{PublicProcesses: public, APIProcesses: api * replicas, GatewayProcesses: gateway,
		APIConnections:     value("KAEDE_API_DB_POOL_SIZE", 5) + value("KAEDE_API_DB_MAX_OVERFLOW", 10),
		GatewayConnections: value("KAEDE_GATEWAY_DB_POOL_SIZE", 5) + value("KAEDE_GATEWAY_DB_MAX_OVERFLOW", 10)}
	d.WebTotal = (d.APIProcesses+public)*d.APIConnections + d.GatewayProcesses*d.GatewayConnections
	d.WithSurge = d.WebTotal
	if len(items) > 0 {
		// Reserve room for one extra pod from each web deployment.
		d.WithSurge += (api+1)*d.APIConnections + d.GatewayConnections
	}
	return d
}
