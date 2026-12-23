package adoption

import (
	"os"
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
