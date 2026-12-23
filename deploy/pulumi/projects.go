// Package projects embeds the two immutable local workspace definitions.
package projects

import _ "embed"

//go:embed provision/Pulumi.yaml
var Provision []byte

//go:embed platform/Pulumi.yaml
var Platform []byte
