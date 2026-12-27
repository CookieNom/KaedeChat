// Package capacity maps data services to their actual volume mounts.
// Bundled PostgreSQL stores WAL inside PGDATA on the same filesystem.
package capacity

type Volume struct {
	Claim, Mount string
	Resources    []string
}

func Volumes(service string) []Volume {
	switch service {
	case "postgres":
		return []Volume{{"postgres-data", "data", []string{"postgres", "wal"}}}
	case "garage":
		return []Volume{{"garage-data", "data", []string{"garage"}}, {"garage-meta", "meta", []string{"garage_meta"}}}
	case "meilisearch":
		return []Volume{{"meilisearch-data", "data", []string{"search"}}}
	}
	return nil
}

func (v Volume) Path() string { return "/capacity/" + v.Claim }

func Command(volumes []Volume) []string {
	command := []string{"python", "-m", "app.core.capacity"}
	for _, v := range volumes {
		for _, resource := range v.Resources {
			command = append(command, resource+"="+v.Path())
		}
	}
	return command
}

// Image keeps pre-sidecar releases and local image maps reproducible.
func Image(images map[string]string) string {
	if pin := images["capacity"]; pin != "" {
		return pin
	}
	return images["backend"]
}
