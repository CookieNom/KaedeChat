package config

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
)

// WithSnapshot holds the editor lock for the whole operation, including the
// final state publication. Code inside the callback must not reopen the file.
func WithSnapshot(path string, work func(*Snapshot) error) error {
	root := filepath.Join(filepath.Dir(path), ".kaede")
	for _, dir := range []string{root, filepath.Join(root, "state"), filepath.Join(root, "revisions")} {
		if err := check(dir, true); err != nil {
			return err
		}
	}
	unlock, err := lock(filepath.Join(root, "state", "operation.lock"))
	if err != nil {
		return err
	}
	defer unlock()
	if err = recoverEdit(root, path); err != nil {
		return err
	}
	s, err := openLocked(path)
	if err != nil {
		return err
	}
	saved, err := private(filepath.Join(root, "revisions", s.Revision, "kaede.yaml"))
	if err != nil {
		return err
	}
	data, err := private(path)
	if err != nil || !bytes.Equal(saved, data) {
		return errors.New("save the edited configuration before deployment")
	}
	return work(s)
}

type Deployment struct {
	Revision string `json:"revision"`
	Version  string `json:"version"`
	Profile  string `json:"profile"`
	Project  string `json:"project"`
	Digest   string `json:"digest"`
	Phase    string `json:"phase,omitempty"`
}

func stateFile(path string, pending bool) string {
	name := "deployed.json"
	if pending {
		name = "operation.json"
	}
	return filepath.Join(filepath.Dir(path), ".kaede", "state", name)
}

func ReadDeployment(path string, pending bool) (*Deployment, error) {
	raw, err := private(stateFile(path, pending))
	if os.IsNotExist(err) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var d Deployment
	if json.Unmarshal(raw, &d) != nil || !revision.MatchString(d.Revision) || d.Version == "" || d.Profile == "" || pending != (d.Phase != "") {
		return nil, errors.New("invalid deployment record")
	}
	return &d, nil
}

func (d Deployment) Record(path string) error {
	data, err := json.Marshal(d)
	if err != nil {
		return err
	}
	if err = atomic(stateFile(path, d.Phase != ""), data); err != nil {
		return err
	}
	if d.Phase == "" {
		err = os.Remove(stateFile(path, true))
		if os.IsNotExist(err) {
			return nil
		}
	}
	return err
}

func (s *Snapshot) Modified() bool {
	data, err := s.Config.YAML()
	return err != nil || sha256.Sum256(data) != s.original
}

// ReadPrivate rejects links and verifies the operator's access controls.
func ReadPrivate(path string) ([]byte, error) { return private(path) }

// Errors used by unattended callers. A rollback is only complete once the
// original release is also durably recorded.
var (
	ErrPreflight = errors.New("preflight failed")
	ErrRestored  = errors.New("previous release restored")
	ErrRecovery  = errors.New("manual recovery required")
)

func Restored(cause, record error) error {
	if record != nil {
		return errors.Join(cause, ErrRecovery, record)
	}
	return errors.Join(cause, ErrRestored)
}
