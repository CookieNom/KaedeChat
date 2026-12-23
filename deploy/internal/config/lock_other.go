//go:build !unix && !windows

package config

import (
	"errors"
	"os"
)

func owned(info os.FileInfo) bool { return false }
func lock(path string) (func(), error) {
	return nil, errors.New("private credential storage requires Unix permissions")
}

func openPrivate(path string) (*os.File, error) {
	return nil, errors.New("unsupported credential filesystem")
}
