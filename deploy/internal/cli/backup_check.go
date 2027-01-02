package cli

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net"
	"net/http"
	"net/url"
	"regexp"
	"strings"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/adoption"
	"github.com/CookieNom/KaedeChat/deploy/internal/backup"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/spf13/cobra"
)

// Only transmit fixed descriptions and an operator-selected label. In
// particular, restart errors can contain local paths and command output.
type monitorAlert struct {
	Labels      map[string]string `json:"labels"`
	Annotations map[string]string `json:"annotations"`
	StartsAt    time.Time         `json:"startsAt"`
	EndsAt      time.Time         `json:"endsAt"`
}

var alertInstance = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,252}$`)

func (o *options) backupCheck() *cobra.Command {
	var endpoint, instance, cluster string
	var requireCopy bool
	cmd := &cobra.Command{Use: "check", Short: "Check recovery sets and managed database archives independently of API availability", Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, _ []string) error {
		if endpoint != "" && !alertInstance.MatchString(instance) {
			return errors.New("set --instance to a stable, non-secret installation label for Alertmanager")
		}
		issues := o.backupIssues(cmd.Context(), cluster, requireCopy)
		if endpoint != "" {
			if err := publishAlerts(cmd.Context(), endpoint, instance, "Backup", issues); err != nil {
				return err
			}
		}
		if len(issues) > 0 {
			return errors.New(strings.Join(issues, " "))
		}
		return o.recoveryOutput(cmd, map[string]bool{"healthy": true})
	}}
	cmd.Flags().StringVar(&endpoint, "alertmanager", "", "send active alerts and a heartbeat to this Alertmanager origin")
	cmd.Flags().StringVar(&instance, "instance", "", "public installation label for Alertmanager")
	cmd.Flags().StringVar(&cluster, "cluster", "", "pinned target JSON for managed PostgreSQL")
	cmd.Flags().BoolVar(&requireCopy, "require-copy", false, "require verification of the independent copy")
	return cmd
}

func (o *options) backupIssues(ctx context.Context, cluster string, requireCopy bool) []string {
	health := backup.Health(o.path)
	var issues []string
	switch health.State {
	case "complete":
		if requireCopy && !health.Copied {
			issues = append(issues, "No independent backup copy verified.")
		}
	case "running":
		if health.PreviousStart == nil || health.PreviousStart.After(health.Started) || time.Since(*health.PreviousStart) > 26*time.Hour || requireCopy && !health.PreviousCopied {
			issues = append(issues, "Backup in progress without a verified recent predecessor.")
		}
		if time.Since(health.Started) > 2*time.Hour {
			issues = append(issues, "Backup has run for over two hours.")
		}
	case "stale":
		issues = append(issues, "Backup record is stale or has an invalid timestamp.")
	case "interrupted":
		issues = append(issues, "Backup interrupted. Check stopped services and recovery helpers before retrying.")
	case "never":
		issues = append(issues, "No backup record found.")
	default:
		issues = append(issues, "Backup failed or the record cannot be verified.")
	}
	if len(health.RestartWarnings) > 0 {
		issues = append(issues, "Backup reported service restart problems.")
	}
	d, err := config.ReadDeployment(o.path, false)
	if err != nil || d == nil {
		return append(issues, "Cannot verify installed release.")
	}
	if d.Profile == "community" || adoption.Adopted(d) {
		if cluster != "" && d.Profile == "community" {
			return append(issues, "Unexpected cluster for Community.")
		}
		return issues
	}
	inventory, err := config.InstalledInventory(o.path, d.Digest, nil)
	if err != nil {
		return append(issues, "Cannot verify installed database inventory.")
	}
	for _, obj := range inventory {
		if obj["kind"] != "Cluster" {
			continue
		}
		op, cancel := context.WithTimeout(ctx, 45*time.Second)
		defer cancel()
		client, err := kubernetes.OpenTarget(op, cluster)
		if err != nil || client.Identity() != d.Project {
			return append(issues, "Cannot verify managed database target. Supply the installed --cluster target.")
		}
		report, err := client.DatabaseArchive(op, obj)
		if err != nil {
			return append(issues, "Cannot inspect the managed database archive.")
		}
		if !report.Healthy() {
			issues = append(issues, "Check CloudNativePG WAL archiving and scheduled base backups.")
		}
		break
	}
	return issues
}

func publishAlerts(ctx context.Context, endpoint, instance, check string, issues []string) error {
	u, err := url.Parse(endpoint)
	if err != nil || u.Hostname() == "" || u.User != nil || u.Path != "" && u.Path != "/" || u.RawQuery != "" || u.ForceQuery || u.Fragment != "" ||
		(u.Scheme != "https" && (u.Scheme != "http" || !net.ParseIP(u.Hostname()).IsLoopback())) {
		return errors.New("use an HTTPS Alertmanager origin without credentials or a loopback HTTP origin")
	}
	// With only endsAt, Alertmanager uses the expiry as the start time too.
	now := time.Now().UTC()
	alert := func(name, severity, summary string) monitorAlert {
		return monitorAlert{
			Labels:      map[string]string{"alertname": name, "instance": instance, "severity": severity},
			Annotations: map[string]string{"summary": summary},
			StartsAt:    now,
			EndsAt:      now.Add(15 * time.Minute),
		}
	}
	alerts := []monitorAlert{alert("Kaede"+check+"Watchdog", "none", "Kaede "+strings.ToLower(check)+" check is running.")}
	if len(issues) > 0 {
		alerts = append(alerts, alert("Kaede"+check+"Unhealthy", "critical", strings.Join(issues, " ")))
	}
	body, err := json.Marshal(alerts)
	if err != nil {
		return err
	}
	u.Path = "/api/v2/alerts"
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, u.String(), bytes.NewReader(body))
	if err != nil {
		return errors.New("invalid Alertmanager request")
	}
	req.Header.Set("Content-Type", "application/json")
	client := http.Client{Timeout: 10 * time.Second, Transport: &http.Transport{DisableKeepAlives: true}, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	resp, err := client.Do(req)
	if err != nil {
		return errors.New("cannot deliver alerts to Alertmanager")
	}
	defer resp.Body.Close()
	if resp.StatusCode/100 != 2 {
		return errors.New("Alertmanager rejected alerts")
	}
	return nil
}
