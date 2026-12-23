package config

import "slices"

// WorkerService resolves a worker role using the deployed revision. An
// installation without explicit pools uses the combined worker service.
func (c *Config) WorkerService(role string) string {
	if len(c.Workers) == 0 && slices.Contains(roleNames, role) {
		return "worker"
	}
	for pool, worker := range c.Workers {
		if slices.Contains(worker.Roles, role) {
			return "worker-" + pool
		}
	}
	return ""
}
