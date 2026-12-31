// Package config validates release-specific Kaede settings without consulting
// the shell, the filesystem, or any running services.
package config

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/url"
	"regexp"
	"strconv"
	"strings"

	"filippo.io/age"
	"github.com/CookieNom/KaedeChat/deploy/internal/catalog"
	"go.yaml.in/yaml/v3"
)

type Config struct {
	BackupRecipient       string
	BackupMinimumFree     uint64
	Profile, Domain       string
	PublicTLS             bool
	ClusterUID            string
	Settings, Credentials map[string]string
	Workers               map[string]Pool
	CombinedWorker        Pool
	Scanners              map[string]Scanner
	doc                   *yaml.Node
}
type Scanner struct {
	Mode     string
	Replicas int
}
type Pool struct {
	Placement   *WorkerPlacement
	Resources   *WorkerResources
	Roles       []string
	Replicas    int
	Concurrency int
}
type field struct{ kind, key string }

var fields = map[string]field{
	"combined_worker.replicas":               {"integer", ""},
	"combined_worker.concurrency":            {"integer", ""},
	"backup.recipient":                       {"string", ""},
	"backup.minimum_free":                    {"size", ""},
	"network.cluster_uid":                    {"string", ""},
	"network.public_tls":                     {"boolean", ""},
	"version":                                {"integer", ""},
	"profile":                                {"string", ""},
	"domain":                                 {"string", "KAEDE_DOMAIN"},
	"federation.replicas.per_guild":          {"size", "KAEDE_FEDERATION_REPLICA_MAX_BYTES_PER_GUILD"},
	"federation.replicas.per_origin":         {"size", "KAEDE_FEDERATION_REPLICA_MAX_BYTES_PER_ORIGIN"},
	"federation.replicas.total":              {"size", "KAEDE_FEDERATION_REPLICA_MAX_BYTES_TOTAL"},
	"federation.replicas.total_rows":         {"integer", "KAEDE_FEDERATION_REPLICA_MAX_ROWS_TOTAL"},
	"federation.remote_media.total":          {"size", "KAEDE_MEDIA_REMOTE_CACHE_BYTES"},
	"federation.remote_media.retention_days": {"integer", "KAEDE_MEDIA_REMOTE_CACHE_TTL_DAYS"},
	"federation.history.bulk_import":         {"boolean", "KAEDE_FEDERATION_HISTORY_IMPORT_ENABLED"},
}
var paths = map[string]string{}
var groups = map[string]bool{"combined_worker": true, "backup": true, "network": true, "settings": true, "credentials": true, "federation": true, "federation.replicas": true, "federation.remote_media": true, "federation.history": true}

func init() {
	for p, f := range fields {
		if f.key != "" {
			paths[f.key] = p
		}
	}
	for key, kind := range catalog.Fields {
		if paths[key] != "" || key == "KAEDE_SERVICE_ROLE" || key == "KAEDE_PUSH_RELAY_VOIP_AVAILABLE" {
			continue
		}
		p := "settings." + key
		if kind == "secret" {
			p = "credentials." + key
		}
		if kind == "integer" && strings.Contains(key, "_BYTES") {
			kind = "size"
		}
		fields[p] = field{kind, key}
		paths[key] = p
	}
}

var decimal = regexp.MustCompile(`^(0|[1-9][0-9]*)$`)
var number = regexp.MustCompile(`^(0|[1-9][0-9]*)(\.[0-9]+)?$`)
var size = regexp.MustCompile(`^(0|[1-9][0-9]*)(B|KiB|MiB|GiB|TiB|KB|MB|GB|TB)$`)
var units = map[string]int64{"B": 1, "KiB": 1 << 10, "MiB": 1 << 20, "GiB": 1 << 30, "TiB": 1 << 40, "KB": 1000, "MB": 1e6, "GB": 1e9, "TB": 1e12}
var clusterUID = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9-]{0,127}$`)
var namespaceLabel = regexp.MustCompile(`^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$`)
var domain = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$`)
var userinfo = regexp.MustCompile(`://[^/?#\s]*@`)

