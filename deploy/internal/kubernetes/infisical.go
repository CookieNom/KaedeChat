package kubernetes

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"reflect"
	"regexp"
	"sort"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/infra"
)

// Infisical uses immutable, independently permissioned folders. Neither
// operator authentication material nor secret values belong in this file.
type Infisical struct {
	Version           int               `json:"version"`
	ClusterUID        string            `json:"cluster_uid"`
	Namespace         string            `json:"namespace"`
	Auth              string            `json:"auth"`
	Project           string            `json:"project_id"`
	Environment       string            `json:"environment"`
	Folder            string            `json:"folder"`
	OperatorNamespace string            `json:"operator_namespace"`
	OperatorName      string            `json:"operator_name"`
	OperatorVersion   string            `json:"operator_version"`
	Revisions         map[string]string `json:"revisions"`
}
type SyncStatus struct {
	Role     string   `json:"role"`
	Keys     []string `json:"keys"`
	Revision string   `json:"revision"`
	State    string   `json:"state"`
}
type binding struct {
	status   SyncStatus
	expected map[string]string
	cr       Object
	target   string
}

const syncResource = "infisicalstaticsecrets.secrets.infisical.com"
const syncAPI = "secrets.infisical.com/v1beta1"

var folder = regexp.MustCompile(`^(/[a-zA-Z0-9_-]+)+$`)
var projectID = regexp.MustCompile(`^[a-zA-Z0-9-]{1,128}$`)
var operatorVersion = regexp.MustCompile(`^v?0\.(1[1-9]|[2-9][0-9])\.[0-9]+$`)

func LoadInfisical(path string) (Infisical, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return Infisical{}, errors.New("cannot read Infisical folder mapping")
	}
	return DecodeInfisical(data)
}

func DecodeInfisical(data []byte) (Infisical, error) {
	var s Infisical
	if infra.Decode(data, &s) != nil {
		return s, errors.New("invalid Infisical folder mapping")
	}
	return s, s.validate()
}
func (s Infisical) validate() error {
	if s.Version != 1 || s.ClusterUID == "" || !label.MatchString(s.Namespace) || !label.MatchString(s.Auth) || !label.MatchString(s.Environment) || !projectID.MatchString(s.Project) || !folder.MatchString(s.Folder) || !label.MatchString(s.OperatorNamespace) || !label.MatchString(s.OperatorName) || !operatorVersion.MatchString(s.OperatorVersion) {
		return errors.New("provide a pinned v1beta1 operator, cluster, namespace, authentication reference and dedicated Infisical folder")
	}
	return nil
}

