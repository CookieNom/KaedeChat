package adoption

import (
	"encoding/json"
	"os"
	"os/exec"
	"reflect"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
)

func TestReviewDetectsVolumeAndPrivateSettingChanges(t *testing.T) {
	r := Record{Environment: []byte("UNMANAGED=a"), Baseline: kubernetes.Baseline{Bindings: map[string]string{"db": "claim/pv"}}}
	hash := func(cluster string) string {
		result, err := r.review(cluster)
		if err != nil {
			t.Fatal(err)
		}
		return result
	}
	approved := hash("a")
	if hash("a") != approved || hash("b") == approved {
		t.Fatal("review not bound to target")
	}
	r.Environment = []byte("UNMANAGED=b")
	if hash("a") == approved {
		t.Fatal("unmanaged setting changed unnoticed")
	}
	r.Environment = []byte("UNMANAGED=a")
	r.Baseline.Bindings["db"] = "new/new-pv"
	if hash("a") == approved {
		t.Fatal("claim rebound unnoticed")
	}
}

func TestSignedHandoffPreservesNonApplicationResources(t *testing.T) {
	env, err := os.ReadFile("../../.env.schema")
	if err != nil {
		t.Fatal(err)
	}
	r := Record{Environment: env, Release: map[string]string{"frontend": "front:old", "backend": "back:old"}}
	before, err := r.Items("test")
	if err != nil {
		t.Fatal(err)
	}
	r.Release["legacy_job_image"] = "back:old"
	r.Release["backend"] = "back:new"
	r.Release["frontend"] = "front:new"
	after, err := r.Items("test")
	if err != nil {
		t.Fatal(err)
	}
	seen := 0
	for i, obj := range before {
		if reflect.DeepEqual(obj, after[i]) {
			continue
		}
		if obj["kind"] != "Deployment" {
			t.Fatalf("modified %v", obj["kind"])
		}
		ctr := obj["spec"].(kubernetes.Object)["template"].(kubernetes.Object)["spec"].(kubernetes.Object)["containers"].([]kubernetes.Object)[0]
		ctr["image"] = map[string]string{"back:old": "back:new", "front:old": "front:new"}[ctr["image"].(string)]
		if !reflect.DeepEqual(obj, after[i]) {
			t.Fatalf("changed more than application image for %s", obj["metadata"].(kubernetes.Object)["name"])
		}
		seen++
	}
	if seen < 2 {
		t.Fatal("application workloads missing")
	}
}

func TestAdoptScannerLayout(t *testing.T) {
	env, err := os.ReadFile("../../.env.schema")
	if err != nil {
		t.Fatal(err)
	}
	for _, ref := range []string{"", "registry.example/clamav:123abc"} {
		r := Record{Environment: env, Release: map[string]string{"backend": "back:test", "frontend": "front:test"}}
		want := "clamav/clamav:1.5.5-debian"
		if ref != "" {
			r.Release["clamav"] = ref
			want = ref
		}
		items, err := r.Items("test")
		if err != nil {
			t.Fatal(err)
		}
		found := false
		for _, obj := range items {
			if obj["kind"] != "StatefulSet" || obj["metadata"].(kubernetes.Object)["name"] != "clamav" {
				continue
			}
			found = true
			pod := obj["spec"].(kubernetes.Object)["template"].(kubernetes.Object)["spec"].(kubernetes.Object)
			ctr := pod["containers"].([]kubernetes.Object)[0]
			if ctr["image"] != want || (pod["securityContext"] != nil) != (ref != "") || (ctr["securityContext"] != nil) != (ref != "") {
				t.Fatal("scanner deployment changed during adoption", want)
			}
		}
		if !found {
			t.Fatal("missing adopted scanner")
		}
	}
}

func TestSetupLayouts(t *testing.T) {
	// Fingerprints from each original Python renderer and its own schema fixture.
	for _, tc := range []struct{ rev, base, monitored string }{
		{"fbbde11f015e510c65fa3a3658d36e51d78f9d18", "596738e8f71a5c49832d6711649725b9b0f28f5565e03b942b96215b467c8f9a", "4e8a3879daf15f9d35f0363d8c5d68301d3ca2b535aeb6a70cb5034cc851dbb3"},
		{"74cbda8d11056d9b759502cc92162be5a1848e9d", "0b9baa5eb6873c32727ffc8f139108b02936a04756b2e4b01321b616aa00149f", "712efb1b559810be15de480d8f444979d552862833a131a905625b9e228f66e4"},
	} {
		t.Run(tc.rev[:8], func(t *testing.T) {
			rev := tc.rev
			if exec.Command("git", "cat-file", "-e", rev).Run() != nil {
				t.Skip("requires pre-branch checkout history")
			}
			layout, err := setupLayout(".", rev)
			if err != nil || layout == nil {
				t.Fatal("missing pre-branch layout", err)
			}
			env, err := exec.Command("git", "show", rev+":deploy/.env.schema").Output()
			if err != nil {
				t.Fatal(err)
			}
			r := Record{Layout: layout, Environment: env, Release: map[string]string{"frontend": "front:v2", "backend": "back:v1"}, Setup: Setup{StorageSize: "40Gi", StorageClass: "fast", Pull: "test-pull"}}
			raw, err := json.Marshal(r)
			if err != nil {
				t.Fatal(err)
			}
			var saved Record
			if err := json.Unmarshal(raw, &saved); err != nil {
				t.Fatal(err)
			}
			check := func(want string) {
				t.Helper()
				items, err := saved.Items("production")
				if err != nil {
					t.Fatal(err)
				}
				if digest, err := kubernetes.Fingerprint(items); err != nil || digest != want {
					t.Fatal("legacy resources changed", digest, err)
				}
			}
			check(tc.base)
			saved.Environment = append(saved.Environment, []byte("\nKAEDE_OBSERVABILITY_ENABLED=true\nGRAFANA_ADMIN_PASSWORD=fixture-only-0123456789\n")...)
			check(tc.monitored)
			saved.Layout.Prometheus = "untrusted"
			if _, err := saved.Items("production"); err == nil {
				t.Fatal("modified scrape targets accepted")
			}
			saved.Layout.Prometheus = ""
			check(tc.monitored)
			saved.Layout.Alerts += "extra"
			if _, err := saved.Items("production"); err == nil {
				t.Fatal("modified legacy template accepted")
			}
		})
	}
}
