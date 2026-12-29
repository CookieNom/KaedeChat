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
	m, err := p.model()
	if err != nil {
		return err
	}
	data, err := p.serviceStatus(ctx)
	if err != nil {
		return err
	}
	return m.checkServices(data)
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
			active = append(active, row.Service)
		default:
			return nil, errors.New("cannot confirm stable Compose service state, inspect the project before recovery")
		}
	}
	slices.Sort(active)
	return slices.Compact(active), nil
}

func (m model) checkServices(data []byte) error {
	rows, err := parseServiceStates(data)
	if err != nil {
		return err
	}
	running, ready := map[string]int{}, map[string]int{}
	for _, row := range rows {
		if row.State != "running" || row.oneOff() {
			continue
		}
		running[row.Service]++
		if row.Health == "healthy" || row.Health == "" && m.Services[row.Service]["healthcheck"] == nil {
			ready[row.Service]++
		}
	}
	var issues []string
	for _, name := range keys(m.Services) {
		switch name {
		case "migrate", "storage-init", "preflight":
			continue
		}
		count, ok := m.Services[name]["scale"].(int)
		if !ok {
			count = 1
		}
		if ready[name] != count || running[name] != count {
			issues = append(issues, fmt.Sprintf("%s (%d ready, %d running, %d expected)", name, ready[name], running[name], count))
		}
	}
	if len(issues) > 0 {
		return fmt.Errorf("Community services need attention: %s", strings.Join(issues, ", "))
	}
	return nil
}
