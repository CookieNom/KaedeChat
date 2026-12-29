package platform

import (
	"bytes"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"os"
	"os/exec"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy"
)

// Exercise the rendered HA database, independent of the external WAL store.
// The driver creates its own k3d cluster and never uses the current context.
func TestDisposableNodeFailover(t *testing.T) {
	if os.Getenv("KAEDE_TEST_NODE_FAILOVER") != "1" {
		t.Skip("requires Docker, local CNPG images and the pinned operator manifest")
	}
	raw, err := deploy.Assets.ReadFile("server-images.json")
	if err != nil {
		t.Fatal(err)
	}
	var images map[string]string
	if err = json.Unmarshal(raw, &images); err != nil {
		t.Fatal(err)
	}
	spec := fixture()
	spec.Assessment.Request.StorageClass = "local-path"
	spec.Data.Size = "2Gi"
	spec.Data.FailureLabel = "kubernetes.io/hostname"
	var password [32]byte
	if _, err = rand.Read(password[:]); err != nil {
		t.Fatal(err)
	}
	objects, err := spec.database(map[string]string{"POSTGRES_PASSWORD": hex.EncodeToString(password[:])}, images)
	if err != nil {
		t.Fatal(err)
	}
	db := objects[1]["spec"].(object)
	delete(db, "plugins")
	db["affinity"].(object)["nodeSelector"] = object{"kaede.chat/test": "database"}
	list, err := json.Marshal(object{"apiVersion": "v1", "kind": "List", "items": objects[:2]})
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command("bash", "deploy/tests/cnpg_failover.sh")
	cmd.Dir = "../../.."
	cmd.Stdin = bytes.NewReader(list)
	cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
	if err = cmd.Run(); err != nil {
		t.Fatal(err)
	}
}
