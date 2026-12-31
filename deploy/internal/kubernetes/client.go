// Package kubernetes talks to an explicitly selected cluster through kubectl.
package kubernetes

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/netip"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/render"
)

// Target is compatible with the pinned identity in .kaede-kubernetes.json.
type Target struct {
	Bundled    *render.Bundled `json:"bundled,omitempty"`
	Kubeconfig string          `json:"kubeconfig"`
	Context    string          `json:"context"`
	Namespace  string          `json:"namespace"`
	ClusterUID string          `json:"cluster_uid"`
}

type Client struct {
	platformWarning  string
	capturePrimary   *databasePrimary
	admit            func(context.Context, []byte) (admissionResult, error)
	bindings         []binding
	previousBindings []binding
	target           Target
	run              func(context.Context, []byte, ...string) ([]byte, error)
}

var label = regexp.MustCompile(`^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$`)

func Connect(ctx context.Context, t Target) (*Client, error) {
	if !filepath.IsAbs(t.Kubeconfig) || t.Context == "" || t.ClusterUID == "" || !label.MatchString(t.Namespace) {
		return nil, errors.New("provide an absolute kubeconfig, context, namespace and cluster UID")
	}
	c := &Client{target: t}
	base := []string{"--kubeconfig=" + t.Kubeconfig, "--context=" + t.Context, "--namespace=" + t.Namespace, "--request-timeout=25s"}
	c.admit = func(ctx context.Context, pod []byte) (admissionResult, error) {
		op, cancel := context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
		return dryRunAdmission(op, base, pod)
	}
	c.run = func(ctx context.Context, data []byte, args ...string) ([]byte, error) {
		timeout := 30 * time.Second
		flags := base
		// Owner notices acquire a Snowflake slot. Activation alone waits a
		// full 60-second quarantine, even when the broker is healthy.
		if len(args) == 6 && args[0] == "exec" && args[5] == "notify-update" {
			timeout = 3 * time.Minute
			flags = append(append([]string{}, base[:len(base)-1]...), "--request-timeout=175s")
		}
		ctx, cancel := context.WithTimeout(ctx, timeout)
		defer cancel()
		cmd := exec.CommandContext(ctx, "kubectl", append(flags, args...)...)
		cmd.Stdin = bytes.NewReader(data)
		out, err := cmd.Output()
		// kubectl can include values and raw manifests in either stream.
		if err != nil {
			diagnostic := len(args) == 5 && args[3] == "kaede"
			replica := len(args) == 7 && args[3] == "env" && args[5] == "kaede" && args[6] == "scanner-status"
			if (diagnostic || replica) && args[0] == "exec" && args[1] == "deployment/api" && args[2] == "--" && json.Valid(out) {
				return out, errors.New("application diagnostic failed")
			}
			var exit *exec.ExitError
			if errors.As(err, &exit) {
				if denied := deniedResource.FindSubmatch(exit.Stderr); denied != nil {
					return nil, errors.New("Kubernetes permission denied: " + string(denied[1]) + " " + string(denied[2]))
				}
			}
			return nil, errors.New("kubectl request failed, check context, connectivity and permissions")
		}
		return out, nil
	}
	if err := c.verify(ctx); err != nil {
		return nil, err
	}
	return c, nil
}

// Extract only RBAC verb and resource. Never echo the user, object or manifest.
var deniedResource = regexp.MustCompile(`is forbidden: User "[^"\r\n]+" cannot (get|list|watch|create|update|patch|delete|deletecollection) resource "([a-z][a-z0-9.-]*(?:/[a-z][a-z0-9.-]*)?)" in API group "`)

func (c *Client) verify(ctx context.Context) error {
	result, err := c.run(ctx, nil, "get", "namespace", "kube-system", "-o", "jsonpath={.metadata.uid}")
	if err != nil {
		return err
	}
	if string(result) != c.target.ClusterUID {
		return errClusterChanged
	}
	return nil
}

func (c *Client) get(ctx context.Context, kind, name string, dst any) (bool, error) {
	raw, err := c.run(ctx, nil, "get", kind, name, "--ignore-not-found", "-o", "json")
	if err != nil || len(raw) == 0 {
		return false, err
	}
	if json.Unmarshal(raw, dst) != nil {
		return false, errors.New("invalid Kubernetes resource response")
	}
	return true, nil
}

func (c *Client) Release(ctx context.Context) (map[string]string, error) {
	var cm struct{ Data map[string]string }
	exists, err := c.get(ctx, "configmap", "kaede-release", &cm)
	if err != nil || !exists {
		return nil, err
	}
	for _, key := range []string{"revision", "schema", "infrastructure", "migration_manifest", "backend", "frontend"} {
		if cm.Data[key] == "" {
			return nil, errors.New("incomplete release record, reconcile under maintenance")
		}
	}
	return cm.Data, nil
}

