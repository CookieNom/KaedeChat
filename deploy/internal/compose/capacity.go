package compose

import "github.com/CookieNom/KaedeChat/deploy/internal/capacity"

func (b *builder) capacity() {
	b.values["KAEDE_CAPACITY_PROTECTION_ENABLED"] = "true"
	svc := b.service("capacity", "backend")
	b.network(svc, "broker")
	svc["user"] = runtimeUser()
	// Forward SIGTERM to Python during backup instead of waiting for the
	// full writer timeout before Docker kills the reporter as PID 1.
	svc["init"] = true
	svc["read_only"] = true
	svc["security_opt"] = []string{"no-new-privileges:true"}
	svc["cap_drop"] = []string{"ALL"}
	svc["environment"] = object{"KAEDE_DRAGONFLY_URL_FILE": b.secret(svc, b.ref("KAEDE_DRAGONFLY_URL"))}
	var volumes []capacity.Volume
	var mounts []any
	for _, name := range keys(b.services) {
		for _, v := range capacity.Volumes(name) {
			volumes = append(volumes, v)
			// Never populate an empty data volume from the reporter image.
			mounts = append(mounts, object{"type": "volume", "source": v.Claim, "target": v.Path(), "read_only": true, "volume": object{"nocopy": true}})
		}
	}
	svc["volumes"] = mounts
	command := capacity.Command(volumes)
	svc["command"] = command
	svc["healthcheck"] = object{"test": append(append([]string{"CMD"}, command...), "--check"), "interval": "10s", "timeout": "5s", "start_period": "20s", "retries": 6}
}