func invalid(n *yaml.Node, p string) error { return fmt.Errorf("line %d: invalid %s", n.Line, p) }
func scalar(n *yaml.Node, kind string) (string, bool) {
	if n.Kind != yaml.ScalarNode {
		return "", false
	}
	s := n.Value
	switch kind {
	case "boolean":
		return s, n.Tag == "!!bool" && (s == "true" || s == "false")
	case "integer":
		_, err := strconv.ParseInt(s, 10, 64)
		return s, err == nil && n.Tag == "!!int" && decimal.MatchString(s)
	case "number":
		_, err := strconv.ParseFloat(s, 64)
		return s, err == nil && (n.Tag == "!!float" || n.Tag == "!!int") && number.MatchString(s)
	case "secret":
		return s, n.Tag == "!!str" && catalog.Reference.MatchString(s)
	case "size":
		m := size.FindStringSubmatch(s)
		if m == nil || n.Tag != "!!str" {
			return "", false
		}
		v, err := strconv.ParseInt(m[1], 10, 64)
		u := units[m[2]]
		if err != nil || v > ((1<<63)-1)/u {
			return "", false
		}
		return strconv.FormatInt(v*u, 10), true
	}
	return s, n.Tag == "!!str" && !userinfo.MatchString(s) && !strings.ContainsRune(s, 0)
}
func strict(n *yaml.Node) error {
	if n.Anchor != "" || n.Kind == yaml.AliasNode || n.Style&yaml.TaggedStyle != 0 {
		return invalid(n, "tag, anchor or alias")
	}
	if n.Kind == yaml.MappingNode {
		seen := map[string]bool{}
		for i := 0; i < len(n.Content); i += 2 {
			k := n.Content[i]
			if k.Tag != "!!str" || k.Kind != yaml.ScalarNode || seen[k.Value] || k.Value == "<<" || strings.Contains(k.Value, ".") {
				return invalid(k, "mapping key")
			}
			seen[k.Value] = true
		}
	}
	for _, child := range n.Content {
		if err := strict(child); err != nil {
			return err
		}
	}
	return nil
}
func decode(data []byte) (*yaml.Node, error) {
	d := yaml.NewDecoder(bytes.NewReader(data))
	var doc yaml.Node
	if d.Decode(&doc) != nil || len(doc.Content) != 1 || d.Decode(new(yaml.Node)) != io.EOF {
		return nil, errors.New("expected one valid YAML document")
	}
	n := doc.Content[0]
	return n, strict(n)
}
func Parse(data []byte) (*Config, error) {
	doc, err := decode(data)
	if err != nil {
		return nil, err
	}
	c := &Config{doc: doc, Settings: map[string]string{}, Credentials: map[string]string{}, Workers: map[string]Pool{}}
	if err = c.walk(doc, ""); err != nil {
		return nil, err
	}
	if child(doc, "version") == nil {
		return nil, errors.New("version required")
	}
	processes := 1
	if c.Profile == "production" {
		processes = 2
	}
	for name, pool := range c.Workers {
		if pool.Concurrency == 0 {
			pool.Concurrency = processes
			c.Workers[name] = pool
		}
	}
	if len(c.Workers) == 0 {
		if c.CombinedWorker.Replicas == 0 {
			c.CombinedWorker.Replicas = 1
		}
		if c.CombinedWorker.Concurrency == 0 {
			c.CombinedWorker.Concurrency = processes
		}
	} else if child(doc, "combined_worker") != nil {
		return nil, errors.New("choose either combined_worker or named worker pools")
	}
	return c, c.Validate()
}
func (c *Config) walk(n *yaml.Node, prefix string) error {
	if n.Kind != yaml.MappingNode {
		return invalid(n, prefix+" mapping")
	}
	for i := 0; i < len(n.Content); i += 2 {
		k, v := n.Content[i], n.Content[i+1]
		p := prefix + k.Value
		if p == "combined_worker.placement" {
			placement, err := workerPlacement(v)
			if err != nil {
				return err
			}
			c.CombinedWorker.Placement = placement
			continue
		}
		if p == "combined_worker.resources" {
			resources, err := workerResources(v)
			if err != nil {
				return err
			}
			c.CombinedWorker.Resources = resources
			continue
		}
		if p == "scanners" {
			if err := c.scanners(v); err != nil {
				return err
			}
			continue
		}
		if p == "workers" {
			if err := c.pools(v); err != nil {
				return err
			}
			continue
		}
		if groups[p] {
			if err := c.walk(v, p+"."); err != nil {
				return err
			}
			continue
		}
		f, ok := fields[p]
		if !ok {
			return invalid(k, "unknown field in "+strings.TrimSuffix(prefix, "."))
		}
		s, ok := scalar(v, f.kind)
		if !ok {
			return invalid(v, p)
		}
		if bounds := catalog.Bounds[f.key]; bounds != nil {
			value, err := strconv.ParseInt(s, 10, 64)
			upper, limited := bounds["le"]
			if err != nil || value < bounds["ge"] || (limited && value > upper) {
				return invalid(v, p)
			}
		}
		switch p {
		case "version":
			if s != "1" {
				return invalid(v, p)
			}
		case "combined_worker.replicas", "combined_worker.concurrency":
			count, err := strconv.ParseInt(s, 10, 32)
			if err != nil || count < 1 {
				return invalid(v, p)
			}
			if p == "combined_worker.replicas" {
				c.CombinedWorker.Replicas = int(count)
			} else {
				c.CombinedWorker.Concurrency = int(count)
			}
		case "profile":
			c.Profile = s
		case "backup.minimum_free":
			c.BackupMinimumFree, _ = strconv.ParseUint(s, 10, 64) // validated by scalar
		case "backup.recipient":
			if _, err := age.ParseX25519Recipient(s); err != nil {
				return errors.New("expected an age X25519 public backup recipient")
			}
			c.BackupRecipient = s
		case "network.cluster_uid":
			c.ClusterUID = s
		case "network.public_tls":
			c.PublicTLS = s == "true"
		case "domain":
			c.Settings[f.key] = s
			c.Domain = s
		default:
			if f.kind == "secret" {
				c.Credentials[f.key] = s
			} else {
				c.Settings[f.key] = s
			}
		}
	}
	return nil
}

