package cli

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"path/filepath"
	"strings"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func TestStorageIssues(t *testing.T) {
	const healthy = `{"replicas":{"affected_guilds":[]},"remote_media":{"over_limit":false},"capacity":{"enabled":true,"provider_capacity":"unknown","resources":{"postgres":{"state":"normal"},"wal":{"state":"normal"}}}}`
	const scratch = `{"worker_scratch":[{"state":"normal"},{"state":"low"}]}`
	if issues := storageIssues([]byte(healthy), nil); len(issues) != 0 {
		t.Fatal("unmeasured provider space is expected", issues)
	}
	disabled := strings.ReplaceAll(strings.Replace(healthy, "true", "false", 1), "normal", "unknown")
	if issues := storageIssues([]byte(disabled), []byte(scratch)); len(issues) != 0 {
		t.Fatal("disabled reporters triggered a warning", issues)
	}
	over := strings.Replace(disabled, "false", "true", 1)
	if issues := storageIssues([]byte(over), nil); len(issues) != 1 || !strings.Contains(issues[0], "reservations") {
		t.Fatal("missing remote cache warning with reporters disabled", issues)
	}
	low := strings.Replace(healthy, `"state":"normal"`, `"state":"low","free_bytes":314572800,"total_bytes":3145728000`, 1)
	warning := strings.Join(storageIssues([]byte(low), nil), " ")
	if !strings.Contains(warning, "300 MiB free (10.0%)") || !strings.Contains(warning, "History imports") || strings.Contains(warning, "replica growth") {
		t.Fatal("low space should only pause imports", warning)
	}
	stale := strings.Join(storageIssues([]byte(strings.Replace(low, "low", "stale", 1)), nil), " ")
	if strings.Contains(stale, "MiB free") || !strings.Contains(stale, "replica growth") {
		t.Fatal("stale readings must not appear current", stale)
	}
	full := strings.Replace(healthy, "unknown", "quota_exceeded", 1)
	full = strings.Replace(full, "normal", "critical", 1)
	issues := strings.Join(storageIssues([]byte(full), []byte(scratch)), " ")
	for _, want := range []string{"PostgreSQL", "replica growth", "provider quota", "Worker scratch", "video"} {
		if !strings.Contains(issues, want) {
			t.Fatal("missing recovery advice", want, issues)
		}
	}
}

func TestStorageIssuesAfterRolledBackAdmission(t *testing.T) {
	const usage = `{"capacity":{"enabled":false},"replicas":{"affected_guilds":[{"paused":true,"blocked_by":null,"last_rejection":{"scope":"introducer","resource":"third_party_instances","used":15,"limit":10}}]}}`
	advice := strings.Join(storageIssues([]byte(usage), nil), " ")
	for _, want := range []string{"Usage at last rejection 15, limit 10", "KAEDE_FEDERATION_THIRD_PARTY_INSTANCES_PER_INTRODUCER", "retries", "local members"} {
		if !strings.Contains(advice, want) {
			t.Fatal("missing recovery guidance", want, advice)
		}
	}
	const multiple = `{"replicas":{"affected_guilds":[
		{"paused":true,"blocked_by":{"scope":"origin","resource":"rows"},"last_rejection":{"scope":"physical","resource":"replica_writes"}},
		{"paused":false,"blocked_by":{"scope":"origin","resource":"rows"}},
		{"paused":true,"last_rejection":{"scope":"PRIVATE","resource":"bytes"}}
	]}}`
	advice = strings.Join(storageIssues([]byte(multiple), nil), " ")
	if strings.Count(advice, "KAEDE_FEDERATION_REPLICA_MAX_ROWS_PER_ORIGIN") != 1 ||
		!strings.Contains(advice, "PostgreSQL data and WAL") || strings.Contains(advice, "PRIVATE") {
		t.Fatal("expected deduplicated, locally generated advice", advice)
	}
}

func TestLogRoleSelection(t *testing.T) {
	cfg := &config.Config{}
	if got, err := serviceForRole(cfg, "federation"); err != nil || got != "worker" {
		t.Fatal("legacy role not routed")
	}
	cfg.Workers = map[string]config.Pool{
		"heavy": {Roles: []string{"video", "image"}},
		"light": {Roles: []string{"media", "chat"}},
	}
	for role, want := range map[string]string{"video": "worker-heavy", "chat": "worker-light", "api": "api", "photodna": "worker-light"} {
		if got, err := serviceForRole(cfg, role); err != nil || got != want {
			t.Errorf("role %s selected %s, expected %s", role, got, want)
		}
	}
	for _, role := range []string{"--all", "../docker", "voice", "worker"} {
		if _, err := serviceForRole(cfg, role); err == nil {
			t.Errorf("invalid or unassigned role %s accepted", role)
		}
	}
}

