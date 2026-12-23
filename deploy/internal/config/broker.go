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
	raw, err := private(path)
	if err != nil {
		return errors.New("provide a private operator-owned broker file with mode 0600")
	}
	u, err := url.Parse(string(raw))
	if err != nil || u.Scheme != "rediss" || u.User == nil || u.Hostname() == "" || strings.EqualFold(strings.Split(u.Hostname(), ".")[0], "dragonfly") || u.RawQuery != "" || u.Fragment != "" {
		return errors.New("provide an authenticated rediss URL for the external broker")
	}
	password, _ := u.User.Password()
	if !brokerToken.MatchString(password) || !strings.Contains(string(raw), ":"+password+"@") {
		return errors.New("the external broker requires a URL-safe password of at least 32 characters")
	}
	if err = s.SetSecret("DRAGONFLY_PASSWORD", password); err != nil {
		return err
	}
	return s.SetSecret("KAEDE_DRAGONFLY_URL", string(raw))
}
