package cli

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/backup"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func TestBackupRejectsEmptyOffsiteFlags(t *testing.T) {
	path := filepath.Join(t.TempDir(), "kaede.yaml")
	for _, tc := range []struct{ command, flag string }{
		{"create", "offsite-dir"}, {"schedule", "offsite-dir"},
		{"create", "receipt-key"}, {"create", "offsite-id"},
	} {
		args := []string{"--config", path, "--output", "json", "backup", tc.command, "--maintenance", "--yes", "--" + tc.flag + "="}
		if tc.flag != "offsite-dir" {
			args = append(args, "--offsite-dir", t.TempDir())
		}
		var out bytes.Buffer
		if Run(args, &out, &out) != 2 || !json.Valid(out.Bytes()) || !strings.Contains(out.String(), "--"+tc.flag) {
			t.Fatalf("%s with empty %s: %s", tc.command, tc.flag, out.String())
		}
	}
}

func TestBackupCheckDelivery(t *testing.T) {
	root := t.TempDir()
	path := filepath.Join(root, "kaede.yaml")
	state := filepath.Join(root, ".kaede", "state")
	if err := os.MkdirAll(state, 0700); err != nil {
		t.Fatal(err)
	}
	if err := (config.Deployment{Profile: "community", Version: "local", Revision: strings.Repeat("a", 32)}).Record(path); err != nil {
		t.Fatal(err)
	}
	payloads := make(chan []monitorAlert, 1)
	receiver := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" || r.URL.Path != "/api/v2/alerts" {
			t.Error("incorrect Alertmanager request")
		}
		var alerts []monitorAlert
		if err := json.NewDecoder(r.Body).Decode(&alerts); err != nil {
			t.Error(err)
		}
		payloads <- alerts
	}))
	defer receiver.Close()
	now := time.Now().UTC().Add(-time.Minute)
	complete := backup.Status{State: "complete", Started: now.Add(-time.Hour), Completed: &now, SHA256: strings.Repeat("a", 64), Copied: true}
	for _, tc := range []struct {
		name    string
		change  func(*backup.Status)
		healthy bool
	}{
		{"recent", func(*backup.Status) {}, true},
		{"complete with outage", func(s *backup.Status) { s.RestartWarnings = []string{"sensitive-value"} }, false},
		{"stale", func(s *backup.Status) { s.Started = now.Add(-27 * time.Hour) }, false},
		{"invalid timestamp", func(s *backup.Status) { future := now.Add(time.Hour); s.Completed = &future }, false},
		{"invalid checksum", func(s *backup.Status) { s.SHA256 = "invalid" }, false},
		{"not copied", func(s *backup.Status) { s.Copied = false }, false},
		{"failed", func(s *backup.Status) { s.State = "failed"; s.RestartWarnings = []string{"sensitive-value"} }, false},
		{"retry", func(s *backup.Status) { s.State = "running" }, false},
		{"normal run", func(s *backup.Status) {
			prev := now.Add(-24 * time.Hour)
			s.State = "running"
			s.PreviousStart = &prev
			s.PreviousCopied = true
		}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := complete
			tc.change(&s)
			data, err := json.Marshal(s)
			if err != nil {
				t.Fatal(err)
			}
			if err = os.WriteFile(filepath.Join(state, "backup.json"), data, 0600); err != nil {
				t.Fatal(err)
			}
			var output bytes.Buffer
			start := time.Now()
			code := Run([]string{"--config", path, "backup", "check", "--require-copy", "--instance", "drill", "--alertmanager", receiver.URL}, &output, &output)
			var alerts []monitorAlert
			select {
			case alerts = <-payloads:
			default:
				t.Fatal("missing alert delivery", output.String())
			}
			raw, _ := json.Marshal(alerts)
			for _, alert := range alerts {
				if alert.StartsAt.Before(start) || alert.StartsAt.After(time.Now()) || alert.EndsAt.Sub(alert.StartsAt) != 15*time.Minute {
					t.Fatalf("invalid alert lifetime: %+v", alert)
				}
			}
			if (code == 0) != tc.healthy || strings.Contains(output.String()+string(raw), "sensitive-value") || len(alerts) == 0 || alerts[0].Labels["alertname"] != "KaedeBackupWatchdog" {
				t.Fatal(code, output.String(), alerts)
			}
			if tc.healthy && len(alerts) != 1 || !tc.healthy && (len(alerts) != 2 || alerts[1].Labels["alertname"] != "KaedeBackupUnhealthy" || alerts[1].Labels["instance"] != "drill" || !alerts[1].EndsAt.After(now)) {
				t.Fatal(alerts)
			}
		})
	}
}
