package legacy

import (
	"encoding/json"
	"strings"
)

// PublicProfiles preserves the original order and json.dumps spacing used in
// the legacy public Secret's name. Only flat string profiles are supported.
// Never copy arbitrary structured credentials into the public environment.
func PublicProfiles(raw string) string {
	if !json.Valid([]byte(raw)) {
		return ""
	}
	dec := json.NewDecoder(strings.NewReader(raw))
	var out strings.Builder
	write := func(value string) {
		encoded, _ := Marshal(value)
		out.Write(encoded)
	}
	// There are exactly two object levels, profiles and their fields.
	var object func(bool) bool
	object = func(fields bool) bool {
		if token, err := dec.Token(); err != nil || token != json.Delim('{') {
			return false
		}
		out.WriteByte('{')
		seen := map[string]bool{}
		for dec.More() {
			token, err := dec.Token()
			name, ok := token.(string)
			if err != nil || !ok || seen[name] {
				return false
			}
			if len(seen) != 0 {
				out.WriteString(", ")
			}
			seen[name] = true
			write(name)
			out.WriteString(": ")
			if !fields {
				if !object(true) {
					return false
				}
				continue
			}
			token, err = dec.Token()
			value, ok := token.(string)
			if err != nil || !ok {
				return false
			}
			switch name {
			case "provider", "publisher_id", "channel_id":
			default:
				if strings.TrimSpace(value) != "" {
					value = "redacted"
				}
			}
			write(value)
		}
		out.WriteByte('}')
		token, err := dec.Token()
		return err == nil && token == json.Delim('}')
	}
	if !object(false) {
		return ""
	}
	return out.String()
}
