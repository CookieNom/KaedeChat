package config

import (
	"errors"
	"regexp"
	"slices"
	"strings"
)

const (
	s3Access = "KAEDE_MEDIA_S3_ACCESS_KEY"
	s3Secret = "KAEDE_MEDIA_S3_SECRET_KEY"
	s3Token  = "KAEDE_MEDIA_S3_SESSION_TOKEN"
)

var s3Keys = []string{s3Access, s3Secret, s3Token}
var accessKey = regexp.MustCompile("^[A-Za-z0-9._~-]{16,128}$")

// S3Changed compares the credential values, not their revision-specific paths.
func S3Changed(old, next *Snapshot) bool {
	for _, key := range s3Keys {
		if credential(old, key) != credential(next, key) {
			return true
		}
	}
	return false
}

func validS3Keys(s *Snapshot) bool {
	printable := func(value string, max int) bool {
		return len(value) >= 16 && len(value) <= max && strings.IndexFunc(value, func(r rune) bool { return r < 33 || r > 126 }) < 0
	}
	return accessKey.MatchString(credential(s, s3Access)) && printable(credential(s, s3Secret), 128) &&
		(credential(s, s3Token) == "" || printable(credential(s, s3Token), 4096))
}

func (s *Snapshot) rotateS3(file string) (*Snapshot, SecretChange, error) {
	if s.Config.Settings["KAEDE_MEDIA_STORAGE_BACKEND"] != "s3" || credential(s, s3Access) == "" || credential(s, s3Secret) == "" {
		return nil, SecretChange{}, errors.New("media-s3 rotation requires an existing external S3 configuration")
	}
	return s.prepareS3(file)
}

func (s *Snapshot) prepareS3(file string) (*Snapshot, SecretChange, error) {
	var empty SecretChange
	data, err := private(file)
	if err != nil {
		return nil, empty, errors.New("supply a private S3 credential file with --file")
	}
	values, err := LegacyValues(data)
	if err != nil || values[s3Access] == "" || values[s3Secret] == "" || len(values) > 3 {
		return nil, empty, errors.New("supply the S3 access key and secret together, with an optional session token")
	}
	draft, err := s.Copy()
	if err != nil {
		return nil, empty, err
	}
	if s.Config.Settings["KAEDE_MEDIA_STORAGE_BACKEND"] == "garage" {
		if err = draft.Config.SetFields(map[string]string{
			"settings.KAEDE_MEDIA_STORAGE_BACKEND":   "s3",
			"settings.KAEDE_MEDIA_S3_CREATE_BUCKETS": "false",
		}); err != nil {
			return nil, empty, err
		}
	}
	for key, value := range values {
		if !slices.Contains(s3Keys, key) || value == "" {
			return nil, empty, errors.New("unexpected or empty S3 credential")
		}
		if err = draft.SetSecret(key, value); err != nil {
			return nil, empty, err
		}
	}
	if _, ok := values[s3Token]; !ok {
		draft.removeCredential(s3Token)
	}
	if !validS3Keys(draft) || !S3Changed(s, draft) {
		return nil, empty, errors.New("invalid or unchanged external S3 credentials")
	}
	if err = draft.ValidateFeatures(); err != nil {
		return nil, empty, err
	}
	return draft, SecretChange{Key: "media-s3", Roles: ChangedServices(s, draft)}, nil
}

// Use the installed backend's storage-only entry point without ever creating
// a missing bucket during a credential change.
const VerifyS3 = `import asyncio, os
os.environ["KAEDE_MEDIA_S3_CREATE_BUCKETS"] = "false"
try:
    from app.media.init_buckets import initialize
    asyncio.run(initialize())
except Exception:
    raise SystemExit("External bucket access check failed") from None`
