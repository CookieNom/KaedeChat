//go:build !unix

package compose

import "os"

func owned(os.FileInfo) bool { return false }
func runtimeUser() string    { return "" }