func (s Infisical) binding(role string, expected map[string]string) (binding, error) {
	rev := s.Revisions[role]
	if !label.MatchString(role) || !projectID.MatchString(rev) || len(expected) == 0 {
		return binding{}, fmt.Errorf("provide a valid isolated folder revision for %s", role)
	}
	var keys []string
	for key := range expected {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	// Both the folder and destination are revision-specific. The old target
	// continues to be consumed until a separately reviewed deployment switches.
	path := s.Folder + "/" + role + "/" + rev
	pin, _ := json.Marshal([]string{s.ClusterUID, s.Namespace, s.Auth, s.Project, s.Environment, path, s.OperatorVersion})
	name := fmt.Sprintf("kaede-sync-%x", sha256.Sum256(pin))[:39]
	cr := Object{
		"apiVersion": syncAPI, "kind": "InfisicalStaticSecret",
		"metadata": Object{"namespace": s.Namespace, "name": name, "labels": Object{"kaede.chat/credential-role": role, "kaede.chat/operator-version": s.OperatorVersion}},
		"spec": Object{
			"syncOptions":      Object{"refreshInterval": "5m", "instantUpdates": false},
			"infisicalAuthRef": Object{"name": s.Auth, "namespace": s.Namespace},
			"sources":          []Object{{"projectId": s.Project, "environmentSlug": s.Environment, "secretPath": path}},
			"targets":          []Object{{"name": name, "namespace": s.Namespace, "kind": "Secret", "creationPolicy": "Owner"}},
		},
	}
	return binding{SyncStatus{Role: role, Revision: rev, Keys: keys, State: "missing"}, expected, cr, name}, nil
}

// bind consumes a fresh renderer inventory. Native application Secret objects
// are removed entirely. Third-party services retain their native interfaces.
func (s Infisical) bind(items []Object) ([]Object, []binding, error) {
	if err := s.validate(); err != nil {
		return nil, nil, err
	}
	data := map[string]map[string]string{}
	for _, item := range items {
		if item["kind"] == "Secret" {
			name := item["metadata"].(Object)["name"].(string)
			data[name], _ = item["data"].(map[string]string)
		}
	}
	var bindings []binding
	managed := map[string]bool{}
	for _, item := range items {
		switch item["kind"] {
		case "Job", "Deployment", "StatefulSet":
		default:
			continue
		}
		meta := item["metadata"].(Object)
		if meta["namespace"] != s.Namespace {
			return nil, nil, errors.New("wrong credential namespace")
		}
		role := meta["name"].(string)
		pod := item["spec"].(Object)["template"].(Object)["spec"].(Object)
		volumes, _ := pod["volumes"].([]Object)
		for _, v := range volumes {
			if v["name"] != "credentials" {
				continue
			}
			src, _ := v["secret"].(Object)
			native, _ := src["secretName"].(string)
			if !strings.HasPrefix(native, role+"-credentials-") || managed[native] {
				return nil, nil, errors.New("credential volume not scoped to its service")
			}
			b, err := s.binding(role, data[native])
			if err != nil {
				return nil, nil, err
			}
			if _, exists := data[b.target]; exists {
				return nil, nil, errors.New("conflicting native and operator credential writers")
			}
			managed[native] = true
			src["secretName"] = b.target
			// Even an accidental later folder expansion must not project a new
			// credential into already running workloads.
			var projection []Object
			for _, key := range b.status.Keys {
				projection = append(projection, Object{"key": key, "path": key})
			}
			src["items"] = projection
			bindings = append(bindings, b)
		}
	}
	if len(bindings) == 0 || len(bindings) != len(s.Revisions) {
		return nil, nil, errors.New("folder revisions must match the current set of credential-consuming roles")
	}
	var result []Object
	for _, item := range items {
		if item["kind"] == "Secret" && managed[item["metadata"].(Object)["name"].(string)] {
			continue
		}
		result = append(result, item)
	}
	sort.Slice(bindings, func(i, j int) bool { return bindings[i].status.Role < bindings[j].status.Role })
	return result, bindings, nil
}

func (c *Client) checkBinding(ctx context.Context, b binding) (string, error) {
	var existing Object
	found, err := c.get(ctx, syncResource, b.target, &existing)
	if err != nil {
		return "", err
	}
	var secret struct {
		Metadata struct {
			DeletionTimestamp string
			OwnerReferences   []struct {
				APIVersion, Kind, Name, UID string
				Controller                  bool
			}
		}
		Data map[string]string
	}
	hasSecret, err := c.get(ctx, "secret", b.target, &secret)
	if err != nil {
		return "", err
	}
	conflict := fmt.Errorf("credential ownership or sync policy conflict for %s", b.status.Role)
	if !found {
		if hasSecret {
			return "", conflict
		}
		return "missing", nil
	}
	raw, _ := json.Marshal(b.cr)
	var desired Object
	// Allow server metadata and status, but no extra sync instructions.
	// The cached Secret may predate a folder or template change.
	if json.Unmarshal(raw, &desired) != nil || !projected(desired, existing) ||
		!reflect.DeepEqual(desired["spec"], existing["spec"]) {
		return "", conflict
	}
	meta, _ := existing["metadata"].(Object)
	uid, _ := meta["uid"].(string)
	if uid == "" || meta["deletionTimestamp"] != nil || secret.Metadata.DeletionTimestamp != "" {
		return "", conflict
	}
	if !hasSecret {
		return "pending", nil
	}
	if len(secret.Metadata.OwnerReferences) != 1 {
		return "", conflict
	}
	owner := secret.Metadata.OwnerReferences[0]
	if owner.APIVersion != syncAPI || owner.Kind != "InfisicalStaticSecret" || owner.Name != b.target || owner.UID != uid || !owner.Controller {
		return "", conflict
	}
	if !maps.Equal(b.expected, secret.Data) {
		return "mismatch", nil
	}
	return "ready", nil
}

func (c *Client) verifyBindings(ctx context.Context, role string) error {
	for _, b := range c.bindings {
		if role != "" && b.status.Role != role {
			continue
		}
		state, err := c.checkBinding(ctx, b)
		if err != nil {
			return err
		}
		if state != "ready" {
			return fmt.Errorf("credential revision for %s is %s, inspect secrets sync before rolling out", b.status.Role, state)
		}
	}
	return nil
}

// BindInfisical never writes to the operator or the Kubernetes Secret. Existing
// synchronized credentials remain usable during a provider outage.
func (c *Client) BindInfisical(ctx context.Context, s Infisical, items []Object) ([]Object, error) {
	if s.ClusterUID != c.target.ClusterUID || s.Namespace != c.target.Namespace {
		return nil, errors.New("Infisical mapping does not match the pinned cluster")
	}
	if err := c.verify(ctx); err != nil {
		return nil, err
	}
	result, bindings, err := s.bind(items)
	if err != nil {
		return nil, err
	}
	c.bindings = bindings
	if err = c.verifyBindings(ctx, ""); err != nil {
		return nil, err
	}
	return result, nil
}
func (c *Client) Sync(ctx context.Context, s Infisical, items []Object, apply bool) ([]SyncStatus, error) {
	if s.ClusterUID != c.target.ClusterUID || s.Namespace != c.target.Namespace {
		return nil, errors.New("Infisical mapping does not match the pinned cluster")
	}
	_, bindings, err := s.bind(items)
	if err != nil {
		return nil, err
	}
	var report []SyncStatus
	check := func(ctx context.Context) error {
		if err := c.verify(ctx); err != nil {
			return err
		}
		for i, b := range bindings {
			state, err := c.checkBinding(ctx, b)
			if err != nil {
				return err
			}
			bindings[i].status.State = state
			if apply && state == "mismatch" {
				return fmt.Errorf("credential mismatch for %s, provision a new folder revision", b.status.Role)
			}
		}
		if apply {
			raw, err := c.run(ctx, nil, "get", "deployment", s.OperatorName, "--namespace="+s.OperatorNamespace, "-o", "json")
			var operator observedItem
			if err != nil || json.Unmarshal(raw, &operator) != nil || operator.Metadata.DeletionTimestamp != "" ||
				!operator.ready("Available") || operator.controllerVersion("infisical-secrets-operator", "kubernetes-operator") != strings.TrimPrefix(s.OperatorVersion, "v") {
				return errors.New("pinned Infisical operator unavailable")
			}
			var auth observedItem
			if found, err := c.get(ctx, "infisicalauths.secrets.infisical.com", s.Auth, &auth); err != nil || !found || auth.Metadata.DeletionTimestamp != "" {
				return errors.New("Infisical authentication reference unavailable")
			}
		}
		for _, b := range bindings {
			if apply && b.status.State == "missing" {
				if err := c.write(ctx, "create", b.cr); err != nil {
					return err
				}
				b.status.State = "pending"
			}
			report = append(report, b.status)
		}
		return nil
	}
	if apply {
		err = c.WithLease(ctx, check)
	} else {
		err = check(ctx)
	}
	return report, err
}