var roleNames = strings.Fields("chat maintenance federation bots voice push email search media image animation background-removal video safety")
var poolName = regexp.MustCompile(`^[a-z]([a-z0-9-]{0,48}[a-z0-9])?$`)

func (c *Config) pools(n *yaml.Node) error {
	if n.Kind != yaml.MappingNode || len(n.Content) == 0 {
		return invalid(n, "workers")
	}
	valid := map[string]bool{}
	for _, role := range roleNames {
		valid[role] = true
	}
	for i := 0; i < len(n.Content); i += 2 {
		name, v := n.Content[i].Value, n.Content[i+1]
		var pool Pool
		if !poolName.MatchString(name) || v.Kind != yaml.MappingNode {
			return invalid(v, "worker pool")
		}
		for j := 0; j < len(v.Content); j += 2 {
			k, a := v.Content[j].Value, v.Content[j+1]
			switch k {
			case "placement":
				placement, err := workerPlacement(a)
				if err != nil {
					return err
				}
				pool.Placement = placement
			case "resources":
				resources, err := workerResources(a)
				if err != nil {
					return err
				}
				pool.Resources = resources
			case "roles":
				if a.Kind != yaml.SequenceNode {
					return invalid(a, "worker roles")
				}
				for _, role := range a.Content {
					if !valid[role.Value] {
						return invalid(role, "unknown or duplicate worker role")
					}
					delete(valid, role.Value)
					pool.Roles = append(pool.Roles, role.Value)
				}
			case "replicas", "concurrency":
				s, ok := scalar(a, "integer")
				count, err := strconv.Atoi(s)
				if !ok || err != nil || count < 1 {
					return invalid(a, "worker count")
				}
				if k == "replicas" {
					pool.Replicas = count
				} else {
					pool.Concurrency = count
				}
			default:
				return invalid(a, "worker setting")
			}
		}
		if pool.Replicas == 0 || len(pool.Roles) == 0 {
			return invalid(v, "worker pool")
		}
		c.Workers[name] = pool
	}
	return nil
}
func (c *Config) Validate() error {
	switch c.Profile {
	case "community", "production", "development":
	default:
		return errors.New("invalid profile")
	}
	if endpoint := c.Settings["KAEDE_OTLP_TRACES_ENDPOINT"]; endpoint != "" {
		u, err := url.Parse(endpoint)
		if err != nil || u.Scheme != "https" || u.Hostname() == "" || u.User != nil || u.Path != "/v1/traces" || u.RawQuery != "" || u.Fragment != "" || u.RawPath != "" {
			return errors.New("use an HTTPS collector at /v1/traces without credentials")
		}
		if p := u.Port(); p != "" {
			if port, e := strconv.Atoi(p); e != nil || port <= 0 || port > 65535 {
				return errors.New("invalid OTLP collector port")
			}
		}
	}
	if c.Settings["KAEDE_REQUEST_LOGS_ENABLED"] == "true" && c.Settings["KAEDE_OBSERVABILITY_ENABLED"] != "true" {
		return errors.New("request logs require bundled monitoring")
	}
	if ns := c.Settings["KAEDE_NAMESPACE"]; ns != "" && !namespaceLabel.MatchString(ns) {
		return errors.New("invalid Kubernetes namespace")
	}
	if mode := c.Settings["KAEDE_FEDERATION_MODE"]; mode != "" && mode != "open" && mode != "allowlist" {
		return errors.New("invalid federation mode")
	}
	if c.ClusterUID != "" && (c.Profile != "production" || !clusterUID.MatchString(c.ClusterUID) || c.Settings["KAEDE_NAMESPACE"] == "") {
		return errors.New("cluster pin requires a production namespace and valid cluster UID")
	}
	if c.Profile != "production" {
		if c.CombinedWorker.Resources != nil || c.CombinedWorker.Placement != nil {
			return errors.New("worker resource budgets and placement require Production")
		}
		for _, pool := range c.Workers {
			if pool.Resources != nil || pool.Placement != nil {
				return errors.New("worker resource budgets and placement require Production")
			}
		}
	}
	if c.PublicTLS && c.Profile != "community" {
		return errors.New("public TLS is only available for Community")
	}
	if len(c.Domain) > 253 || !domain.MatchString(c.Domain) {
		return errors.New("invalid domain")
	}
	refs := map[string]bool{}
	for key, ref := range c.Credentials {
		if catalog.Fields[key] != "secret" || !catalog.Reference.MatchString(ref) || refs[ref] {
			return fmt.Errorf("invalid or duplicate credential reference for %s", key)
		}
		refs[ref] = true
	}
	for _, unit := range []string{"ROWS", "BYTES"} {
		base := "KAEDE_FEDERATION_REPLICA_MAX_" + unit + "_"
		defaults := []int64{20000000, 100000000, 1<<63 - 1}
		min := int64(10000)
		if unit == "BYTES" {
			defaults = []int64{64 << 30, 320 << 30, 1<<63 - 1}
			min = 16 << 20
		}
		for i, suffix := range []string{"PER_GUILD", "PER_ORIGIN", "TOTAL"} {
			key := base + suffix
			value := defaults[i]
			if raw, ok := c.Settings[key]; ok {
				value, _ = strconv.ParseInt(raw, 10, 64)
			}
			if value < min {
				return fmt.Errorf("%s is below the minimum or narrower limit", paths[key])
			}
			min = value
		}
	}
	if err := c.validatePublic(); err != nil {
		return err
	}
	if c.Scanners["photodna"].Mode == "dedicated" {
		if c.Settings["KAEDE_PHOTODNA_ENABLED"] != "true" || c.Settings["PHOTODNA_EDGEHASHGENERATOR"] == "" || c.Credentials["KAEDE_PHOTODNA_SCANNER_TOKEN"] == "" || c.Credentials["KAEDE_PHOTODNA_SUBSCRIPTION_KEY"] == "" {
			return errors.New("dedicated scanner requires PhotoDNA, SDK, subscription and scanner credentials")
		}
	}
	if len(c.Workers) > 0 {
		optional := map[string]string{"push": "KAEDE_PUSH_ENABLED", "search": "KAEDE_SEARCH_ENABLED", "voice": "KAEDE_VOICE_ENABLED", "background-removal": "KAEDE_MEDIA_STICKER_BACKGROUND_REMOVAL_ENABLED"}
		if c.Settings["KAEDE_PUSH_RELAY_ENABLED"] != "false" || c.Settings["KAEDE_PUSH_RELAY_SERVICE_ENABLED"] == "true" {
			delete(optional, "push")
		}
		assigned := map[string]bool{}
		for _, p := range c.Workers {
			for _, r := range p.Roles {
				assigned[r] = true
			}
		}
		for _, r := range roleNames {
			if !assigned[r] && (optional[r] == "" || c.Settings[optional[r]] == "true") {
				return fmt.Errorf("worker role %s is missing", r)
			}
		}
	}
	return nil
}
func child(node *yaml.Node, key string) *yaml.Node {
	for i := 0; i < len(node.Content); i += 2 {
		if node.Content[i].Value == key {
			return node.Content[i+1]
		}
	}
	return nil
}
func str(v string) *yaml.Node { return &yaml.Node{Kind: yaml.ScalarNode, Tag: "!!str", Value: v} }
func put(doc *yaml.Node, path string, val *yaml.Node) {
	key, rest, more := strings.Cut(path, ".")
	n := child(doc, key)
	if n == nil {
		n = &yaml.Node{Kind: yaml.MappingNode, Tag: "!!map"}
		doc.Content = append(doc.Content, str(key), n)
	}
	if more {
		put(n, rest, val)
		return
	}
	val.HeadComment = n.HeadComment
	val.LineComment = n.LineComment
	val.FootComment = n.FootComment
	*n = *val
}
func (c *Config) Set(path, raw string) error {
	return c.SetFields(map[string]string{path: raw})
}
func encode(doc *yaml.Node) ([]byte, error) {
	var buf bytes.Buffer
	e := yaml.NewEncoder(&buf)
	e.SetIndent(2)
	if err := e.Encode(doc); err != nil {
		return nil, err
	}
	return buf.Bytes(), e.Close()
}
func (c *Config) YAML() ([]byte, error) { return encode(c.doc) }

