package compose

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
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
	op, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	data, err := p.Command(op, "ps", "--all", "--format", "json").Output()
	if err != nil {
		return errors.New("could not inspect Community services with docker compose ps")
	}
	return m.checkServices(data)
}

func (m model) checkServices(data []byte) error {
	// Compose v2 releases use either a JSON array or a stream of objects.
	data = bytes.TrimSpace(data)
	var rows []serviceState
	invalid := errors.New("unexpected docker compose ps response")
	if bytes.HasPrefix(data, []byte("[")) {
		if json.Unmarshal(data, &rows) != nil {
			return invalid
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
				return invalid
			}
			rows = append(rows, row)
		}
	}
	running, ready := map[string]int{}, map[string]int{}
	for _, row := range rows {
		if row.State != "running" || strings.Contains(","+strings.ToLower(row.Labels)+",", ",com.docker.compose.oneoff=true,") {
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
