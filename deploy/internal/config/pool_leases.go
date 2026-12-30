package config

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"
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

type WorkerProbe func(context.Context, string) (json.RawMessage, error)

type routeActivity struct {
	RecentLegacy *bool `json:"recent_legacy_activity"`
	RecentRoles  *bool `json:"recent_role_activity"`
}

// Check both directions before changing any workers. An older release may
// be able to drain the shared queue but cannot confirm a safe rollback.
func CheckRouteActivity(ctx context.Context, probe WorkerProbe) error {
	raw, err := probe(ctx, "worker-status")
	if err != nil {
		return fmt.Errorf("check worker status before changing queues: %w", err)
	}
	var activity routeActivity
	if json.Unmarshal(raw, &activity) != nil || activity.RecentLegacy == nil || activity.RecentRoles == nil {
		return errors.New("upgrade the installed backend to report both shared and role queue activity before changing queues")
	}
	return nil
}

// QueueDrained checks the retiring streams. Work on the destination
// streams is allowed to continue throughout the handover.
func QueueDrained(raw []byte, rollback bool) bool {
	var report struct {
		routeActivity
		Ready           bool
		LegacyDrained   bool   `json:"legacy_drained"`
		Scheduler       string `json:"scheduler_route"`
		LegacyConsumers int    `json:"legacy_consumers"`
		Streams         map[string]struct{ Entries, Pending *int }
	}
	if json.Unmarshal(raw, &report) != nil || !report.Ready || report.Streams == nil {
		return false
	}
	if rollback {
		if report.Scheduler != "legacy" || report.LegacyConsumers < 1 || report.RecentRoles == nil || *report.RecentRoles {
			return false
		}
	} else if report.Scheduler != "roles" || report.RecentLegacy == nil || *report.RecentLegacy || !report.LegacyDrained {
		return false
	}
	if _, ok := report.Streams["taskiq"]; !ok {
		return false
	}
	for name, q := range report.Streams {
		if (name == "taskiq" && !rollback) || (strings.HasPrefix(name, "taskiq:role:") && rollback) {
			if q.Entries == nil || q.Pending == nil || *q.Entries != 0 || *q.Pending != 0 {
				return false
			}
		}
	}
	return true
}

func ConfirmDrain(ctx context.Context, probe WorkerProbe, rollback bool) error {
	raw, err := probe(ctx, "worker-status")
	if err != nil {
		return err
	}
	if !QueueDrained(raw, rollback) {
		return errors.New("queue activity resumed during worker retirement")
	}
	return nil
}

func AwaitDrain(ctx context.Context, probe WorkerProbe, rollback bool) error {
	wait, cancel := context.WithTimeout(ctx, 15*time.Minute)
	defer cancel()
	for {
		if ConfirmDrain(wait, probe, rollback) == nil {
			return nil
		}
		select {
		case <-wait.Done():
			return errors.New("queue drain or scheduler route not confirmed")
		case <-time.After(5 * time.Second):
		}
	}
}
