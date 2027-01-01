// Package development preserves Tilt's per-checkout k3d identities. It only
// reads disposable fixtures or a development environment explicitly selected
// for this checkout. It never selects a production configuration.
package development

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/CookieNom/KaedeChat/deploy"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/legacy"
	"github.com/CookieNom/KaedeChat/deploy/internal/render"
)

type object = map[string]any
type Checkout struct {
	Root       string   `json:"-"`
	Cluster    string   `json:"cluster"`
	Context    string   `json:"context"`
	Namespaces []string `json:"namespaces"`
}

func Open(root string, pair bool) (Checkout, error) {
	path, err := filepath.Abs(root)
	if err != nil {
		return Checkout{}, err
	}
	path, err = filepath.EvalSymlinks(path)
	if err != nil {
		return Checkout{}, err
	}
	for _, name := range []string{"Tiltfile", "deploy/.env.schema"} {
		info, e := os.Stat(filepath.Join(path, name))
		if e != nil || !info.Mode().IsRegular() {
			return Checkout{}, errors.New("run from the root of this development checkout")
		}
	}
	digest, err := legacy.Digest(path)
	if err != nil {
		return Checkout{}, err
	}
	prefix, names := "kaede-dev-", []string{"kaede-dev"}
	if pair {
		prefix = "kaede-federation-"
		names = []string{"kaede-alpha", "kaede-beta"}
	}
	cluster := prefix + digest[:8]
	return Checkout{path, cluster, "k3d-" + cluster, names}, nil
}

func values(path string) (map[string]string, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	return config.LegacyValues(data)
}

func (c Checkout) environment(ns, env string) (map[string]string, error) {
	base, err := values(filepath.Join(c.Root, "deploy/.env.schema"))
	if err != nil {
		return nil, err
	}
	port := 28081
	if raw, ok := os.LookupEnv("DEV_HTTP_PORT"); ok {
		port, err = strconv.Atoi(raw)
		if err != nil || port < 1 || port+1+(len(c.Namespaces)-1)*100 > 65535 {
			return nil, errors.New("invalid development port range")
		}
	}
	if ns == "kaede-dev" {
		if env == "" {
			env = os.Getenv("ENV_FILE")
		}
		if env == "" {
			env = ".env"
		}
		if !filepath.IsAbs(env) {
			env = filepath.Join(c.Root, env)
		}
		if info, e := os.Stat(env); e == nil {
			if !info.Mode().IsRegular() {
				return nil, errors.New("select a regular development environment file")
			}
			// Never fill missing operator credentials from the fixture.
			return values(env)
		} else if !os.IsNotExist(e) {
			return nil, e
		}
		maps.Copy(base, map[string]string{
			"KAEDE_DOMAIN": "dev.localhost", "KAEDE_ENVIRONMENT": "development",
			"KAEDE_CADDY_HOST_PORT": "28081", "KAEDE_API_HOST_PORT": "28082",
			"KAEDE_MEDIA_SCAN_ENABLED": "false", "KAEDE_VOICE_ENABLED": "false",
			"KAEDE_SEARCH_ENABLED": "false", "KAEDE_PUSH_RELAY_ENABLED": "false",
		})
	} else {
		name, peer := "alpha", "beta"
		if ns == "kaede-beta" {
			name, peer = "beta", "alpha"
			port += 100
		}
		base["KAEDE_MEDIA_SCAN_ENABLED"] = "false"
		base["KAEDE_PUSH_RELAY_ENABLED"] = "false"
		override, e := values(filepath.Join(c.Root, "deploy/.env."+name))
		if e != nil {
			return nil, e
		}
		maps.Copy(base, override)
		for _, key := range []string{"KAEDE_DATABASE_URL", "KAEDE_DRAGONFLY_URL", "KAEDE_MEDIA_S3_ENDPOINT", "KAEDE_SEARCH_URL"} {
			base[key] = strings.ReplaceAll(base[key], name+"-", "")
		}
		peers, _ := legacy.Marshal(map[string]string{peer + ".localhost": "http://api.kaede-" + peer + ".svc.cluster.local:8000"})
		base["KAEDE_FEDERATION_PEER_OVERRIDES"] = string(peers)
		base["KAEDE_DRAGONFLY_URL"] = "redis://:schema-validation-dragonfly-secret@dragonfly:6379/0"
		base["KAEDE_EDGE_SECRET"] = "kaede-validation-edge-secret-0001"
	}
	base["KAEDE_APP_URL"] = fmt.Sprintf("http://%s:%d", base["KAEDE_DOMAIN"], port)
	base["KAEDE_MEDIA_PUBLIC_BASE_URL"] = fmt.Sprintf("http://media.%s:%d", base["KAEDE_DOMAIN"], port)
	return base, nil
}

