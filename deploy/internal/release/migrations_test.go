package release

import (
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	deploy "github.com/CookieNom/KaedeChat/deploy"
)

func TestReviewedServiceRebuild(t *testing.T) {
	data, err := deploy.Assets.ReadFile("server-images.json")
	var pins map[string]string
	if err != nil || json.Unmarshal(data, &pins) != nil {
		t.Fatal("missing upstream catalog")
	}
	for _, role := range []string{"livekit", "prometheus"} {
		source := Manifest{Digest: hash([]byte("prior")), Version: "1.0.0", QueueProtocol: 1, Images: map[string]string{role: pins[role]}}
		prefix := "ghcr.io/cookienom/kaedechat/" + role + "@sha256:"
		target := Manifest{Version: "1.0.1", QueueProtocol: 1, Images: map[string]string{role: prefix + hash([]byte("patched"))}}
		if MaintenanceTransition(&source, &target, false) == nil {
			t.Fatal("missing approval", role)
		}
		target.MaintenancePaths = map[string]MigrationPath{source.Digest: {Revisions: []string{}}}
		for _, from := range []string{pins[role], prefix + hash([]byte("previous"))} {
			source.Images[role] = from
			if err := MaintenanceTransition(&source, &target, false); err != nil {
				t.Fatal(role, err)
			}
		}
		other := "registry.invalid/other@sha256:" + hash([]byte("unknown"))
		source.Images[role] = other
		if MaintenanceTransition(&source, &target, false) == nil {
			t.Fatal("unrecognized source", role)
		}
		source.Images[role], target.Images[role] = pins[role], other
		if MaintenanceTransition(&source, &target, false) == nil {
			t.Fatal("unrecognized replacement", role)
		}
		target.Images[role] = prefix + hash([]byte("patched"))
		path := filepath.Join(t.TempDir(), "mirrors.json")
		if err := os.WriteFile(path, []byte(`{"`+role+`":"mirror.invalid/service"}`), 0600); err != nil {
			t.Fatal(err)
		}
		if err := Remap(path, &source, &target); err != nil {
			t.Fatal(err)
		}
		if err := MaintenanceTransition(&source, &target, false); err != nil {
			t.Fatal("mirrored rebuild", role, err)
		}
		target.Images[role] = "mirror.invalid/service@sha256:" + hash([]byte("substituted"))
		if MaintenanceTransition(&source, &target, false) == nil {
			t.Fatal("changed mirror digest", role)
		}
	}
}

func TestOnlinePlanBoundary(t *testing.T) {
	baseline := []byte("installed")
	p := MigrationPath{hash(baseline), hash([]byte("next")), []string{"b", "c"}}
	valid := `{"version":1,"mode":"online","reason":"","baseline_sha256":"` + p.Baseline + `","target_sha256":"` + p.Target + `","revisions":["b","c"]}`
	if err := p.CheckOnline(baseline, []byte(valid)); err != nil {
		t.Fatal(err)
	}
	m := Manifest{MigrationSHA256: p.Target, Paths: []MigrationPath{p}}
	command, err := m.MigrationCommand(baseline)
	if err != nil || strings.Join(command, " ") != "alembic -x online=true -x approved=b,c upgrade head" {
		t.Fatal("unbounded online migration")
	}
	if _, err = m.MigrationCommand([]byte("different")); err == nil {
		t.Fatal("approved wrong baseline")
	}
	for _, bad := range []string{"", valid + valid, strings.Replace(valid, "online", "maintenance", 1), strings.Replace(valid, `"b","c"`, `"c","b"`, 1), strings.Replace(valid, "1,", "2,", 1), strings.Replace(valid, p.Target, p.Baseline, 1), strings.Replace(valid, "{", `{"mode":"maintenance",`, 1), strings.Replace(valid, `"reason":"",`, "", 1)} {
		if p.CheckOnline(baseline, []byte(bad)) == nil {
			t.Fatal("accepted incompatible output")
		}
	}
	if p.CheckOnline([]byte("other"), []byte(valid)) == nil {
		t.Fatal("accepted wrong baseline")
	}
}

