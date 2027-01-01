package development

import (
	"bytes"
	"encoding/json"
	"io"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func TestTiltCompatibility(t *testing.T) {
	t.Setenv("DEV_HTTP_PORT", "30233")
	missing := filepath.Join(t.TempDir(), "missing")
	for _, pair := range []bool{false, true} {
		c, err := Open("../../..", pair)
		if err != nil {
			t.Fatal(err)
		}
		py := exec.Command("python3", "-B", "-c", `
import dev,dev_checkout,json,sys,pathlib
pair=sys.argv[1]=="kaede-alpha"
print(json.dumps([dev_checkout.cluster_name(pair),dev.manifests(dev.instances(pair,pathlib.Path(sys.argv[2])),reload=True)]))
`, c.Namespaces[0], missing)
		py.Dir = "../../kubernetes"
		expected, err := py.Output()
		if err != nil {
			t.Fatal(err)
		}
		list, err := c.Render(missing, true, false, nil)
		if err != nil {
			t.Fatal(err)
		}
		var want any
		if err = json.Unmarshal(expected, &want); err != nil {
			t.Fatal(err)
		}
		canonical, _ := json.Marshal(want)
		got, _ := json.Marshal([]any{c.Cluster, list["items"]})
		if !bytes.Equal(got, canonical) {
			t.Fatal("Tilt development render changed", c.Cluster)
		}
		managed, err := c.Render(missing, true, true, c.Namespaces[:1])
		if err != nil {
			t.Fatal(err)
		}
		clusters, stopped := 0, 0
		for _, obj := range managed["items"].([]object) {
			if obj["kind"] == "Cluster" {
				spec := obj["spec"].(object)
				if spec["instances"] != 1 || spec["enablePDB"] != false {
					t.Fatal("invalid development cluster")
				}
				clusters++
			}
			if obj["kind"] == "StatefulSet" && obj["metadata"].(object)["name"] == "postgres" {
				if obj["spec"].(object)["replicas"] != 0 {
					t.Fatal("legacy writer active")
				}
				stopped++
			}
		}
		if stopped != 1 || clusters != len(c.Namespaces) {
			t.Fatal("unexpected database count")
		}
	}
}

func TestMigrationRequiresVerifiedCopy(t *testing.T) {
	for _, mismatch := range []bool{false, true} {
		marked, created := false, false
		k := kube(func(in io.Reader, out io.Writer, args ...string) error {
			cmd := strings.Join(args, " ")
			body := ""
			if in != nil {
				b, _ := io.ReadAll(in)
				body = string(b)
			}
			switch {
			case strings.Contains(cmd, "get statefulset"):
				io.WriteString(out, "old")
			case strings.Contains(cmd, "get cluster.") && created:
				io.WriteString(out, "new")
			case strings.Contains(cmd, "pg_dump"):
				io.WriteString(out, "synthetic")
			case strings.Contains(cmd, "pg_restore"):
				if body != "synthetic" {
					t.Fatal("dump was not passed to restore")
				}
			case body == idleSQL:
				io.WriteString(out, "0")
			case body == inventorySQL:
				io.WriteString(out, "public.alembic_version|1\nrevision")
				if mismatch && strings.Contains(cmd, "kaede-pg-1") {
					io.WriteString(out, "changed")
				}
			case strings.Contains(cmd, "create -f"):
				created = true
			case strings.Contains(cmd, "create configmap"):
				marked = strings.Contains(cmd, "identity=old/new")
			}
			return nil
		})
		err := k.migrate("kaede-dev", "old", []object{{"kind": "Cluster"}})
		if marked == mismatch || (err != nil) != mismatch {
			t.Fatal("unverified migration state", err)
		}
	}
}

func TestAcceptancePinsDataServices(t *testing.T) {
	fixture, err := values("../../.env.schema")
	if err != nil {
		t.Fatal(err)
	}
	const backend = "kaede-backend:test-build"
	const scanner = "kaede-clamav:test-build"
	request, err := json.Marshal(object{"namespace": "kaede-validation", "backend": backend, "clamav": scanner, "values": fixture})
	if err != nil {
		t.Fatal(err)
	}
	list, err := Acceptance(bytes.NewReader(request))
	if err != nil {
		t.Fatal(err)
	}
	pins, err := vendorImages()
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]string{"api": backend, "clamav": scanner}
	for _, name := range []string{"postgres", "dragonfly", "garage"} {
		if !strings.Contains(pins[name], "@sha256:") {
			t.Fatal("missing image digest", name)
		}
		want[name] = pins[name]
	}
	for _, item := range list["items"].([]object) {
		if item["kind"] != "Deployment" && item["kind"] != "StatefulSet" {
			continue
		}
		name := item["metadata"].(object)["name"].(string)
		if ref, ok := want[name]; ok {
			pod := item["spec"].(object)["template"].(object)["spec"].(object)
			image := pod["containers"].([]object)[0]["image"].(string)
			if image != ref {
				t.Errorf("unexpected %s image %s", name, image)
			}
			delete(want, name)
		}
	}
	if len(want) > 0 {
		t.Fatal("missing acceptance workloads", want)
	}
}
