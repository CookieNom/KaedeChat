// Package legacy reproduces the release identifiers used by the Python renderer.
package legacy

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"unicode/utf16"
)

// Digest matches stack.digest for JSON deployment objects (integer numbers,
// string map keys). Use json.Decoder.UseNumber when loading existing releases.
func Digest(value any) (string, error) {
	encoded, err := Marshal(value)
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256(encoded)
	return fmt.Sprintf("%x", sum[:8]), nil
}

// Marshal preserves Python json.dumps punctuation and ASCII escaping. Struct
// declaration order also allows non-sorted legacy payloads like LIVEKIT_CONFIG.
func Marshal(value any) ([]byte, error) {
	var compact bytes.Buffer
	encoder := json.NewEncoder(&compact)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(value); err != nil {
		return nil, err
	}
	// Python json.dumps defaults to ASCII and a space after each separator.
	h := new(bytes.Buffer)
	quoted, escaped := false, false
	for _, r := range string(bytes.TrimSpace(compact.Bytes())) {
		switch {
		case r >= 127:
			for _, unit := range utf16.Encode([]rune{r}) {
				fmt.Fprintf(h, "\\u%04x", unit)
			}
		case escaped:
			h.Write([]byte{byte(r)})
			escaped = false
		case r == '\\':
			h.Write([]byte{byte(r)})
			escaped = true
		case r == '"':
			h.Write([]byte{byte(r)})
			quoted = !quoted
		case !quoted && (r == ',' || r == ':'):
			h.Write([]byte{byte(r), ' '})
		default:
			h.Write([]byte{byte(r)})
		}
	}
	return h.Bytes(), nil
}
