package compose

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"slices"
	"strings"
	"time"
)

type serviceState struct {
	Service, State, Health, Labels string
}

// CheckServices compares the staged release to the current containers.
// Do not include raw Docker output in diagnostics. It contains commands,
// host paths and labels that can carry private installation details.
func (p *Project) CheckServices(ctx context.Context) error {
	_, err := p.CheckRestart(ctx, nil)
	return err
}

func (p *Project) serviceStatus(ctx context.Context) ([]byte, error) {
	op, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	data, err := p.Command(op, "ps", "--all", "--format", "json").Output()
	if err != nil {
		return nil, errors.New("could not inspect Community services with docker compose ps")
	}
	return data, nil
}

func parseServiceStates(data []byte) ([]serviceState, error) {
	// Compose v2 releases use either a JSON array or a stream of objects.
	data = bytes.TrimSpace(data)
	var rows []serviceState
	invalid := errors.New("unexpected docker compose ps response")
	if bytes.HasPrefix(data, []byte("[")) {
		if json.Unmarshal(data, &rows) != nil {
			return nil, invalid
		}
	} else {
		decoder := json.NewDecoder(bytes.NewReader(data))
		for {
			var row serviceState
			err := decoder.Decode(&row)
			if err == io.EOF {
				break
			}
			if err != nil || row.Service == "" {
				return nil, invalid
			}
			rows = append(rows, row)
		}
	}
	return rows, nil
}

func (s serviceState) oneOff() bool {
	return strings.Contains(","+strings.ToLower(s.Labels)+",", ",com.docker.compose.oneoff=true,")
}

func setupJob(name string) bool {
	return name == "migrate" || name == "storage-init" || name == "preflight"
}

// RecoveryServices refuses to mistake a compose run helper for its parent
// service. A helper can outlive the backup process and its installation lock.
func (p *Project) RecoveryServices(ctx context.Context) ([]string, error) {
	data, err := p.serviceStatus(ctx)
	if err != nil {
		return nil, err
	}
	rows, err := parseServiceStates(data)
	if err != nil {
		return nil, err
	}
	var active []string
	for _, row := range rows {
		if row.Service == "" {
			return nil, errors.New("missing Compose service identity")
		}
		if row.State == "exited" || row.State == "dead" {
			continue
		}
		if row.oneOff() {
			return nil, errors.New("a Compose helper is still active, wait for it to exit before recovery")
		}
		switch row.State {
		case "created":
			continue
		case "running":
			// Compose up can run a setup job without the one-off label.
			// Never include it in a backup's stop or restart set.
			if setupJob(row.Service) {
				return nil, fmt.Errorf("Community job %s is still running, wait for it to finish before recovery", row.Service)
			}
			active = append(active, row.Service)
		default:
			return nil, errors.New("cannot confirm stable Compose service state, inspect the project before recovery")
		}
	}
	slices.Sort(active)
	return slices.Compact(active), nil
}

// CheckRestart checks every configured replica of the named services, or
// the entire release for nil. A true result means readiness is still pending.
func (p *Project) CheckRestart(ctx context.Context, names []string) (bool, error) {
	m, err := p.model()
	if err != nil {
		return false, err
	}
	data, err := p.serviceStatus(ctx)
	if err != nil {
		return false, err
	}
	return m.checkServices(data, names)
}

func (m model) checkServices(data []byte, names []string) (bool, error) {
	rows, err := parseServiceStates(data)
	if err != nil {
		return false, err
	}
	if names == nil {
		names = keys(m.Services)
	}
	running, ready := map[string]int{}, map[string]int{}
	starting := map[string]bool{}
	for _, row := range rows {
		if row.State != "running" || row.oneOff() {
			continue
		}
		running[row.Service]++
		if row.Health == "starting" {
			starting[row.Service] = true
		}
		if row.Health == "healthy" || row.Health == "" && m.Services[row.Service]["healthcheck"] == nil {
			ready[row.Service]++
		}
	}
	var issues []string
	wait := false
	for _, name := range names {
		if setupJob(name) {
			continue
		}
		if m.Services[name] == nil {
			return false, errors.New("unexpected service outside the installed Compose model")
		}
		count, ok := m.Services[name]["scale"].(int)
		if !ok {
			count = 1
		}
		if ready[name] != count || running[name] != count {
			wait = wait || name == "api" || starting[name]
			issues = append(issues, fmt.Sprintf("%s (%d ready, %d running, %d expected)", name, ready[name], running[name], count))
		}
	}
	if len(issues) > 0 {
		return wait, fmt.Errorf("Community services need attention: %s", strings.Join(issues, ", "))
	}
	return false, nil
}
