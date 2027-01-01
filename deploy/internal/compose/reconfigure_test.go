//go:build unix

package compose

import (
	"context"
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func deployment(p *Project) config.Deployment {
	return config.Deployment{Project: p.Name, Revision: p.revisionID, Digest: p.Digest, Profile: "community", Version: "1.0.0"}
}

func TestInstalledValidatesCompanionFiles(t *testing.T) {
	s, opt := fixture(t)
	p, err := Prepare(s, opt)
	if err != nil {
		t.Fatal(err)
	}
	d := deployment(p)
	if _, err = Installed(opt.ConfigPath, d); err != nil {
		t.Fatal(err)
	}
	if err = os.WriteFile(filepath.Join(filepath.Dir(p.File), "dragonfly.env"), []byte("changed"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err = Installed(opt.ConfigPath, d); err == nil {
		t.Fatal("modified companion file accepted")
	}
}

func TestReconfigureRejectsUnsafeChanges(t *testing.T) {
	s, opt := fixture(t)
	old, err := Prepare(s, opt)
	if err != nil {
		t.Fatal(err)
	}
	if CheckLayout(opt.ConfigPath, deployment(old), nil, settings{"KAEDE_SEARCH_ENABLED": "true"}) == nil {
		t.Fatal("implicit bundled search accepted")
	}
	for _, tls := range []bool{false, true} {
		options := opt
		options.PublicTLS = tls
		project, err := Prepare(s, options)
		if err != nil {
			t.Fatal(err)
		}
		public, port, edgeErr := project.InstalledEdge()
		if edgeErr != nil || public != tls || (!public && port != 18081) {
			t.Fatal("incorrect captured listener", public, port, edgeErr)
		}
		err = CheckLayout(opt.ConfigPath, deployment(project), nil, settings{"KAEDE_MEDIA_MAX_ATTACHMENT_BYTES": "123456"})
		if (err != nil) != tls {
			t.Fatalf("upload limit check with public TLS %v: %v", tls, err)
		}
	}
	for _, edit := range []string{"edge", "subnets", "image", "credential"} {
		t.Run(edit, func(t *testing.T) {
			options := opt
			switch edit {
			case "edge":
				options.EdgePort = 19999
			case "subnets":
				options.SubnetPool = "10.227.16.0/20"
			case "image":
				options.Images = map[string]string{}
				for k, v := range opt.Images {
					options.Images[k] = v
				}
				options.Images["backend"] = "backend@sha256:" + strings.Repeat("b", 64)
			case "credential":
				if err := s.SetSecret("KAEDE_GATEWAY_SECRET_KEY", strings.Repeat("b", 43)+"="); err != nil {
					t.Fatal(err)
				}
				if err := s.Save(opt.ConfigPath); err != nil {
					t.Fatal(err)
				}
			}
			next, err := Plan(s, options)
			if err != nil {
				t.Fatal(err)
			}
			if _, err = next.PreviewChanges(*old); err == nil {
				t.Fatal("unsafe change accepted")
			}
		})
	}
}

func TestReconfigureRollsBackOnlyEditedServices(t *testing.T) {
	s, opt := fixture(t)
	old, err := Prepare(s, opt)
	if err != nil {
		t.Fatal(err)
	}
	before := deployment(old)
	if err = before.Record(opt.ConfigPath); err != nil {
		t.Fatal(err)
	}
	if err = s.Config.Set("settings.KAEDE_LEGAL_CONTACT_EMAIL", "ops@chat.example.org"); err != nil {
		t.Fatal(err)
	}
	if err = s.Save(opt.ConfigPath); err != nil {
		t.Fatal(err)
	}
	next, err := Prepare(s, opt)
	if err != nil {
		t.Fatal(err)
	}
	changes, err := next.PreviewChanges(*old)
	if err != nil || !slices.Equal(changes, []string{"api", "public"}) {
		t.Fatalf("unexpected changes %v %v", changes, err)
	}
	// Replace Docker completely. Fail only when the candidate would take over.
	dir := t.TempDir()
	log := filepath.Join(dir, "calls")
	fail := filepath.Join(dir, "fail")
	if err = os.WriteFile(fail, nil, 0600); err != nil {
		t.Fatal(err)
	}
	script := fmt.Sprintf(`#!/bin/sh
case "$*" in
 *"--services api") echo api ;;
 *--force-recreate*)
   echo "$*" >> "%s"
   case "$*" in *%s*) if test -f "%s"; then exit 1; fi ;; esac
 ;;
 *) echo '{}' ;;
esac
`, log, next.Digest, fail)
	if err = os.WriteFile(filepath.Join(dir, "docker"), []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir)
	apply := func() error {
		return config.WithSnapshot(opt.ConfigPath, func(*config.Snapshot) error {
			return next.Reconfigure(context.Background(), *old, deployment(next))
		})
	}
	if err = apply(); err == nil || !errors.Is(err, config.ErrRestored) {
		t.Fatal("missing rollback", err)
	}
	if current, e := config.ReadDeployment(opt.ConfigPath, false); e != nil || current == nil || *current != before {
		t.Fatal("lost previous settings", e)
	}
	if err = os.Remove(fail); err != nil {
		t.Fatal(err)
	}
	pending := deployment(next)
	pending.Phase = "settings"
	if err = pending.Record(opt.ConfigPath); err != nil {
		t.Fatal(err)
	}
	if apply() == nil {
		t.Fatal("implicit resume accepted")
	}
	wrong := pending
	wrong.Phase = "application"
	if next.Reconfigure(context.Background(), *old, wrong) == nil {
		t.Fatal("wrong phase accepted")
	}
	if err = next.Reconfigure(context.Background(), *old, pending); err != nil {
		t.Fatal(err)
	}
	current, err := config.ReadDeployment(opt.ConfigPath, false)
	if err != nil || current == nil || *current != deployment(next) {
		t.Fatal("did not record applied revision", err)
	}
	data, err := os.ReadFile(log)
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(string(data)), "\n")
	if len(lines) != 5 {
		t.Fatal("unexpected rollouts", len(lines))
	}
	for i, digest := range []string{next.Digest, old.Digest, old.Digest, next.Digest, next.Digest} {
		service := []string{"api", "api", "public", "api", "public"}[i]
		if !strings.HasSuffix(lines[i], " 300 "+service) || !strings.Contains(lines[i], digest) {
			t.Fatal("wrong revision or services", i)
		}
	}
}

func TestPreviewRotatedApplicationCredential(t *testing.T) {
	s, opt := fixture(t)
	prev, err := Prepare(s, opt)
	if err != nil {
		t.Fatal(err)
	}
	if err := s.Config.Set("settings.KAEDE_KLIPY_ENABLED", "true"); err != nil {
		t.Fatal(err)
	}
	for _, key := range []string{"first-token", "replacement-token"} {
		if err := s.SetSecret("KAEDE_KLIPY_API_KEY", key); err != nil {
			t.Fatal(err)
		}
		if err := s.Save(opt.ConfigPath); err != nil {
			t.Fatal(err)
		}
		next, err := Prepare(s, opt)
		if err != nil {
			t.Fatal(err)
		}
		changed, err := next.PreviewChanges(*prev)
		if err != nil || !slices.Equal(changed, []string{"api"}) {
			t.Fatalf("GIF rollout incorrectly scoped: %v %v", changed, err)
		}
		prev = next
	}
	if err := s.Config.Set("settings.KAEDE_MEDIA_DERIVED_BUCKET", "different-bucket"); err != nil {
		t.Fatal(err)
	}
	if err := s.Save(opt.ConfigPath); err != nil {
		t.Fatal(err)
	}
	p, err := Plan(s, opt)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = p.PreviewChanges(*prev); !errors.Is(err, config.ErrMaintenance) {
		t.Fatal("storage changes require maintenance", err)
	}
}

func TestCorrectInitialPreflight(t *testing.T) {
	s, opt := fixture(t)
	initial, err := Prepare(s, opt)
	if err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	t.Setenv("PATH", dir)
	docker := filepath.Join(dir, "docker")
	script := `#!/bin/sh
case "$*" in
  *"run --no-deps --rm -T preflight"*) exit 1 ;;
  *"status"*) echo '{}' ;;
esac
`
	write := func(body string) {
		t.Helper()
		if err := os.WriteFile(docker, []byte(body), 0700); err != nil {
			t.Fatal(err)
		}
	}
	write(script)
	ctx := context.Background()
	if err := initial.Install(ctx, opt.ConfigPath, deployment(initial)); !errors.Is(err, config.ErrPreflight) {
		t.Fatal("expected failed preflight", err)
	}
	if err := s.Config.Set("settings.KAEDE_CADDY_HOST_PORT", "19876"); err != nil {
		t.Fatal(err)
	}
	if err := s.Save(opt.ConfigPath); err != nil {
		t.Fatal(err)
	}
	next, err := Prepare(s, opt)
	if err != nil {
		t.Fatal(err)
	}
	if next.revisionID == initial.revisionID || next.Digest == initial.Digest {
		t.Fatal("expected changed settings")
	}
	target := deployment(next)
	write("#!/bin/sh\nif [ \"$1\" = volume ]; then echo data; fi\n")
	if err := next.Install(ctx, opt.ConfigPath, target); err == nil || !strings.Contains(err.Error(), "volumes") {
		t.Fatal("ignored persistent storage", err)
	}
	write("#!/bin/sh\ncase \"$*\" in *status*) echo '{}' ;; esac\n")
	if err := next.Install(ctx, opt.ConfigPath, target); err != nil {
		t.Fatal(err)
	}
	if installed, err := config.ReadDeployment(opt.ConfigPath, false); err != nil || installed == nil || *installed != target {
		t.Fatal("corrected deployment missing", err)
	}
}

func TestLaterRetryPreservesStorageCheckpoint(t *testing.T) {
	s, opt := fixture(t)
	p, err := Prepare(s, opt)
	if err != nil {
		t.Fatal(err)
	}
	d := deployment(p)
	d.Phase = "storage-init"
	if err := d.Record(opt.ConfigPath); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", t.TempDir())
	if err := p.Install(context.Background(), opt.ConfigPath, deployment(p)); !errors.Is(err, config.ErrPreflight) {
		t.Fatal(err)
	}
	if saved, err := config.ReadDeployment(opt.ConfigPath, true); err != nil || saved == nil || *saved != d {
		t.Fatal("retry rewound durable checkpoint", err)
	}
}

func TestInstallRefusesIsolatedRecovery(t *testing.T) {
	s, opt := fixture(t)
	p, err := Prepare(s, opt)
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", t.TempDir())
	for _, phase := range []string{"isolated-restore", "isolated-verified", "cutover"} {
		d := deployment(p)
		d.Phase = phase
		if err = d.Record(opt.ConfigPath); err != nil {
			t.Fatal(err)
		}
		if err = p.Install(context.Background(), opt.ConfigPath, deployment(p)); err == nil {
			t.Fatal("recovery treated as a new install")
		}
		pending, e := config.ReadDeployment(opt.ConfigPath, true)
		if e != nil || pending == nil || *pending != d {
			t.Fatal("overwrote recovery state")
		}
	}
}

func TestUnreadySource(t *testing.T) {
	t.Run("rollback", func(t *testing.T) { testUnreadySource(t, true) })
	t.Run("resume application", func(t *testing.T) { testUnreadySource(t, false) })
}
func testUnreadySource(t *testing.T, rollback bool) {
	s, opt := fixture(t)
	old, err := Prepare(s, opt)
	if err != nil {
		t.Fatal(err)
	}
	before := deployment(old)
	if err = before.Record(opt.ConfigPath); err != nil {
		t.Fatal(err)
	}
	opt.Images["backend"] = "backend@sha256:" + strings.Repeat("b", 64)
	next, err := Prepare(s, opt)
	if err != nil {
		t.Fatal(err)
	}
	after := deployment(next)
	after.Version = "0.9.0"
	if !rollback {
		after.Version = "1.1.0"
		after.Phase = "application"
		if err := after.Record(opt.ConfigPath); err != nil {
			t.Fatal(err)
		}
	}
	dir := t.TempDir()
	t.Setenv("PATH", dir)
	run := func(active, storageReady bool) error {
		script := fmt.Sprintf(`#!/bin/sh
case "$*" in
 *migration-plan*|*" migrate "*) exit 1 ;;
 *" ps "*) %t && echo api; exit 0 ;;
 *"storage-init python -c "*"CREATE_BUCKETS"*) %t ;;
 *%s*" exec "*) exit 1 ;;
 *) echo '{}' ;;
esac
`, active, storageReady, old.Digest)
		if err := os.WriteFile(filepath.Join(dir, "docker"), []byte(script), 0700); err != nil {
			t.Fatal(err)
		}
		return next.Upgrade(context.Background(), opt.ConfigPath, old, before, after, nil, nil, rollback)
	}
	if err := run(false, true); err == nil || !strings.Contains(err.Error(), "active") {
		t.Fatal("stopped API must stay stopped", err)
	}
	if !rollback {
		if err := run(true, false); err == nil || !strings.Contains(err.Error(), "media bucket") {
			t.Fatal("resumed with inaccessible media", err)
		}
		if pending, e := config.ReadDeployment(opt.ConfigPath, true); e != nil || pending == nil || *pending != after {
			t.Fatal("lost the resumable application checkpoint", e)
		}
	}
	if err := run(true, !rollback); err != nil {
		t.Fatal(err)
	}
	after.Phase = ""
	if pending, e := config.ReadDeployment(opt.ConfigPath, true); e != nil || pending != nil {
		t.Fatal("left a pending switch", e)
	}
	if d, e := config.ReadDeployment(opt.ConfigPath, false); e != nil || d == nil || *d != after {
		t.Fatal("release was not recorded", e)
	}
}

func TestApplicationSwitchPreservesInstalledAssets(t *testing.T) {
	s, opt := fixture(t)
	opt.EdgePort = 19111
	old, err := Prepare(s, opt)
	if err != nil {
		t.Fatal(err)
	}
	// Simulate a different installer template and companion file.
	dir := filepath.Dir(old.File)
	files, err := releaseFiles(dir, old.Digest)
	if err != nil {
		t.Fatal(err)
	}
	files["Caddyfile"] = append(files["Caddyfile"], []byte("\n# previous installer\n")...)
	installed := *old
	installed.Digest = filesDigest(files, false)
	installed.File = filepath.Join(filepath.Dir(dir), s.Revision+"-"+installed.Digest, "compose.yaml")
	if _, err = stageRelease(&installed, files); err != nil {
		t.Fatal(err)
	}
	prior, err := Installed(opt.ConfigPath, deployment(&installed))
	if err != nil {
		t.Fatal(err)
	}
	images := maps.Clone(opt.Images)
	images["backend"] = "backend@sha256:" + strings.Repeat("c", 64)
	images["frontend"] = "frontend@sha256:" + strings.Repeat("d", 64)
	images["clamav"] = "clamav@sha256:" + strings.Repeat("b", 64)
	if _, err := prior.StageApplication(images, opt.Images); err == nil {
		t.Fatal("accepted wrong source images")
	}
	preview, err := prior.PreviewImages(opt.Images, images, false)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = os.Stat(filepath.Dir(preview.File)); !os.IsNotExist(err) {
		t.Fatal("preview staged files")
	}
	next, err := prior.StageApplication(opt.Images, images)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(next.YAML), images["clamav"]) {
		t.Fatal("application switch kept old scanner")
	}
	if next.Digest != preview.Digest || next.Digest == prior.Digest || next.auxiliaryDigest != prior.auxiliaryDigest {
		t.Fatal("application switch lost installed configuration")
	}
	restored, err := next.StageApplication(images, opt.Images)
	if err != nil || restored.Digest != prior.Digest {
		t.Fatalf("failed round trip %v", err)
	}
	images["caddy"] = "caddy@sha256:" + strings.Repeat("e", 64)
	if _, err = prior.StageApplication(opt.Images, images); !errors.Is(err, config.ErrMaintenance) {
		t.Fatal("online edge change accepted", err)
	}
	edge, err := prior.StageMaintenance(opt.Images, images)
	if err != nil || !strings.Contains(string(edge.YAML), images["caddy"]) || edge.auxiliaryDigest != prior.auxiliaryDigest {
		t.Fatal("maintenance failed to preserve edge assets", err)
	}
	images["postgres"] = "postgres@sha256:" + strings.Repeat("c", 64)
	if _, err = prior.StageMaintenance(opt.Images, images); !errors.Is(err, config.ErrMaintenance) {
		t.Fatal("storage change accepted", err)
	}
	if _, err = prior.StageApplication(opt.Images, images); !errors.Is(err, config.ErrMaintenance) {
		t.Fatal("infrastructure switch accepted", err)
	}
}

func TestResizeCombinedWorker(t *testing.T) {
	s, opt := fixture(t)
	old, err := Prepare(s, opt)
	if err != nil {
		t.Fatal(err)
	}
	if err = s.Config.SetFields(map[string]string{"combined_worker.replicas": "2", "combined_worker.concurrency": "3"}); err != nil {
		t.Fatal(err)
	}
	if err = s.Save(opt.ConfigPath); err != nil {
		t.Fatal(err)
	}
	next, err := Plan(s, opt)
	if err != nil {
		t.Fatal(err)
	}
	changed, err := next.PreviewChanges(*old)
	if err != nil || !slices.Equal(changed, []string{"worker"}) {
		t.Fatalf("unexpected settings plan: %v %v", changed, err)
	}
	model, err := next.model()
	if err != nil {
		t.Fatal(err)
	}
	svc := model.Services["worker"]
	if svc["scale"] != 2 || !strings.Contains(fmt.Sprint(svc["command"]), "--workers 3 ") || !strings.Contains(fmt.Sprint(svc["healthcheck"]), "app.core.worker_probe 3") {
		t.Fatal("worker sizing did not reach Compose")
	}
}

func TestRepeatDeployRequiresEveryService(t *testing.T) {
	s, opt := fixture(t)
	p, err := Prepare(s, opt)
	if err != nil {
		t.Fatal(err)
	}
	d := deployment(p)
	if err = d.Record(opt.ConfigPath); err != nil {
		t.Fatal(err)
	}
	bin := t.TempDir()
	t.Setenv("PATH", bin)
	script := `#!/bin/sh
case "$*" in
 *"ps --all --format json"*)
 echo '{"Service":"api","State":"running","Health":"healthy","Command":"private-marker"}'
 echo '{"Service":"scheduler","State":"exited"}'
 echo '{"Service":"caddy","State":"running","Health":"unhealthy"}'
 echo '{"Service":"scheduler","State":"running","Labels":"com.docker.compose.oneoff=True"}'
 ;;
 *) exit 1 ;;
esac
`
	if err = os.WriteFile(filepath.Join(bin, "docker"), []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	err = p.Install(context.Background(), opt.ConfigPath, d)
	if err == nil || !strings.Contains(err.Error(), "scheduler (0 ready") || !strings.Contains(err.Error(), "caddy (0 ready") || strings.Contains(err.Error(), "private-marker") || strings.Contains(err.Error(), "migrate (") || strings.Contains(err.Error(), "api (") {
		t.Fatal("incorrect service report", err)
	}
}
func TestCommunityReplicaHealth(t *testing.T) {
	m := model{Services: map[string]object{"worker": {"scale": 2}, "api": {"healthcheck": object{}}}}
	data := []byte(`[{"Service":"worker","State":"running"},{"Service":"api","State":"running","Health":"healthy"},{"Service":"worker","State":"running"}]`)
	if _, err := m.checkServices(data, nil); err != nil {
		t.Fatal(err)
	}
	starting := []byte(strings.Replace(string(data), "healthy", "starting", 1))
	if wait, err := m.checkServices(starting, []string{"api"}); err == nil || !wait {
		t.Fatal("did not wait for API readiness")
	}
	if wait, err := m.checkServices(starting, []string{"worker"}); err != nil || wait {
		t.Fatal("unrelated API startup delayed worker recovery")
	}
	for _, bad := range []string{"", "broken", strings.Replace(string(data), "healthy", "starting", 1), strings.Replace(string(data), "running", "restarting", 1)} {
		if _, err := m.checkServices([]byte(bad), nil); err == nil {
			t.Fatal("accepted incomplete services")
		}
	}
}

func TestFailedPoolHandoverKeepsOriginalConsumers(t *testing.T) {
	s, opt := fixture(t)
	old, next := poolProjects(t, s, opt)
	before := deployment(old)
	if err := before.Record(opt.ConfigPath); err != nil {
		t.Fatal(err)
	}
	root := t.TempDir()
	// Docker sees ready containers for both layouts, but only the original
	// consumers have reported role leases. Never retire those consumers.
	script := `#!/bin/sh
case "$*" in
 *" ps --all --quiet "*) ;;
 *" ps --all --format json"*)
    for name in ` + strings.Join(append(slices.Clone(old.Services), next.newPools(old)...), " ") + `; do
        printf '{"Service":"%s","State":"running","Health":"healthy"}\n' "$name"
    done ;;
 *" worker-status") echo '{"ready":true,"destination_pools":{"bots,email,federation,maintenance,push,safety":1,"animation,chat,image,media,video":1}}' ;;
 *" stop "*|*" rm "*|*" up "*) echo "$*" >> "$HOME/calls" ;;
 *) echo '{}' ;;
esac
`
	if err := os.WriteFile(filepath.Join(root, "docker"), []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", root)
	t.Setenv("HOME", root)
	err := next.Reconfigure(context.Background(), *old, deployment(next))
	if !errors.Is(err, config.ErrRestored) || !strings.Contains(err.Error(), "consumer leases") {
		t.Fatal(err)
	}
	log, e := os.ReadFile(filepath.Join(root, "calls"))
	if e != nil {
		t.Fatal(e)
	}
	calls := string(log)
	if strings.Contains(calls, "stop --timeout 120 worker-shared") || strings.Contains(calls, "rm --force worker-shared") || strings.Contains(calls, "scheduler") || !strings.Contains(calls, "rm --force worker-files worker-messages") {
		t.Fatal("unsafe rollback", calls)
	}
	if current, e := config.ReadDeployment(opt.ConfigPath, false); e != nil || current == nil || *current != before {
		t.Fatal("failed to preserve original deployment", e)
	}
}

func TestLegacyMoveFailedSchedulerRestoresConsumers(t *testing.T) {
	s, opt := fixture(t)
	old, next := legacyProjects(t, opt, s)
	before := deployment(old)
	if err := before.Record(opt.ConfigPath); err != nil {
		t.Fatal(err)
	}
	root := t.TempDir()
	script := `#!/bin/sh
case "$*" in
 *" ps --all --quiet "*) ;;
 *" ps --all --format json"*)
 for name in ` + strings.Join(append(slices.Clone(old.Services), next.newPools(old)...), " ") + `;do
 printf '{"Service":"%s","State":"running","Health":"healthy"}\n' "$name"
 done ;;
 *" worker-status") echo '{"ready":true,"legacy_consumers":1,"scheduler_route":"legacy","recent_role_activity":false,"recent_legacy_activity":true,"streams":{"taskiq":{"entries":1,"pending":1},"taskiq:role:chat":{"entries":0,"pending":0}},"destination_pools":{"chat":1,"animation,background-removal,bots,email,federation,image,maintenance,media,push,safety,search,video,voice":1}}' ;;
 *" up "*|*" stop "*|*" rm "*) echo "$*" >> "$HOME/calls"
 case "$*" in *"` + next.File + ` up "*" scheduler") exit 1;; esac ;;
 *) echo '{}' ;;
esac
`
	t.Setenv("PATH", root)
	t.Setenv("HOME", root)
	// An old API cannot confirm a quiet period during rollback.
	older := strings.Replace(script, `"recent_role_activity":false,`, "", 1)
	if err := os.WriteFile(filepath.Join(root, "docker"), []byte(older), 0700); err != nil {
		t.Fatal(err)
	}
	if err := next.Reconfigure(context.Background(), *old, deployment(next)); !errors.Is(err, config.ErrPreflight) {
		t.Fatal("started handover without rollback support", err)
	}
	if _, err := os.Stat(filepath.Join(root, "calls")); !os.IsNotExist(err) {
		t.Fatal("changed services before verifying rollback support")
	}
	if err := os.WriteFile(filepath.Join(root, "docker"), []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	err := next.Reconfigure(context.Background(), *old, deployment(next))
	if !errors.Is(err, config.ErrRestored) || !strings.Contains(err.Error(), "startup") {
		t.Fatal(err)
	}
	log, e := os.ReadFile(filepath.Join(root, "calls"))
	if e != nil {
		t.Fatal(e)
	}
	calls := string(log)
	if strings.Contains(calls, "stop --timeout 120 worker\n") || strings.Contains(calls, "rm --force worker\n") {
		t.Fatal("retired legacy consumer", calls)
	}
	for _, part := range []string{"--no-deps worker-messages worker-others", "--file - up", "--no-deps api gateway", "stop --timeout 120 scheduler", "--no-deps scheduler", "--no-deps worker\n", "--no-deps api gateway", "--no-deps scheduler", "rm --force worker-messages worker-others"} {
		_, rest, ok := strings.Cut(calls, part)
		if !ok {
			t.Fatal("missing rollout step", part, string(log))
		}
		calls = rest
	}
}

func TestExternalS3RotationChecksBucketsBeforeRollout(t *testing.T) {
	s, opt := fixture(t)
	dir := t.TempDir()
	file := filepath.Join(dir, "keys")
	write := func(data string) {
		t.Helper()
		if err := os.WriteFile(file, []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
	}
	const pair = "KAEDE_MEDIA_S3_ACCESS_KEY=updated-access-key\nKAEDE_MEDIA_S3_SECRET_KEY=secret-credential-1+/=\n"
	write(pair)
	if _, _, err := s.PrepareSecret("media-s3", file, true); err == nil {
		t.Fatal("allowed changing bundled Garage")
	}
	if err := s.Config.SetFields(settings{"settings.KAEDE_MEDIA_STORAGE_BACKEND": "s3", "settings.KAEDE_MEDIA_S3_ENDPOINT": "https://objects.example.org", "settings.KAEDE_MEDIA_PUBLIC_BASE_URL": "https://media.example.org"}); err != nil {
		t.Fatal(err)
	}
	const token = "KAEDE_MEDIA_S3_SESSION_TOKEN"
	if err := s.SetSecret(token, "old-session-token"); err != nil {
		t.Fatal(err)
	}
	if err := s.Save(opt.ConfigPath); err != nil {
		t.Fatal(err)
	}
	old, err := Prepare(s, opt)
	if err != nil {
		t.Fatal(err)
	}
	before := deployment(old)
	if err = before.Record(opt.ConfigPath); err != nil {
		t.Fatal(err)
	}
	for _, bad := range []string{"KAEDE_MEDIA_S3_ACCESS_KEY=updated-access-key", pair + "UNKNOWN=x", pair + pair, pair + token + "=short"} {
		write(bad)
		if _, _, err = s.PrepareSecret("media-s3", file, true); err == nil {
			t.Fatal("invalid S3 replacement accepted")
		}
	}
	write(pair)
	draft, _, err := s.PrepareSecret("media-s3", file, true)
	if err != nil {
		t.Fatal(err)
	}
	if draft.Config.Credentials[token] != "" || s.Config.Credentials[token] == "" {
		t.Fatal("stale token or original revision changed")
	}
	if err = draft.Save(opt.ConfigPath); err != nil {
		t.Fatal(err)
	}
	next, err := Prepare(draft, opt)
	if err != nil {
		t.Fatal(err)
	}
	changes, err := next.PreviewChanges(*old)
	if err != nil {
		t.Fatal(err)
	}
	for _, role := range []string{"storage-init", "api", "worker", "public"} {
		if !slices.Contains(changes, role) {
			t.Fatalf("%s omitted from rotation: %v", role, changes)
		}
	}
	marker := filepath.Join(dir, "probed")
	script := fmt.Sprintf(`#!/bin/sh
case "$*" in
  *"storage-init python -c "*"CREATE_BUCKETS"*) echo checked > %q; exit 1;;
  *" up "*) echo restarted > %q;;
esac
`, marker, marker)
	if err = os.WriteFile(filepath.Join(dir, "docker"), []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir)
	err = next.Reconfigure(context.Background(), *old, deployment(next))
	if !errors.Is(err, config.ErrPreflight) {
		t.Fatal("bad credentials did not fail preflight", err)
	}
	if data, e := os.ReadFile(marker); e != nil || string(data) != "checked\n" {
		t.Fatal("unexpected storage probe order", e)
	}
	if d, e := config.ReadDeployment(opt.ConfigPath, false); e != nil || d == nil || *d != before {
		t.Fatal("changed installed record")
	}
	if d, e := config.ReadDeployment(opt.ConfigPath, true); e != nil || d != nil {
		t.Fatal("left a pending rollout")
	}
}
