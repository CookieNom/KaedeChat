package config

import (
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"slices"
	"sort"

	"filippo.io/age"
)

type SecretChange struct {
	Key         string   `json:"key"`
	Roles       []string `json:"affected_roles"`
	Maintenance bool     `json:"maintenance"`
}

func (s *Snapshot) PrepareSecret(key, file string, rotate bool) (*Snapshot, SecretChange, error) {
	var change SecretChange
	if slices.Contains([]string{"KAEDE_SECRET_KEY", "KAEDE_SAFETY_EVIDENCE_KEY", "POSTGRES_PASSWORD", "DRAGONFLY_PASSWORD", "KAEDE_DRAGONFLY_URL", "KAEDE_DATABASE_URL", "KAEDE_MEDIA_S3_ACCESS_KEY", "KAEDE_MEDIA_S3_SECRET_KEY", "GARAGE_RPC_SECRET", "GARAGE_ADMIN_TOKEN", "GRAFANA_ADMIN_PASSWORD"}, key) {
		return nil, change, errors.New("this credential requires a coordinated data or service migration")
	}
	old := s.Secrets[s.Config.Credentials[key]]
	if rotate && old == "" {
		return nil, change, errors.New("credential is absent, use secrets generate or config credential")
	}
	if !rotate && old != "" {
		return nil, change, errors.New("credential exists, use secrets rotate")
	}
	draft, err := s.Copy()
	if err != nil {
		return nil, change, err
	}
	var extra []string
	switch key {
	case "KAEDE_PROXY_SECRET", "KAEDE_EDGE_SECRET", "KAEDE_GATEWAY_SECRET_KEY", "KAEDE_PHOTODNA_SCANNER_TOKEN", "KAEDE_SEARCH_MASTER_KEY", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET":
		if file != "" {
			return nil, change, errors.New("internal credentials use generated randomness")
		}
		if !rotate && (key == "KAEDE_GATEWAY_SECRET_KEY" || key == "KAEDE_PROXY_SECRET" || key == "KAEDE_EDGE_SECRET") {
			return nil, change, errors.New("recover missing installation keys from backup")
		}
		var buf [32]byte
		if _, err = rand.Read(buf[:]); err != nil {
			return nil, change, err
		}
		value := base64.RawURLEncoding.EncodeToString(buf[:])
		if err = draft.SetSecret(key, value); err != nil {
			return nil, change, err
		}
		switch key {
		case "KAEDE_EDGE_SECRET":
			extra = []string{"public edge", "caddy"}
		case "KAEDE_PROXY_SECRET":
			extra = []string{"caddy"}
		case "KAEDE_SEARCH_MASTER_KEY":
			extra = []string{"meilisearch"}
		case "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET":
			extra = []string{"livekit"}
		}
		change.Maintenance = rotate
	default:
		if file == "" || !rotate {
			return nil, change, errors.New("use a replacement integration credential from --file")
		}
		if err = draft.SupplyCredential(key, file); err != nil {
			return nil, change, err
		}
	}
	if draft.Secrets[draft.Config.Credentials[key]] == old {
		return nil, change, errors.New("replacement is unchanged")
	}
	if err = draft.ValidateFeatures(); err != nil {
		return nil, change, err
	}
	change.Key = key
	change.Roles = append(ChangedServices(s, draft), extra...)
	sort.Strings(change.Roles)
	change.Roles = slices.Compact(change.Roles)
	return draft, change, nil
}

type rootMaterial struct {
	Version     int               `json:"version"`
	Domain      string            `json:"domain"`
	Revision    string            `json:"revision"`
	Credentials map[string]string `json:"credentials"`
}

// ExportRoot writes a new age ciphertext using the already saved public
// recipient. It never accepts an arbitrary destination recipient on the CLI.
func (s *Snapshot) ExportRoot(dest string) error {
	if s.Modified() || s.Revision == "" {
		return errors.New("export requires a saved configuration revision")
	}
	recipient, err := age.ParseX25519Recipient(s.Config.BackupRecipient)
	if err != nil {
		return errors.New("configure a public backup recipient before exporting")
	}
	material := rootMaterial{Version: 1, Domain: s.Config.Domain, Revision: s.Revision, Credentials: map[string]string{}}
	for _, key := range []string{"KAEDE_SECRET_KEY", "KAEDE_GATEWAY_SECRET_KEY", "KAEDE_SAFETY_EVIDENCE_KEY"} {
		value := s.Secrets[s.Config.Credentials[key]]
		if value == "" {
			return fmt.Errorf("recover missing %s before exporting", key)
		}
		material.Credentials[key] = value
	}
	f, err := CreatePrivate(dest)
	if err != nil {
		return errors.New("provide a new private destination for the encrypted recovery keys")
	}
	complete := false
	defer func() {
		if !complete {
			f.Close()
			os.Remove(dest)
		}
	}()
	enc, err := age.Encrypt(f, recipient)
	if err != nil {
		return err
	}
	if err = json.NewEncoder(enc).Encode(material); err != nil {
		return err
	}
	if err = enc.Close(); err != nil {
		return err
	}
	if err = f.Sync(); err != nil {
		return err
	}
	if err = f.Close(); err != nil {
		return err
	}
	complete = true
	return nil
}
