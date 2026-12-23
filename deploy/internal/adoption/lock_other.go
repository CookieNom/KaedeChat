//go:build !unix

package adoption

import "errors"

func withLegacyLocks(root string, fn func() error) error {
	return errors.New("legacy adoption needs a Unix deployment host")
}