func TestBackendMigrationPlan(t *testing.T) {
	cmd := exec.Command("python3", "-B", "-c", `
from app.core.migration_safety import migration_plan,manifest
import json, pathlib, tempfile
with tempfile.TemporaryDirectory() as d:
    root=pathlib.Path(d)
    (root/"versions").mkdir()
    base="revision='a'\ndown_revision=None\n"
    (root/"versions/a.py").write_text(base)
    previous=manifest({"backend/migrations/versions/a.py":base})
    new=root/"versions/b.py"
    new.write_text("revision='b'\ndown_revision='a'\ndef upgrade():\n    pass\n")
    target=manifest({"backend/migrations/versions/a.py":base,"backend/migrations/versions/b.py":new.read_text()})
    online=migration_plan(previous,root)
    new.write_text("revision='b'\ndown_revision='a'\ndef upgrade():\n    op.drop_table('t')\n")
    print(json.dumps([previous,target,online,migration_plan(previous,root)]))
`)
	cmd.Dir = "../../../backend"
	data, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("%v: %s", err, data)
	}
	var parts [4]json.RawMessage
	if err = json.Unmarshal(data, &parts); err != nil {
		t.Fatal(err)
	}
	var previous, target string
	if json.Unmarshal(parts[0], &previous) != nil || json.Unmarshal(parts[1], &target) != nil {
		t.Fatal("invalid manifests")
	}
	p := MigrationPath{hash([]byte(previous)), hash([]byte(target)), []string{"b"}}
	if err = p.CheckOnline([]byte(previous), parts[2]); err != nil {
		t.Fatalf("%v: %s", err, parts[2])
	}
	var unsafe MigrationPath
	if err = json.Unmarshal(parts[3], &unsafe); err != nil || len(unsafe.Revisions) != 1 || unsafe.Revisions[0] != "b" {
		t.Fatal("missing maintenance chain")
	}
	source := Manifest{Digest: hash([]byte("prior")), Version: "1.0.0", QueueProtocol: 1, SettingsSHA256: "old", MigrationSHA256: unsafe.Baseline, Images: map[string]string{"caddy": "old", "postgres": "stable"}}
	next := Manifest{Version: "1.0.1", QueueProtocol: 1, SettingsSHA256: "new", MigrationSHA256: unsafe.Target, Images: map[string]string{"caddy": "new", "postgres": "stable"}, MaintenancePaths: map[string]MigrationPath{source.Digest: unsafe}}
	if Transition(&source, &next, false) == nil || MaintenanceTransition(&source, &next, false) != nil || MaintenanceTransition(&next, &source, true) == nil {
		t.Fatal("incorrect transition gate")
	}
	if err = next.CheckMaintenance(&source, []byte(previous), parts[3]); err != nil {
		t.Fatal(err)
	}
	if err = next.CheckMaintenance(&source, []byte(previous), parts[2]); err == nil {
		t.Fatal("wrong target matched")
	}
	argsMaintenance, err := next.MaintenanceCommand(&source, []byte(previous))
	if err != nil || strings.Join(argsMaintenance, " ") != "alembic -x maintenance=true -x approved=b upgrade head" {
		t.Fatal(cmd, err)
	}
	next.QueueProtocol++
	if MaintenanceTransition(&source, &next, false) == nil {
		t.Fatal("changed queue protocol accepted")
	}
	next.QueueProtocol--
	next.Images["postgres"] = "new"
	if MaintenanceTransition(&source, &next, false) == nil {
		t.Fatal("changed storage image accepted")
	}
	if unsafe.CheckOnline([]byte(previous), parts[3]) == nil {
		t.Fatal("maintenance chain allowed online")
	}
	if p.CheckOnline([]byte(previous), parts[3]) == nil {
		t.Fatal("allowed destructive upgrade")
	}
}
