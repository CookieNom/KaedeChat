package cli

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
	"github.com/spf13/cobra"
)

func TestSignedSwitchAccessReview(t *testing.T) {
	var items []kubernetes.Object
	if err := json.Unmarshal([]byte(`[
 {"kind":"Secret","metadata":{"name":"relay"},"data":{"provider":"private-value"}},
 {"kind":"Deployment","metadata":{"name":"worker"},"spec":{"template":{"spec":{
 "volumes":[{"name":"mount","secret":{"secretName":"relay"}}],
 "containers":[{"name":"worker","image":"next","volumeMounts":[{"name":"mount"}],"env":[{"name":"KEY","value":"private-value"}]},{"name":"reporter","image":"sidecar"}]
 }}}}]`), &items); err != nil {
		t.Fatal(err)
	}
	after := clusterRoles(items)
	if len(after) != 2 || len(after["Deployment/worker/reporter"].Credentials) != 0 {
		t.Fatal(after)
	}
	before := roleSet{"Deployment/worker/worker": {Image: "old"}}
	old := release.Manifest{Version: "1.0.0", Digest: "installed"}
	next := release.Manifest{Version: "1.1.0", MaintenancePaths: map[string]release.MigrationPath{"installed": {Revisions: []string{"revision"}}}}
	var output bytes.Buffer
	cmd := &cobra.Command{}
	cmd.SetOut(&output)
	if err := (&options{}).previewSwitch(cmd, &old, &next, false, true, before, after); err != nil {
		t.Fatal(err)
	}
	for _, part := range []string{"added", "credential access changed", "relay/provider", "revision", "offline", "stop writers"} {
		if !strings.Contains(output.String(), part) {
			t.Fatal(part, output.String())
		}
	}
	if strings.Contains(output.String(), "private-value") {
		t.Fatal("leaked data")
	}
	services := composeRoles([]byte("services:\n  worker:\n    image: worker\n    secrets: [relay]\n    environment: [TOKEN=private-value]\n"))
	if roles := services["worker"]; len(roles.Credentials) != 1 || roles.Credentials[0] != "relay" {
		t.Fatal(services)
	}
}
