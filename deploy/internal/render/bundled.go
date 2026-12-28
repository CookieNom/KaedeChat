package render

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
)

// Bundled describes destination resources. A restore must not borrow port
// bindings or storage classes from the source installation.
type Bundled struct {
	EdgePort        int               `json:"edge_port,omitempty"`
	APIPort         int               `json:"api_port,omitempty"`
	ImagePullSecret string            `json:"image_pull_secret,omitempty"`
	StorageClass    string            `json:"storage_class,omitempty"`
	StorageSize     string            `json:"storage_size,omitempty"`
	VolumeSizes     map[string]string `json:"volume_sizes,omitempty"`
}

var volumeSize = regexp.MustCompile(`^[1-9][0-9]{0,5}(Gi|Ti)$`)

func (b *Bundled) UnmarshalJSON(raw []byte) error {
	type fields Bundled
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if err := dec.Decode((*fields)(b)); err != nil {
		return err
	}
	return b.validate()
}
func (b Bundled) validate() error {
	for _, port := range []int{b.EdgePort, b.APIPort} {
		if port != 0 && (port < 1024 || port > 65535) {
			return errors.New("loopback ports must be 1024 through 65535")
		}
	}
	if b.EdgePort != 0 && b.EdgePort == b.APIPort {
		return errors.New("edge and API ports must differ")
	}
	for _, name := range []string{b.StorageClass, b.ImagePullSecret} {
		if name != "" && !namespace.MatchString(name) {
			return errors.New("invalid storage class or image pull secret name")
		}
	}
	if b.StorageSize != "" && !volumeSize.MatchString(b.StorageSize) {
		return errors.New("expected a Gi or Ti storage size")
	}
	for name, size := range b.VolumeSizes {
		if !namespace.MatchString(name) || !volumeSize.MatchString(size) {
			return errors.New("invalid volume name or size")
		}
	}
	return nil
}

func (b Bundled) configure(opt *Options) error {
	if err := b.validate(); err != nil {
		return err
	}
	opt.EdgePort, opt.APIPort = b.EdgePort, b.APIPort
	opt.StorageClass, opt.StorageSize = b.StorageClass, b.StorageSize
	opt.ImagePullSecret = b.ImagePullSecret
	return nil
}

func (r *renderer) verifyVolumes() error {
	if r.Bundled == nil {
		return nil
	}
	for name := range r.Bundled.VolumeSizes {
		if !r.sized[name] {
			return fmt.Errorf("volume %s is not present in this inventory", name)
		}
	}
	return nil
}
