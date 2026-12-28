package config

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
)

// Inventory files include Kubernetes Secret data. Use the same private state
// directory, file permissions and atomic writes as the deployment journal.
func inventoryFile(path, digest string) (string, error) {
	raw, err := hex.DecodeString(digest)
	if err != nil || len(raw) != sha256.Size || hex.EncodeToString(raw) != digest {
		return "", errors.New("invalid release inventory digest")
	}
	state := filepath.Dir(stateFile(path, false))
	for _, dir := range []string{filepath.Dir(state), state} {
		if err = check(dir, true); err != nil {
			return "", err
		}
	}
	return filepath.Join(state, "inventory-"+digest+".json"), nil
}

func validInventory(data []byte, digest string) bool {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:]) == digest
}

// SaveInventory runs under WithSnapshot before applying a candidate.
func SaveInventory(path, digest string, items []map[string]any) error {
	file, err := inventoryFile(path, digest)
	if err != nil {
		return err
	}
	data, err := json.Marshal(items)
	if err != nil || len(items) == 0 || !validInventory(data, digest) {
		return errors.New("candidate inventory differs from its fingerprint")
	}
	existing, err := private(file)
	if os.IsNotExist(err) {
		return atomic(file, data)
	}
	if err != nil || !bytes.Equal(existing, data) {
		return errors.New("unsafe or modified release inventory")
	}
	return nil
}

// InstalledInventory accepts an older installation without a saved file
// only when the renderer still reproduces the installed digest exactly.
func InstalledInventory(path, digest string, rendered []map[string]any) ([]map[string]any, error) {
	file, err := inventoryFile(path, digest)
	if err != nil {
		return nil, err
	}
	data, err := private(file)
	generated, e := json.Marshal(rendered)
	if os.IsNotExist(err) && e == nil && len(rendered) > 0 && validInventory(generated, digest) {
		return rendered, nil
	}
	if err != nil || !validInventory(data, digest) {
		return nil, errors.New("missing or modified installed inventory")
	}
	if e == nil && bytes.Equal(data, generated) {
		return rendered, nil
	}
	var saved []map[string]any
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	if decoder.Decode(&saved) != nil || len(saved) == 0 {
		return nil, errors.New("invalid saved inventory")
	}
	return saved, nil
}
