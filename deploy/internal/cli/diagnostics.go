package cli

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/adoption"
	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/spf13/cobra"
)

type diagnosticTarget interface {
	LogTail(context.Context, string, int) ([]byte, error)
	Ready(context.Context) bool
	Probe(context.Context, string) (json.RawMessage, error)
}

func (o *options) diagnostics(ctx context.Context, d *config.Deployment, cluster string) (diagnosticTarget, error) {
	if d == nil {
		return nil, errors.New("no installed release recorded")
	}
	if d.Profile == "community" {
		if cluster != "" {
			return nil, errors.New("Kubernetes target cannot apply to Community")
		}
		return compose.Installed(o.path, *d)
	}
	if cluster == "" {
		return nil, errors.New("select the deployed Kubernetes target with --cluster")
	}
	client, err := kubernetes.OpenTarget(ctx, cluster)
	if err != nil || client.Identity() != d.Project {
		return nil, errors.New("cannot verify the deployed cluster and namespace")
	}
	if adoption.Adopted(d) {
		_, err = adoption.Check(ctx, o.path, d, client)
	} else {
		record, lookup := client.Release(ctx)
		if lookup != nil || record["inventory"] != d.Digest || record["revision"] != d.Revision {
			return nil, errors.New("cluster release differs from recorded deployment")
		}
	}
	if err != nil {
		return nil, errors.New("cannot verify adopted workloads")
	}
	return client, nil
}

func serviceForRole(c *config.Config, role string) (string, error) {
	switch role {
	case "api", "gateway", "public", "scheduler", "frontend", "caddy", "postgres", "dragonfly", "clamav", "garage", "meilisearch", "livekit", "prometheus", "grafana", "loki":
		return role, nil
	case "photodna":
		if c.Scanners["photodna"].Mode == "dedicated" {
			return role, nil
		}
		role = "media"
	case "worker":
		if len(c.Workers) == 0 {
			return role, nil
		}
	}
	if service := c.WorkerService(role); service != "" {
		return service, nil
	}
	return "", errors.New("unknown or unassigned role, select an installed service or worker role")
}

// Do not try to find every kind of credential in arbitrary text. Extract only
// known event names, protocol status and timings. Never forward message text,
// task IDs, headers, URLs, tracebacks or subprocess diagnostics.
type logEntry struct {
	Time       string `json:"time"`
	Level      string `json:"level"`
	Event      string `json:"event"`
	Status     int    `json:"status,omitempty"`
	DurationMS int    `json:"duration_ms,omitempty"`
}

var taskEnd = regexp.MustCompile(`task_finished task=([a-z_]+)\.[a-z_]+ id=\S+ failed=(True|False) duration_s=([0-9]{1,6}\.[0-9]{1,6})`)
var plainLevel = regexp.MustCompile(`\[(INFO|WARNING|ERROR|CRITICAL|DEBUG) *\]`)

func logSummary(line []byte) (logEntry, bool) {
	timestamp, body, ok := bytes.Cut(line, []byte(" "))
	at, err := time.Parse(time.RFC3339Nano, string(timestamp))
	if !ok || err != nil {
		return logEntry{}, false
	}
	entry := logEntry{Time: at.UTC().Format(time.RFC3339Nano), Level: "unknown", Event: "unclassified"}
	var fields struct {
		Level    string
		Event    string
		Status   int     `json:"status_code"`
		Duration float64 `json:"duration_ms"`
	}
	if json.Unmarshal(body, &fields) == nil {
		switch fields.Event {
		case "request_completed", "request_failed", "media_processing_failed", "video_queue_poll_failed", "video_encode_failed", "task_finished", "request_rejected":
			entry.Event = fields.Event
		}
		switch strings.ToLower(fields.Level) {
		case "info", "warning", "error", "critical", "debug":
			entry.Level = strings.ToLower(fields.Level)
		}
		if fields.Status >= 100 && fields.Status <= 599 {
			entry.Status = fields.Status
		}
		if fields.Duration > 0 && fields.Duration <= 86400000 {
			entry.DurationMS = int(fields.Duration)
		}
	} else {
		if m := plainLevel.FindSubmatch(body); m != nil {
			entry.Level = strings.ToLower(string(m[1]))
		}
		if m := taskEnd.FindSubmatch(body); m != nil {
			entry.Event = "task_finished"
			if string(m[2]) == "True" {
				entry.Level = "error"
				entry.Event = "task_failed"
			}
			switch string(m[1]) {
			case "federation", "media", "safety", "email", "bots", "mentions", "messages", "search", "mobile", "voice", "accounts", "retention", "polls", "threads":
				entry.Event = string(m[1]) + "." + entry.Event
			}
			duration, _ := strconv.ParseFloat(string(m[3]), 64)
			entry.DurationMS = int(duration * 1000)
		}
	}
	return entry, true
}

func (o *options) logs() *cobra.Command {
	var cluster string
	var tail int
	cmd := &cobra.Command{Use: "logs <role>", Short: "Show sanitized recent service or worker events", Args: cobra.ExactArgs(1), RunE: func(cmd *cobra.Command, args []string) error {
		if tail < 1 || tail > 1000 {
			return errors.New("choose --tail between 1 and 1000")
		}
		d, err := config.ReadDeployment(o.path, false)
		if err != nil || d == nil {
			return errors.New("no readable deployment record, check kaedectl status")
		}
		s, err := config.SavedRevision(o.path, d.Revision)
		if err != nil || s.Config.Profile != d.Profile {
			return errors.New("cannot verify deployed configuration")
		}
		service, err := serviceForRole(s.Config, args[0])
		if err != nil {
			return err
		}
		client, err := o.diagnostics(cmd.Context(), d, cluster)
		if err != nil {
			return err
		}
		raw, err := client.LogTail(cmd.Context(), service, tail)
		if err != nil || len(raw) > 4<<20 {
			return errors.New("cannot read bounded logs, check the service and reduce --tail")
		}
		entries := make([]logEntry, 0, tail)
		for len(raw) > 0 {
			var line []byte
			line, raw, _ = bytes.Cut(raw, []byte("\n"))
			if item, ok := logSummary(line); ok {
				entries = append(entries, item)
			}
		}
		if len(entries) == 0 {
			return errors.New("no timestamped logs found for the selected role")
		}
		if o.output == "json" {
			return json.NewEncoder(cmd.OutOrStdout()).Encode(map[string]any{"service": service, "events": entries})
		}
		cmd.Printf("%s (sanitized events)\n", service)
		for _, item := range entries {
			message := item.Event
			if item.Status != 0 {
				message += fmt.Sprintf(" HTTP %d", item.Status)
			}
			if item.DurationMS != 0 {
				message += fmt.Sprintf(" %d ms", item.DurationMS)
			}
			cmd.Printf("%s %s %s\n", item.Time, item.Level, message)
		}
		return nil
	}}
	cmd.Flags().StringVar(&cluster, "cluster", "", "pinned Kubernetes target JSON")
	cmd.Flags().IntVar(&tail, "tail", 100, "recent lines per replica")
	return cmd
}