func (c Checkout) Render(env string, reload, cnpg bool, retain []string) (object, error) {
	var items []object
	for _, ns := range c.Namespaces {
		v, err := c.environment(ns, env)
		if err != nil {
			return nil, err
		}
		if cnpg {
			if err = useWriter(v); err != nil {
				return nil, err
			}
		}
		doc, err := render.Kubernetes(v, render.Options{Namespace: ns, Development: true, K3D: true, DisableReload: !reload})
		if err != nil {
			return nil, err
		}
		resources := doc["items"].([]object)
		if cnpg {
			resources, err = managedDatabase(ns, v, resources, slices.Contains(retain, ns))
			if err != nil {
				return nil, err
			}
		}
		items = append(items, resources...)
	}
	return object{"apiVersion": "v1", "kind": "List", "items": items}, nil
}

func vendorImages() (map[string]string, error) {
	data, err := deploy.Assets.ReadFile("server-images.json")
	var images map[string]string
	if err != nil || json.Unmarshal(data, &images) != nil || len(images) == 0 {
		return nil, errors.New("missing server image pins")
	}
	return images, nil
}

// Acceptance receives only explicit synthetic values from check.py, never
// credentials from the caller's environment or the checkout.
func Acceptance(in io.Reader) (object, error) {
	var request struct {
		Namespace, Backend, ClamAV string
		Values                     map[string]string
	}
	d := json.NewDecoder(io.LimitReader(in, 8<<20))
	d.DisallowUnknownFields()
	if d.Decode(&request) != nil || d.Decode(new(any)) != io.EOF || request.Values == nil || request.Backend == "" {
		return nil, errors.New("invalid acceptance fixture")
	}
	// Exercise the release's vendor images with the locally built application.
	images, err := vendorImages()
	if err != nil {
		return nil, err
	}
	images["backend"] = request.Backend
	images["frontend"] = "kaede-frontend:development"
	images["clamav"] = cmp.Or(request.ClamAV, "kaede-clamav:development")
	return render.Kubernetes(request.Values, render.Options{
		Namespace: request.Namespace, Backend: request.Backend, Images: images,
		Development: true, DisableReload: true,
	})
}

func (c Checkout) verify(ctx context.Context) error {
	raw, err := exec.CommandContext(ctx, "kubectl", "config", "current-context").Output()
	if err != nil || strings.TrimSpace(string(raw)) != c.Context {
		return errors.New("wrong Kubernetes context for this development checkout")
	}
	return nil
}

var reference = regexp.MustCompile(`^(docker.io/(library/)?)?kaede-(backend|frontend|clamav):[A-Za-z0-9_.-]{1,128}$`)

func (c Checkout) Build(ctx context.Context, service, ref string, log io.Writer) error {
	m := reference.FindStringSubmatch(ref)
	if m == nil || service != m[3] {
		return errors.New("build-image requires a matching Tilt EXPECTED_REF and service")
	}
	if err := c.verify(ctx); err != nil {
		return err
	}
	run := func(command string, args ...string) error {
		cmd := exec.CommandContext(ctx, command, args...)
		cmd.Stdout, cmd.Stderr = log, log
		return cmd.Run()
	}
	build := []string{"build", "-t", ref}
	if service == "clamav" {
		build = append(build, filepath.Join(c.Root, "deploy", "clamav"))
	} else {
		build = append(build, "--target", "development", filepath.Join(c.Root, service))
	}
	if err := run("docker", build...); err != nil {
		return err
	}
	for attempt := 0; attempt < 3; attempt++ {
		if err := c.verify(ctx); err != nil {
			return err
		}
		if run("k3d", "image", "import", "--mode", "direct", "--cluster", c.Cluster, ref) == nil && exec.CommandContext(ctx, "docker", "exec", "k3d-"+c.Cluster+"-server-0", "crictl", "inspecti", ref).Run() == nil {
			return nil
		}
		if attempt == 2 {
			break
		}
		delay := time.Duration(attempt+1) * 5 * time.Second
		fmt.Fprintf(log, "Image import or verification failed. Retrying in %s.\n", delay)
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(delay):
		}
	}
	return errors.New("development image import failed after three attempts")
}
