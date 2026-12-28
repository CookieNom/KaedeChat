// Package release checks deployment inputs against verified release metadata.
package release

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"slices"
)

// MigrationPath comes from the verified release, never the migration runner.
type MigrationPath struct {
	Baseline  string   `json:"baseline_sha256"`
	Target    string   `json:"target_sha256"`
	Revisions []string `json:"revisions"`
}

func hash(data []byte) string { return fmt.Sprintf("%x", sha256.Sum256(data)) }

// CheckOnline requires exact agreement between the local baseline, signed path
// and backend's conservative classification. An error blocks unattended updates.
func (p MigrationPath) CheckOnline(previous, output []byte) error {
	return p.check(previous, output, false)
}

func (p MigrationPath) check(previous, output []byte, maintenance bool) error {
	invalid := errors.New("invalid migration plan, upgrade blocked")
	digest, err := hex.DecodeString(p.Target)
	if err != nil || len(digest) != 32 || len(previous) == 0 || p.Baseline != hash(previous) || len(output) > 1<<20 || p.Revisions == nil {
		return invalid
	}
	var version int
	var path MigrationPath
	var mode, reason string
	fields := map[string]any{
		"version": &version, "baseline_sha256": &path.Baseline, "target_sha256": &path.Target,
		"mode": &mode, "reason": &reason, "revisions": &path.Revisions,
	}
	dec := json.NewDecoder(bytes.NewReader(output))
	if tok, err := dec.Token(); err != nil || tok != json.Delim('{') {
		return invalid
	}
	for dec.More() {
		tok, err := dec.Token()
		key, ok := tok.(string)
		if err != nil || !ok || fields[key] == nil {
			return invalid
		}
		var raw json.RawMessage
		if dec.Decode(&raw) != nil || bytes.Equal(raw, []byte("null")) || json.Unmarshal(raw, fields[key]) != nil {
			return invalid
		}
		delete(fields, key)
	}
	if tok, err := dec.Token(); err != nil || tok != json.Delim('}') || len(fields) != 0 {
		return invalid
	}
	if _, err := dec.Token(); err != io.EOF {
		return invalid
	}
	if version != 1 || path.Baseline != p.Baseline || path.Target != p.Target {
		return invalid
	}
	if maintenance && mode == "maintenance" && reason != "" && len(p.Revisions) > 0 && slices.Equal(path.Revisions, p.Revisions) {
		return nil
	}
	if mode == "maintenance" {
		return errors.New("migration requires reviewed maintenance")
	}
	if mode != "online" || reason != "" || !slices.Equal(path.Revisions, p.Revisions) {
		return invalid
	}
	return nil
}