type object = map[string]any

func group() object {
	return object{"type": "object", "additionalProperties": false, "properties": object{}}
}
func Schema() ([]byte, error) {
	root := group()
	root["$schema"] = "https://json-schema.org/draft/2020-12/schema"
	root["required"] = []string{"version", "profile", "domain"}
	for p, f := range fields {
		keys := strings.Split(p, ".")
		o := root
		for _, key := range keys[:len(keys)-1] {
			props := o["properties"].(object)
			if props[key] == nil {
				props[key] = group()
			}
			o = props[key].(object)
		}
		leaf := object{"type": f.kind}
		if f.kind == "integer" {
			if min, ok := catalog.Bounds[f.key]["ge"]; ok {
				leaf["minimum"] = min
			}
			if max, ok := catalog.Bounds[f.key]["le"]; ok {
				leaf["maximum"] = max
			}
		}
		switch f.kind {
		case "size":
			leaf = object{"type": "string", "pattern": size.String()}
		case "secret":
			leaf = object{"type": "string", "pattern": catalog.Reference.String()}
		}
		switch p {
		case "version":
			leaf["const"] = 1
		case "combined_worker.replicas", "combined_worker.concurrency":
			leaf["minimum"] = 1
			leaf["maximum"] = 2147483647
		case "profile":
			leaf["enum"] = []string{"community", "development", "production"}
		case "domain":
			leaf["pattern"] = domain.String()
		}
		o["properties"].(object)[keys[len(keys)-1]] = leaf
	}
	combined := root["properties"].(object)["combined_worker"].(object)["properties"].(object)
	combined["resources"] = workerResourceSchema()
	combined["placement"] = workerPlacementSchema()
	root["not"] = object{"required": []string{"workers", "combined_worker"}}
	count := object{"type": "integer", "minimum": 1}
	root["properties"].(object)["workers"] = object{"type": "object", "propertyNames": object{"pattern": poolName.String()}, "additionalProperties": object{"type": "object", "required": []string{"replicas", "roles"}, "additionalProperties": false, "properties": object{"roles": object{"type": "array", "items": object{"enum": roleNames}, "uniqueItems": true, "minItems": 1}, "replicas": count, "concurrency": count, "resources": workerResourceSchema(), "placement": workerPlacementSchema()}}}
	root["properties"].(object)["scanners"] = object{"type": "object", "additionalProperties": false, "properties": object{
		"clamav":   object{"type": "object", "additionalProperties": false, "properties": object{"replicas": count}},
		"photodna": object{"type": "object", "additionalProperties": false, "properties": object{"mode": object{"enum": []string{"embedded", "dedicated"}}, "replicas": count}},
	}}
	return json.MarshalIndent(root, "", "  ")
}