func TestSummaryDoesNotRelayLogFields(t *testing.T) {
	const stamp = "2026-12-23T01:02:03.456Z "
	for _, test := range []struct {
		body, event string
		status, ms  int
	}{
		{`{"event":"request_completed","level":"info","status_code":403,"duration_ms":32.8,"url":"https://media.example/x?sig=PRIVATE","headers":"Bearer PRIVATE"}`, "request_completed", 403, 32},
		{`[INFO ][worker-0] task_finished task=media.process id=PRIVATE failed=True duration_s=0.028 pid=9`, "media.task_failed", 0, 28},
		{`{"event":"PRIVATE","level":"PRIVATE","status_code":999,"duration_ms":-1}`, "unclassified", 0, 0},
		{`Traceback: PostgreSQL URL contains PRIVATE`, "unclassified", 0, 0},
	} {
		got, ok := logSummary([]byte(stamp + test.body))
		out, _ := json.Marshal(got)
		if !ok || got.Event != test.event || got.Status != test.status || got.DurationMS != test.ms || bytes.Contains(out, []byte("PRIVATE")) {
			t.Error("log entry did not preserve only operational fields")
		}
	}
	if _, ok := logSummary([]byte("PRIVATE")); ok {
		t.Error("accepted arbitrary output without a timestamp")
	}
}

type supportFixture struct{}

func (supportFixture) Ready(context.Context) bool { return true }
func (supportFixture) LogTail(context.Context, string, int) ([]byte, error) {
	panic("support bundle requested raw logs")
}
func (supportFixture) Probe(_ context.Context, name string) (json.RawMessage, error) {
	switch name {
	case "worker-status":
		return json.RawMessage(`{"ready":false,"error":"PRIVATE","streams":{"PRIVATE":[]}}`), errors.New("PRIVATE")
	case "search-status":
		return json.RawMessage(`{"ready":false,"status":"PRIVATE"}`), errors.New("PRIVATE")
	case "scanner-status":
		return json.RawMessage(`{"ready":true,"signatures":"PRIVATE"}`), nil
	case "replica-usage":
		return json.RawMessage(`{"replicas":{"rows":12,"bytes":4096,"affected_guilds":[{"domain":"PRIVATE"}]},"remote_media":{"cached_bytes":512,"url":"https://private.example/blob?signature=PRIVATE"}}`), nil
	}
	panic("unsupported probe")
}

func TestSupportBundleAllowlist(t *testing.T) {
	report := supportHealth(context.Background(), supportFixture{}, true)
	if report.Search == nil || *report.Search || supportHealth(context.Background(), supportFixture{}, false).Search != nil {
		t.Fatal("search health must distinguish disabled from unhealthy")
	}
	data, err := json.Marshal(report)
	if err != nil || bytes.Contains(data, []byte("PRIVATE")) || report.Fresh != nil || report.Workers == nil || *report.Workers || report.Paused == nil || *report.Paused != 1 || report.CacheBytes == nil || *report.CacheBytes != 512 {
		t.Fatal("untrusted health data must be reduced to counts and booleans")
	}
}

func TestSupportBundleOffline(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "kaede.yaml")
	var output bytes.Buffer
	run := func(args ...string) int {
		output.Reset()
		return Run(append([]string{"--config", path, "--output", "json"}, args...), &output, &output)
	}
	if run("init", "--yes", "--domain", "private.example") != 0 {
		t.Fatal("could not initialize fixture")
	}
	s, err := config.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	if run("support-bundle") != 0 || !json.Valid(output.Bytes()) || strings.Contains(output.String(), "private.example") || strings.Contains(output.String(), dir) || !strings.Contains(output.String(), `"deployed":false`) {
		t.Fatal("unsafe or incomplete support summary")
	}
	for _, secret := range s.Secrets {
		if len(secret) > 8 && strings.Contains(output.String(), string(secret)) {
			t.Fatal("credential in summary")
		}
	}
	if run("support-bundle", "--live") == 0 || run("logs", "video") == 0 {
		t.Fatal("attempted to contact an unrecorded deployment")
	}
}

func TestReplicaPreview(t *testing.T) {
	draft := &config.Config{Settings: map[string]string{
		"KAEDE_FEDERATION_REPLICA_MAX_BYTES_PER_GUILD": "1073741824",
		"KAEDE_FEDERATION_REPLICA_MAX_ROWS_PER_GUILD":  "10000",
		"KAEDE_FEDERATION_REPLICA_MAX_ROWS_PER_ORIGIN": "20000",
		"KAEDE_FEDERATION_REPLICA_MAX_ROWS_TOTAL":      "30000",
		"KAEDE_MEDIA_REMOTE_CACHE_BYTES":               "4096",
	}}
	args, err := draft.ReplicaPreviewArgs()
	if err != nil || strings.Join(args, " ") != "replica-usage --draft-limits --guild-bytes 1073741824 --guild-rows 10000 --origin-rows 20000 --total-rows 30000 --remote-media-bytes 4096" {
		t.Fatal(args, err)
	}
	if !strings.Contains(replicaPreview([]byte(`{"replicas":{"affected_guilds":[]}}`)), "did not return") {
		t.Fatal("accepted old report as zero impact")
	}
	got := replicaPreview([]byte(`{"remote_media":{"over_limit":true},"replicas":{"eligible_messages":501,"eligible_staged":1,"affected_guilds":[{"name":"Guild\u001b[31m","guild_id":"42","domain":"example.test","eligible_messages":501,"eligible_staged":1}]}}`))
	if strings.Contains(got, "\x1b") || !strings.Contains(got, "42@example.test") || !strings.Contains(got, "501 cached") || !strings.Contains(got, "Remote media exceeds") {
		t.Fatal(got)
	}
}
