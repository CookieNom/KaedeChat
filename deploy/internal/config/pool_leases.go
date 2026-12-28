package config

import (
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
)

func VerifyPoolLeases(pools map[string]Pool, raw []byte) error {
	var status struct {
		Ready bool
		Pools map[string]int `json:"destination_pools"`
	}
	if json.Unmarshal(raw, &status) != nil || !status.Ready {
		return errors.New("role streams or destination worker leases are not ready")
	}
	for name, pool := range pools {
		roles := slices.Clone(pool.Roles)
		slices.Sort(roles)
		if status.Pools[strings.Join(roles, ",")]/max(1, pool.Concurrency) < pool.Replicas {
			return fmt.Errorf("worker-%s is missing destination consumer leases", name)
		}
	}
	return nil
}