func (c *Config) scanners(n *yaml.Node) error {
	if n.Kind != yaml.MappingNode {
		return invalid(n, "scanners")
	}
	c.Scanners = map[string]Scanner{}
	for i := 0; i < len(n.Content); i += 2 {
		name, o := n.Content[i].Value, n.Content[i+1]
		if (name != "clamav" && name != "photodna") || o.Kind != yaml.MappingNode {
			return invalid(o, "scanner")
		}
		s := Scanner{Replicas: 1}
		for j := 0; j < len(o.Content); j += 2 {
			field, v := o.Content[j].Value, o.Content[j+1]
			switch field {
			case "mode":
				if name != "photodna" || v.Tag != "!!str" || (v.Value != "dedicated" && v.Value != "embedded") {
					return invalid(v, "scanner mode")
				}
				s.Mode = v.Value
			case "replicas":
				raw, ok := scalar(v, "integer")
				value, err := strconv.Atoi(raw)
				if !ok || err != nil || value < 1 {
					return invalid(v, "scanner replicas")
				}
				s.Replicas = value
			default:
				return invalid(v, "scanner field")
			}
		}
		if name == "photodna" && s.Mode != "dedicated" && s.Replicas > 1 {
			return invalid(o, "embedded scanner replicas")
		}
		c.Scanners[name] = s
	}
	return nil
}

