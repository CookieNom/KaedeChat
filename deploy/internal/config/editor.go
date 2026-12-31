package config

import (
	"errors"
	"fmt"
	"maps"
	"net/url"
	"reflect"
	"regexp"
	"sort"
	"strconv"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/catalog"
)

// Copy detaches all editable state, retaining the optimistic concurrency token.
// Discarding the copy after a cancelled form leaves even unsaved changes intact.
func (s *Snapshot) Copy() (*Snapshot, error) {
	data, err := s.Config.YAML()
	if err != nil {
		return nil, err
	}
	c, err := Parse(data)
	if err != nil {
		return nil, err
	}
	copy := *s
	copy.Config = c
	copy.Secrets = maps.Clone(s.Secrets)
	copy.Quarantine = maps.Clone(s.Quarantine)
	return &copy, nil
}

// SetFields checks the final state of a group of edits. Related limits can
// therefore change together without invalidating an intermediate setting.
func (c *Config) SetFields(changes map[string]string) error {
	for key := range changes {
		f, ok := fields[key]
		if !ok || f.kind == "secret" || key == "network.cluster_uid" || (c.ClusterUID != "" && key == "settings.KAEDE_NAMESPACE") || key == "domain" || key == "profile" || key == "version" {
			return errors.New("unknown or protected field")
		}
	}
	return c.applyFields(changes)
}
func (c *Config) applyFields(changes map[string]string) error {
	data, err := c.YAML()
	if err != nil {
		return err
	}
	doc, err := decode(data)
	if err != nil {
		return err
	}
	keys := make([]string, 0, len(changes))
	for k := range changes {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, key := range keys {
		val, err := decode([]byte(changes[key]))
		if err != nil {
			return fmt.Errorf("invalid YAML value for %s", key)
		}
		put(doc, key, val)
	}
	data, err = encode(doc)
	if err != nil {
		return err
	}
	updated, err := Parse(data)
	if err == nil {
		*c = *updated
	}
	return err
}

// FieldValue returns the operator-facing scalar, retaining units on sizes.
// Credential references and protected migration fields are always excluded.
func (c *Config) FieldValue(path string) (string, bool) {
	field, ok := fields[path]
	if !ok || field.kind == "secret" {
		return "", false
	}
	n := c.doc
	for _, key := range strings.Split(path, ".") {
		n = child(n, key)
		if n == nil {
			return "", false
		}
	}
	return n.Value, true
}
func PublicFields() map[string]string {
	paths := map[string]string{}
	for path, f := range fields {
		if f.kind != "secret" && path != "version" && path != "profile" && path != "domain" {
			paths[path] = f.kind
		}
	}
	return paths
}

// RemoveIntegrationSecret never deletes a durable key or touches an old revision.
func (s *Snapshot) RemoveIntegrationSecret(key string) error {
	feature := map[string]string{"KAEDE_KLIPY_API_KEY": "KAEDE_KLIPY_ENABLED", "TURNSTILE_SECRET": "KAEDE_TURNSTILE_ENABLED", "KAEDE_MAILTRAP_API_TOKEN": "KAEDE_EMAIL_BACKEND", "KAEDE_SMTP_URL": "KAEDE_EMAIL_BACKEND", "KAEDE_PHOTODNA_SUBSCRIPTION_KEY": "KAEDE_PHOTODNA_ENABLED", "KAEDE_PUSH_FCM_SERVICE_ACCOUNT_B64": "KAEDE_PUSH_ENABLED"}[key]
	if feature == "" || !(s.Config.Settings[feature] == "false" || s.Config.Settings[feature] == "disabled") {
		return errors.New("disable this integration before removing its credential")
	}
	s.removeCredential(key)
	return nil
}

func (s *Snapshot) removeCredential(key string) {
	refs := child(s.Config.doc, "credentials")
	if refs == nil {
		return
	}
	for i := 0; i < len(refs.Content); i += 2 {
		if refs.Content[i].Value == key {
			refs.Content = append(refs.Content[:i], refs.Content[i+2:]...)
			delete(s.Secrets, s.Config.Credentials[key])
			delete(s.Config.Credentials, key)
			break
		}
	}
}

var apiKey = regexp.MustCompile(`^[A-Za-z0-9_-]{8,256}$`)

func (s *Snapshot) ValidateFeatures() error {
	if err := s.Config.Validate(); err != nil {
		return err
	}
	var issues []error
	settings := s.Config.Settings
	needs := func(section, key string) string {
		value := s.Secrets[s.Config.Credentials[key]]
		if value == "" {
			issues = append(issues, fmt.Errorf("%s requires %s", section, key))
		}
		return value
	}
	// The API validates nonblank keys at startup even for disabled integrations.
	// Only require a key when the corresponding feature is enabled.
	checkKey := func(enabled bool, section, key, label string) {
		value := s.Secrets[s.Config.Credentials[key]]
		if enabled {
			value = needs(section, key)
		} else if strings.TrimSpace(value) == "" {
			return
		}
		if value != "" && !apiKey.MatchString(value) {
			issues = append(issues, fmt.Errorf("invalid %s", label))
		}
	}
	checkKey(settings["KAEDE_KLIPY_ENABLED"] == "true", "GIF search", "KAEDE_KLIPY_API_KEY", "KLIPY key")
	turnstile := settings["KAEDE_TURNSTILE_ENABLED"] == "true"
	site := settings["KAEDE_TURNSTILE_SITE_KEY"]
	if (turnstile || strings.TrimSpace(site) != "") && (!apiKey.MatchString(site) || len(site) > 128) {
		issues = append(issues, errors.New("invalid Turnstile site key"))
	}
	checkKey(turnstile, "Turnstile", "TURNSTILE_SECRET", "Turnstile secret")
	switch settings["KAEDE_EMAIL_BACKEND"] {
	case "smtp":
		v := needs("Email", "KAEDE_SMTP_URL")
		u, err := url.Parse(v)
		if err != nil || u.Hostname() == "" || (u.Scheme != "smtp" && u.Scheme != "smtps") {
			issues = append(issues, errors.New("invalid SMTP URL"))
		}
	case "mailtrap_api":
		needs("Email", "KAEDE_MAILTRAP_API_TOKEN")
	case "", "disabled", "console":
	default:
		issues = append(issues, errors.New("invalid email backend"))
	}
	if settings["KAEDE_SEARCH_ENABLED"] == "true" {
		if raw := needs("Search", "KAEDE_SEARCH_MASTER_KEY"); raw != "" && len(raw) < 32 {
			issues = append(issues, errors.New("search key must have at least 32 characters"))
		}
	}
	if settings["KAEDE_VOICE_ENABLED"] == "true" {
		needs("Voice", "LIVEKIT_API_KEY")
		needs("Voice", "LIVEKIT_API_SECRET")
	}
	if settings["KAEDE_OBSERVABILITY_ENABLED"] == "true" {
		needs("Monitoring", "GRAFANA_ADMIN_PASSWORD")
	}
	if settings["KAEDE_PUSH_ENABLED"] == "true" {
		needs("Mobile push", "KAEDE_PUSH_FCM_SERVICE_ACCOUNT_B64")
	}
	if settings["KAEDE_PHOTODNA_ENABLED"] == "true" && settings["KAEDE_PHOTODNA_SCANNER_URL"] == "" {
		needs("PhotoDNA", "KAEDE_PHOTODNA_SUBSCRIPTION_KEY")
		if settings["PHOTODNA_EDGEHASHGENERATOR"] == "" {
			issues = append(issues, errors.New("PhotoDNA requires the SDK directory"))
		}
	}
	if settings["KAEDE_MEDIA_STORAGE_BACKEND"] == "s3" {
		access, secret := needs("External S3", s3Access), needs("External S3", s3Secret)
		if (access != "" && access == s.garageAccess) || (secret != "" && secret == s.garageSecret) {
			issues = append(issues, errors.New("supply both external S3 keys with config credential media-s3 --file PATH before switching from Garage"))
		}
		for _, key := range []string{"KAEDE_MEDIA_S3_ENDPOINT", "KAEDE_MEDIA_PUBLIC_BASE_URL"} {
			u, err := url.Parse(settings[key])
			if err != nil || u.Scheme != "https" || u.Host == "" || u.User != nil {
				issues = append(issues, fmt.Errorf("external S3 requires HTTPS for %s", key))
			}
		}
	}
	if settings["KAEDE_MEDIA_SCAN_ENABLED"] == "false" && s.Config.Profile != "development" && settings["KAEDE_ENVIRONMENT"] != "test" {
		issues = append(issues, errors.New("malware scanning is required"))
	}
	if port := settings["KAEDE_CADDY_HOST_PORT"]; port != "" {
		n, _ := strconv.Atoi(port)
		if n < 1024 || n > 65535 {
			issues = append(issues, errors.New("proxy port must be 1024 through 65535"))
		}
	}
	return errors.Join(issues...)
}

// ChangedServices lists the catalog roles whose configuration or mount data
// differ. It intentionally returns no setting values.
func ChangedServices(a, b *Snapshot) []string {
	names := []string{}
	for role, keys := range catalog.Roles {
		if role == "worker" && (!reflect.DeepEqual(a.Config.CombinedWorker, b.Config.CombinedWorker) || !reflect.DeepEqual(a.Config.Workers, b.Config.Workers)) {
			names = append(names, role)
			continue
		}
		for _, key := range keys {
			if role == "worker" && catalog.InteractionSetting(key) {
				continue
			}
			if role == "gateway" && key == "KAEDE_SECRET_KEY" {
				key = "KAEDE_GATEWAY_SECRET_KEY"
			}
			if key == "KAEDE_VOICE_API_KEY" && a.Config.Credentials["LIVEKIT_API_KEY"] != "" {
				key = "LIVEKIT_API_KEY"
			}
			if key == "KAEDE_VOICE_API_SECRET" && a.Config.Credentials["LIVEKIT_API_SECRET"] != "" {
				key = "LIVEKIT_API_SECRET"
			}
			if a.Config.Settings[key] != b.Config.Settings[key] || a.Secrets[a.Config.Credentials[key]] != b.Secrets[b.Config.Credentials[key]] {
				names = append(names, role)
				break
			}
		}
	}
	sort.Strings(names)
	return names
}

// SupplyCredential accepts one operator-protected file. Durable signing,
// application and recovery keys require separate rotation procedures.
func (s *Snapshot) SupplyCredential(key, path string) error {
	switch key {
	case adminToken:
		if s.Config.Credentials[key] != "" {
			return errors.New("use secrets rotate KAEDE_ADMIN_TOKEN to replace the configured token")
		}
		return s.readProviderCredential(key, path)
	case "media-s3":
		if s.Config.Settings["KAEDE_MEDIA_STORAGE_BACKEND"] != "garage" {
			return errors.New("for existing S3 storage use secrets rotate media-s3")
		}
		next, _, err := s.prepareS3(path)
		if err != nil {
			return err
		}
		*s = *next
		return nil
	case "KAEDE_KLIPY_API_KEY", "TURNSTILE_SECRET", "KAEDE_SMTP_URL", "KAEDE_MAILTRAP_API_TOKEN", "KAEDE_PHOTODNA_SUBSCRIPTION_KEY", "KAEDE_PHOTODNA_SCANNER_TOKEN", "KAEDE_PUSH_FCM_SERVICE_ACCOUNT_B64", "KAEDE_SEARCH_MASTER_KEY", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "GRAFANA_ADMIN_PASSWORD":
	default:
		return errors.New("unsupported integration credential")
	}
	data, err := private(path)
	if err != nil {
		return errors.New("expected a private, operator-owned credential file with mode 0600")
	}
	return s.SetSecret(key, string(data))
}

// SetPool adjusts one existing pool or starts a new installation with a
// combined pool. An explicit switch to role queues changes producer routing.
func (c *Config) SetPool(name string, replicas, concurrency int) error {
	if !poolName.MatchString(name) || replicas < 1 || concurrency < 1 {
		return errors.New("invalid worker pool or counts")
	}
	pool, found := c.Workers[name]
	changes := map[string]string{}
	if !found {
		if len(c.Workers) > 0 {
			return errors.New("unknown pool")
		}
		pool.Roles = roleNames
	}
	prefix := "workers." + name + "."
	changes[prefix+"replicas"] = strconv.Itoa(replicas)
	changes[prefix+"concurrency"] = strconv.Itoa(concurrency)
	if !found {
		changes[prefix+"roles"] = "[" + strings.Join(pool.Roles, ", ") + "]"
	}
	return c.applyFields(changes)
}

func (s *Snapshot) SetScanner(name, mode string, replicas int) error {
	if (name != "clamav" && name != "photodna") || replicas < 1 {
		return errors.New("invalid scanner or replica count")
	}
	changes := map[string]string{"scanners." + name + ".replicas": strconv.Itoa(replicas)}
	if name == "photodna" {
		if mode != "embedded" && mode != "dedicated" {
			return errors.New("invalid PhotoDNA scanner mode")
		}
		changes["scanners.photodna.mode"] = mode
		if mode == "dedicated" && s.Config.Credentials["KAEDE_PHOTODNA_SCANNER_TOKEN"] == "" {
			token, err := random(32)
			if err != nil {
				return err
			}
			if err = s.SetSecret("KAEDE_PHOTODNA_SCANNER_TOKEN", token); err != nil {
				return err
			}
		}
	}
	return s.Config.applyFields(changes)
}

// PinCluster records the selected identity. Access credentials remain in the
// operator’s kubeconfig and are not copied into the installation.
func (s *Snapshot) PinCluster(uid, namespace string) error {
	if s.Revision != "" || uid == "" || namespace == "" {
		return errors.New("choose a valid cluster and namespace during setup")
	}
	return s.Config.applyFields(map[string]string{"network.cluster_uid": strconv.Quote(uid), "settings.KAEDE_NAMESPACE": strconv.Quote(namespace)})
}

// RefreshBundledCredentials is for empty recovery volumes only. The archive
// contains logical data, so these service passwords need not follow it.
func (s *Snapshot) RefreshBundledCredentials() error {
	if s.Revision != "" || s.original != ([32]byte{}) || s.Config.Settings["KAEDE_MEDIA_STORAGE_BACKEND"] != "garage" || s.Config.Settings["KAEDE_MEDIA_S3_ENDPOINT"] != "http://garage:3900" || s.Config.Credentials["KAEDE_MEDIA_S3_SESSION_TOKEN"] != "" {
		return errors.New("credential replacement requires an isolated restore with bundled Garage")
	}
	fresh, err := New("community", s.Config.Domain)
	if err != nil {
		return err
	}
	draft, err := s.Copy()
	if err != nil {
		return err
	}
	for _, name := range strings.Fields("POSTGRES_PASSWORD KAEDE_DATABASE_URL DRAGONFLY_PASSWORD KAEDE_DRAGONFLY_URL GARAGE_RPC_SECRET GARAGE_ADMIN_TOKEN KAEDE_MEDIA_S3_ACCESS_KEY KAEDE_MEDIA_S3_SECRET_KEY") {
		if err = draft.SetSecret(name, credential(fresh, name)); err != nil {
			return err
		}
	}
	if err = draft.ValidateFeatures(); err != nil {
		return err
	}
	if _, err = draft.Environment(); err != nil {
		return err
	}
	s.Config, s.Secrets = draft.Config, draft.Secrets
	return nil
}

// Retarget changes only an isolated restore candidate. A snapshot read from
// an installation keeps its original identity even if Revision was cleared.
func (s *Snapshot) Retarget(profile, uid, namespace string) error {
	if s.Revision != "" || s.original != ([32]byte{}) {
		return errors.New("retargeting requires an isolated restore")
	}
	if (profile != "community" && profile != "production") || profile == "production" && namespace == "" || profile == "community" && (uid != "" || namespace != "") {
		return errors.New("select Community without a cluster, or Production with a namespace")
	}
	copy, err := s.Copy()
	if err != nil {
		return err
	}
	doc := copy.Config.doc
	remove := func(group, key string) {
		n := child(doc, group)
		if n == nil {
			return
		}
		for i := 0; i < len(n.Content); i += 2 {
			if n.Content[i].Value == key {
				n.Content = append(n.Content[:i], n.Content[i+2:]...)
				return
			}
		}
	}
	put(doc, "profile", str(profile))
	remove("settings", "KAEDE_NAMESPACE")
	remove("network", "cluster_uid")
	if profile == "production" {
		remove("network", "public_tls")
		put(doc, "settings.KAEDE_NAMESPACE", str(namespace))
		if uid != "" {
			put(doc, "network.cluster_uid", str(uid))
		}
	}
	if copy.Config.Settings["KAEDE_MEDIA_STORAGE_BACKEND"] == "s3" {
		const token = "KAEDE_MEDIA_S3_SESSION_TOKEN"
		remove("credentials", token)
		delete(copy.Secrets, copy.Config.Credentials[token])
	}
	data, err := copy.Config.YAML()
	if err != nil {
		return err
	}
	c, err := Parse(data)
	if err != nil {
		return err
	}
	copy.Config = c
	// Recovery targets always start a bundled broker on an empty volume.
	// Never let a recovery helper or worker reconnect to the source queue.
	if credential(copy, "KAEDE_DRAGONFLY_URL") != "redis://:"+credential(copy, "DRAGONFLY_PASSWORD")+"@dragonfly:6379/0" {
		local, err := New("community", copy.Config.Domain)
		if err != nil {
			return err
		}
		for _, name := range []string{"DRAGONFLY_PASSWORD", "KAEDE_DRAGONFLY_URL"} {
			if err = copy.SetSecret(name, credential(local, name)); err != nil {
				return err
			}
		}
	}
	if copy.Config.Settings["KAEDE_MEDIA_STORAGE_BACKEND"] == "s3" {
		local, err := New("community", copy.Config.Domain)
		if err != nil {
			return err
		}
		edits := map[string]string{}
		for _, name := range strings.Fields("KAEDE_MEDIA_STORAGE_BACKEND KAEDE_MEDIA_PUBLIC_BASE_URL KAEDE_MEDIA_S3_ENDPOINT KAEDE_MEDIA_S3_REGION KAEDE_MEDIA_S3_ADDRESSING_STYLE KAEDE_MEDIA_S3_CREATE_BUCKETS") {
			edits["settings."+name] = local.Config.Settings[name]
		}
		if err = copy.Config.SetFields(edits); err != nil {
			return err
		}
		for _, name := range strings.Fields("KAEDE_MEDIA_S3_ACCESS_KEY KAEDE_MEDIA_S3_SECRET_KEY GARAGE_ADMIN_TOKEN GARAGE_RPC_SECRET") {
			if err = copy.SetSecret(name, local.Secrets[local.Config.Credentials[name]]); err != nil {
				return err
			}
		}
	}
	if err = copy.ValidateFeatures(); err != nil {
		return err
	}
	if _, err = copy.Environment(); err != nil {
		return err
	}
	s.Config, s.Secrets = copy.Config, copy.Secrets
	return nil
}
