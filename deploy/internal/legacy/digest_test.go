package legacy

import (
	"bytes"
	"encoding/json"
	"os/exec"
	"testing"
)

func TestPythonReleaseDigests(t *testing.T) {
	cmd := exec.Command("python3", "-B", "-c", `
import dev, json, stack, tempfile
from pathlib import Path
def emit(name, value):
    print(json.dumps([name, stack.digest(value), value]))
emit("escaping", {"é": ['a,:"\\', '🍁', '<>&', 2**55+1, chr(127)]})
with tempfile.TemporaryDirectory() as tmp:
    profiles = {"production": stack.read_env_file(stack.ROOT / "deploy/.env.schema")}
    profiles.update(dev.instances(False, Path(tmp) / "absent"))
    profiles.update(dev.instances(True))
    for name, values in profiles.items():
        emit(name + "-settings", values)
        emit(name, stack.render(values, name, development=name != "production"))
`)
	cmd.Dir = "../../kubernetes"
	var data bytes.Buffer
	cmd.Stdout = &data
	if err := cmd.Run(); err != nil {
		t.Fatal(err)
	}
	dec := json.NewDecoder(&data)
	dec.UseNumber()
	for range 9 {
		var fixture [3]any
		if err := dec.Decode(&fixture); err != nil {
			t.Fatal(err)
		}
		got, err := Digest(fixture[2])
		if err != nil || got != fixture[1] {
			t.Errorf("%s: got %s (%v), want %s", fixture[0], got, err, fixture[1])
		}
	}
}

func TestPublicProfilesRejectAmbiguousCredentials(t *testing.T) {
	for _, raw := range []string{
		`{"uk":{"provider":"awin","access_token":{"value":"private"}}}`,
		`{"uk":{"provider":"awin","provider":"private"}}`,
		`{"uk":{"provider":"awin"},"uk":{"access_token":"private"}}`,
	} {
		if PublicProfiles(raw) != "" {
			t.Fatal("ambiguous affiliate profile exposed to public service")
		}
	}
}