// ReplicaPreviewArgs sends a complete draft. The backend supplies defaults
// for omitted limits, independent of the running deployment's environment.
func (c *Config) ReplicaPreviewArgs() ([]string, error) {
	args := []string{"replica-usage", "--draft-limits"}
	for _, field := range []struct{ key, flag string }{
		{"KAEDE_FEDERATION_REPLICA_MAX_BYTES_PER_GUILD", "--guild-bytes"},
		{"KAEDE_FEDERATION_REPLICA_MAX_BYTES_PER_ORIGIN", "--origin-bytes"},
		{"KAEDE_FEDERATION_REPLICA_MAX_BYTES_TOTAL", "--total-bytes"},
		{"KAEDE_FEDERATION_REPLICA_MAX_ROWS_PER_GUILD", "--guild-rows"},
		{"KAEDE_FEDERATION_REPLICA_MAX_ROWS_PER_ORIGIN", "--origin-rows"},
		{"KAEDE_FEDERATION_REPLICA_MAX_ROWS_TOTAL", "--total-rows"},
		{"KAEDE_MEDIA_REMOTE_CACHE_BYTES", "--remote-media-bytes"},
	} {
		value, ok := c.Settings[field.key]
		if !ok {
			continue
		}
		n, err := strconv.ParseInt(value, 10, 64)
		if err != nil || n < 1 {
			return nil, errors.New("invalid replica capacity")
		}
		args = append(args, field.flag, strconv.FormatInt(n, 10))
	}
	return args, nil
}
