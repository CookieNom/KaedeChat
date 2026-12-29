package backup

import (
	"bytes"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

type Status struct {
	PreviousStart    *time.Time `json:"previous_success_started,omitempty"`
	PreviousCopied   bool       `json:"previous_independent_copy_checked,omitempty"`
	LastArchiveBytes uint64     `json:"last_archive_bytes,omitempty"`
	RestartWarnings  []string   `json:"restart_warnings,omitempty"`
	ActiveBeforeStop []string   `json:"active_before_stop,omitempty"`
	State            string     `json:"state"`
	Started          time.Time  `json:"started"`
	Completed        *time.Time `json:"completed,omitempty"`
	SHA256           string     `json:"sha256,omitempty"`
	Copied           bool       `json:"independent_copy_checked"`
}

func statusPath(path string) string {
	return filepath.Join(filepath.Dir(path), ".kaede", "state", "backup.json")
}

func (status Status) record(path string) error {
	file, err := os.CreateTemp(filepath.Dir(statusPath(path)), ".backup-*")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	if err = json.NewEncoder(file).Encode(status); err == nil {
		err = file.Sync()
	}
	closeErr := file.Close()
	if err != nil || closeErr != nil {
		return errors.New("failed to persist backup status")
	}
	return os.Rename(file.Name(), statusPath(path))
}

// Health deliberately distinguishes encrypted read-back from a decryption drill.
func Health(path string) Status {
	data, err := os.ReadFile(statusPath(path))
	if os.IsNotExist(err) {
		return Status{State: "never"}
	}
	var state Status
	if err != nil || json.Unmarshal(data, &state) != nil || state.Started.IsZero() {
		return Status{State: "unknown"}
	}
	if time.Since(state.Started) > 26*time.Hour || time.Since(state.Started) < 0 {
		state.State = "stale"
	}
	// A backup holds the installation lock from before it records "running"
	// until after its final status. Recheck the bytes in case it finished
	// between our initial read and the lock probe.
	if state.State == "running" && config.OperationIdle(path) {
		if latest, err := os.ReadFile(statusPath(path)); err == nil && bytes.Equal(data, latest) {
			state.State = "interrupted"
		}
	}
	digest, err := hex.DecodeString(state.SHA256)
	if state.State == "complete" && (state.Completed == nil || state.Completed.Before(state.Started) || state.Completed.After(time.Now()) || err != nil || len(digest) != 32) {
		state.State = "unknown"
	}
	return state
}
