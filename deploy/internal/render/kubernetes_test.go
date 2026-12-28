package render

import (
	"encoding/json"
	"fmt"
	"os/exec"
	"reflect"
	"testing"
)

// Generate synthetic inputs and expectations with the compatibility renderer.
// Never consult the operator environment or pass real credentials to a test.
func TestPythonParity(t *testing.T) {
	cmd := exec.Command("python3", "-B", "-c", `
from pathlib import Path
import dev,json,stack,manage,tempfile
profiles=[]
schema=stack.read_env_file(stack.ROOT/"deploy/.env.schema")
def add(options,values,expected):
    profiles.append(dict(options=options,values=values,expected=expected))
for name,values in {
    "production":schema,
    "external":schema|dict(KAEDE_MEDIA_STORAGE_BACKEND="s3",KAEDE_SEARCH_ENABLED="true",KAEDE_SEARCH_URL="https://search.example",KAEDE_VOICE_ENABLED="true",LIVEKIT_TURN_CERT_PATH="",KAEDE_MEDIA_SCAN_ENABLED="false"),
    "optional":schema|dict(KAEDE_VOICE_ENABLED="true",LIVEKIT_TURN_CERT_PATH="/etc/test.crt",LIVEKIT_TURN_KEY_PATH="/etc/test.key",KAEDE_OBSERVABILITY_ENABLED="true",GRAFANA_ADMIN_PASSWORD="test",KAEDE_SEARCH_ENABLED="true",KAEDE_SEARCH_MASTER_KEY="test",KAEDE_PHOTODNA_ENABLED="true",PHOTODNA_EDGEHASHGENERATOR="/test",KAEDE_VENDOR_DIR="/test/vendor",KAEDE_GATEWAY_WORKERS="7",KAEDE_LEGAL_INSTANCE_NAME="🍁 & café",KAEDE_AFFILIATE_CREDENTIALS=json.dumps({"uk":{"provider":"awin","publisher_id":"123","access_token":"private"},"eu":{"channel_id":"é🍁","password":""}})),
}.items():
    cfg=dict(namespace=name,image_pull_secret="test-pull",storage_size="40Gi",storage_class="fast")
    opts=dict(Namespace=name,Backend="back:v1",Frontend="front:v2",ImagePullSecret="test-pull",StorageSize="40Gi",StorageClass="fast",EdgePort=int(values["KAEDE_CADDY_HOST_PORT"]),APIPort=int(values["KAEDE_API_HOST_PORT"]))
    add(opts,values,manage.deployment(cfg,values,("back:v1","front:v2")))
with tempfile.TemporaryDirectory() as tmp:
    missing=Path(tmp)/"absent"
    for pair in (False,True):
        for reload in (True,False):
            items=dev.manifests(dev.instances(pair,missing),reload=reload)
            for name,values in dev.instances(pair,missing).items():
                selected=[o for o in items if o["metadata"].get("namespace",o["metadata"]["name"])==name]
                expected=dict(apiVersion="v1",kind="List",items=selected)
                add(dict(Namespace=name,Development=True,K3D=True,DisableReload=not reload),values,expected)
print(json.dumps(profiles))
`)
	cmd.Dir = "../../kubernetes"
	data, err := cmd.Output()
	if err != nil {
		if e, ok := err.(*exec.ExitError); ok {
			t.Log(string(e.Stderr))
		}
		t.Fatal(err)
	}
	var fixtures []struct {
		Options  Options
		Values   settings
		Expected struct {
			APIVersion, Kind string
			Items            []object
		}
	}
	if err = json.Unmarshal(data, &fixtures); err != nil {
		t.Fatal(err)
	}
	if len(fixtures) != 9 {
		t.Fatal("missing parity fixture")
	}
	for _, f := range fixtures {
		t.Run(fmt.Sprintf("%s/reload=%t", f.Options.Namespace, !f.Options.DisableReload), func(t *testing.T) {
			list, err := Kubernetes(f.Values, f.Options)
			if err != nil {
				t.Fatal(err)
			}
			if list["apiVersion"] != f.Expected.APIVersion || list["kind"] != f.Expected.Kind {
				t.Fatal("unexpected resource list")
			}
			items := list["items"].([]object)
			if len(items) != len(f.Expected.Items) {
				t.Fatalf("got %d objects, expected %d", len(items), len(f.Expected.Items))
			}
			for i, item := range items {
				raw, err := json.Marshal(item)
				if err != nil {
					t.Fatal(err)
				}
				var got object
				if err = json.Unmarshal(raw, &got); err != nil {
					t.Fatal(err)
				}
				want := f.Expected.Items[i]
				if !reflect.DeepEqual(got, want) {
					t.Errorf("%s %v differs at %s", want["kind"], want["metadata"].(object)["name"], difference(got, want))
				}
			}
		})
	}
}

// Return only the first mismatched path. Values can contain credentials.
func difference(got, want any) string {
	switch v := want.(type) {
	case object:
		m, _ := got.(object)
		for k, b := range v {
			if a, ok := m[k]; !ok || !reflect.DeepEqual(a, b) {
				return "." + k + difference(a, b)
			}
		}
	case []any:
		a, _ := got.([]any)
		for i, b := range v {
			if i >= len(a) {
				return fmt.Sprintf("[%d]", i)
			}
			if !reflect.DeepEqual(a[i], b) {
				return fmt.Sprintf("[%d]", i) + difference(a[i], b)
			}
		}
	}
	return ""
}
