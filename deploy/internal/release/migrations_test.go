package release

import (
	"encoding/json"
	"os/exec"
	"strings"
	"testing"
)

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
	if p.CheckOnline([]byte(previous), parts[3]) == nil {
		t.Fatal("allowed destructive upgrade")
	}
}