func OpenTarget(ctx context.Context, path string) (*Client, error) {
	abs, err := filepath.Abs(path)
	if err != nil {
		return nil, err
	}
	data, err := os.ReadFile(abs)
	if err != nil {
		return nil, err
	}
	var t Target
	if json.Unmarshal(data, &t) != nil {
		return nil, errors.New("invalid Kubernetes target")
	}
	if !filepath.IsAbs(t.Kubeconfig) && t.Kubeconfig != "" {
		t.Kubeconfig = filepath.Join(filepath.Dir(abs), t.Kubeconfig)
	}
	return Connect(ctx, t)
}

func (c *Client) Target() Target { return c.target }

// Identity binds the local operation journal to the same namespace even when
// the operator moves the kubeconfig or renames the context.
func (c *Client) Identity() string { return c.target.ClusterUID + "/" + c.target.Namespace }

func (c *Client) Ready(ctx context.Context) bool {
	return c.transitionSourceReady(ctx, false)
}

// Only an explicit rollback may replace an unready API. Reject ambiguous
// state and intentional scale-downs even during recovery.
func (c *Client) transitionSourceReady(ctx context.Context, rollback bool) bool {
	if c.verify(ctx) != nil {
		return false
	}
	var api struct {
		Metadata struct{ Generation int64 }
		Spec     struct{ Replicas int }
		Status   struct {
			ObservedGeneration int64
			ReadyReplicas      int
		}
	}
	ok, err := c.get(ctx, "deployment", "api", &api)
	if err != nil || !ok || api.Status.ObservedGeneration < api.Metadata.Generation {
		return false
	}
	if rollback {
		return api.Metadata.Generation > 0 && api.Spec.Replicas > 0
	}
	return api.Status.ReadyReplicas > 0
}

func (c *Client) Probe(ctx context.Context, name string) (json.RawMessage, error) {
	switch name {
	case "replica-usage", "worker-status", "scanner-status", "search-status", "monitoring-status":
	default:
		return nil, errors.New("unknown diagnostic")
	}
	if err := c.verify(ctx); err != nil {
		return nil, err
	}
	data, err := c.run(ctx, nil, "exec", "deployment/api", "--", "kaede", name)
	if len(data) > 8<<20 || !json.Valid(data) {
		return nil, errors.New("diagnostic unavailable")
	}
	if name == "scanner-status" && err == nil {
		return c.scannerReplicas(ctx, data)
	}
	return data, err
}

// The Service can route both checks to one healthy daemon. Each HA replica
// has an independent database and updater. Check them from the API as well.
func (c *Client) scannerReplicas(ctx context.Context, service json.RawMessage) (json.RawMessage, error) {
	var sts struct {
		Metadata struct{ UID string }
		Spec     struct{ Replicas int }
	}
	ok, err := c.get(ctx, "statefulset", "clamav", &sts)
	if err != nil {
		return nil, err
	}
	if !ok || sts.Spec.Replicas <= 1 {
		return service, nil
	}
	for i := 0; i < sts.Spec.Replicas; i++ {
		name := "clamav-" + strconv.Itoa(i)
		var pod struct {
			Metadata struct {
				OwnerReferences []struct {
					UID        string
					Controller bool
				}
			}
			Status struct{ PodIP string }
		}
		ok, err := c.get(ctx, "pod", name, &pod)
		if err != nil {
			return nil, err
		}
		owned := false
		for _, ref := range pod.Metadata.OwnerReferences {
			if ref.Controller && ref.UID != "" && ref.UID == sts.Metadata.UID {
				owned = true
			}
		}
		ip, err := netip.ParseAddr(pod.Status.PodIP)
		if !ok || !owned || err != nil {
			return nil, errors.New(name + " is unavailable")
		}
		data, err := c.run(ctx, nil, "exec", "deployment/api", "--", "env", "KAEDE_MEDIA_CLAMAV_HOST="+ip.String(), "kaede", "scanner-status")
		var report struct {
			Ready      bool
			Signatures string
		}
		if len(data) > 8<<20 || json.Unmarshal(data, &report) != nil {
			return nil, errors.New(name + " diagnostic unavailable")
		}
		if err != nil || !report.Ready || report.Signatures != "fresh" {
			return data, errors.New(name + " scanner check failed")
		}
	}
	return service, nil
}

func (c *Client) PreviewReplicas(ctx context.Context, draft *config.Config) (json.RawMessage, error) {
	args, err := draft.ReplicaPreviewArgs()
	if err != nil {
		return nil, err
	}
	if err = c.verify(ctx); err != nil {
		return nil, err
	}
	data, err := c.run(ctx, nil, append([]string{"exec", "deployment/api", "--", "kaede"}, args...)...)
	return data, err
}
