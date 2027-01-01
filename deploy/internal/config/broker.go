package config

import (
	"errors"
	"net/url"
	"regexp"
	"strings"
)

var brokerToken = regexp.MustCompile(`^[A-Za-z0-9_-]{32,256}$`)

// SupplyBroker is an initialization choice. Changing the broker on a running
// installation requires queue recovery and fencing the old endpoint.
func (s *Snapshot) SupplyBroker(path string) error {
	if s.Revision != "" || s.original != ([32]byte{}) || s.Config.Profile != "production" {
		return errors.New("an external broker file is only valid for new Production installations")
	}
	return s.readBroker(path)
}

func (s *Snapshot) readBroker(path string) error {
	raw, err := private(path)
	if err != nil {
		return errors.New("provide a private operator-owned broker file with mode 0600")
	}
	password, err := brokerPassword(string(raw))
	if err != nil {
		return err
	}
	if err = s.SetSecret("DRAGONFLY_PASSWORD", password); err != nil {
		return err
	}
	return s.SetSecret("KAEDE_DRAGONFLY_URL", string(raw))
}

func brokerPassword(raw string) (string, error) {
	u, err := url.Parse(raw)
	if err != nil || u.Scheme != "rediss" || u.User == nil || u.Hostname() == "" || strings.EqualFold(strings.Split(u.Hostname(), ".")[0], "dragonfly") || u.RawQuery != "" || u.Fragment != "" {
		return "", errors.New("provide an authenticated rediss URL for the external broker")
	}
	password, _ := u.User.Password()
	if !brokerToken.MatchString(password) || !strings.Contains(raw, ":"+password+"@") {
		return "", errors.New("the external broker requires a URL-safe password of at least 32 characters")
	}
	return password, nil
}

func BrokerChanged(old, next *Snapshot) bool {
	return credential(old, "DRAGONFLY_PASSWORD") != credential(next, "DRAGONFLY_PASSWORD") ||
		credential(old, "KAEDE_DRAGONFLY_URL") != credential(next, "KAEDE_DRAGONFLY_URL")
}

// Both passwords must work during rollout. Changing even the database
// number could split queues between two independent worker populations.
func sameExternalBroker(old, next *Snapshot) bool {
	if old.Config.Profile != "production" || next.Config.Profile != "production" {
		return false
	}
	before, after := credential(old, "KAEDE_DRAGONFLY_URL"), credential(next, "KAEDE_DRAGONFLY_URL")
	a, err := brokerPassword(before)
	if err != nil || a != credential(old, "DRAGONFLY_PASSWORD") {
		return false
	}
	b, err := brokerPassword(after)
	return err == nil && b == credential(next, "DRAGONFLY_PASSWORD") && a != b && strings.Replace(before, ":"+a+"@", ":"+b+"@", 1) == after
}

func (s *Snapshot) rotateBroker(file string) (*Snapshot, SecretChange, error) {
	var empty SecretChange
	draft, err := s.Copy()
	if err != nil {
		return nil, empty, err
	}
	if err = draft.readBroker(file); err != nil {
		return nil, empty, err
	}
	if !sameExternalBroker(s, draft) {
		return nil, empty, errors.New("replace only the password for the same external Production broker, account and database")
	}
	if err = draft.ValidateFeatures(); err != nil {
		return nil, empty, err
	}
	return draft, SecretChange{Key: "external-broker", Roles: append(ChangedServices(s, draft), "cnpg-capacity")}, nil
}

const VerifyBroker = `import os
try:
    from redis import Redis
    from app.core.credential_file import read_credential
    key = "KAEDE_DRAGONFLY_URL_FILE"
    url = read_credential(key, os.environ[key])
    with Redis.from_url(url, socket_connect_timeout=5, socket_timeout=5) as broker:
        if not broker.ping() or broker.info("replication").get("role") != "master":
            raise ValueError
except Exception:
    raise SystemExit("external broker authentication or primary role check failed") from None
`
