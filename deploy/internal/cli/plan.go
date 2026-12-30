package cli

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"sort"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/adoption"
	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/CookieNom/KaedeChat/deploy/internal/platform"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
	"github.com/CookieNom/KaedeChat/deploy/internal/render"
	"github.com/spf13/cobra"
)

// Set by the native release build.
var installerVersion = "0.0.0"

type targetFlags struct {
	resumeSettings, nativeSecrets                                              bool
	mapping                                                                    string
	subnets, trustedRoot, mirrors                                              string
	manifest, version, local, cluster, namespace, gateway, platform, infisical string
	publicTLS                                                                  bool
	port                                                                       int
}

func (f *targetFlags) bindImages(cmd *cobra.Command) {
	flags := cmd.Flags()
	flags.StringVar(&f.trustedRoot, "trusted-root", "", "independent Sigstore trusted root JSON for disconnected verification")
	flags.StringVar(&f.mirrors, "mirrors", "", "operator-provided image repositories by release role (JSON)")
	flags.StringVar(&f.manifest, "release", "", "path to release.json and its adjacent signature bundle")
	flags.StringVar(&f.version, "server-version", "", "expected server version (X.Y.Z)")
	flags.StringVar(&f.local, "local-images", "", "explicit unsigned image map for local rehearsals")
}

func (f *targetFlags) bind(cmd *cobra.Command) {
	f.bindImages(cmd)
	flags := cmd.Flags()
	flags.StringVar(&f.subnets, "subnet-pool", "", "private IPv4 range for dedicated Compose networks")
	flags.StringVar(&f.infisical, "infisical", "", "pinned Production Infisical operator and role revisions JSON")
	flags.StringVar(&f.platform, "platform", "", "explicit Production platform assessment and topology JSON")
	flags.StringVar(&f.cluster, "cluster", "", "pinned Kubernetes target JSON for live checks")
	flags.StringVar(&f.namespace, "namespace", "", "Kubernetes namespace for offline planning")
	flags.StringVar(&f.gateway, "docker-gateway", "", "private Docker gateway for voice")
	flags.BoolVar(&f.publicTLS, "public-tls", false, "use the public Community TLS edge")
	flags.IntVar(&f.port, "edge-port", 0, "override the Community loopback proxy port")
}

func (f targetFlags) images(ctx context.Context) (map[string]string, error) {
	if f.local != "" {
		if f.manifest != "" || f.version != "" || f.trustedRoot != "" || f.mirrors != "" || f.publicTLS {
			return nil, errors.New("local rehearsal cannot select a signed release or public TLS")
		}
		data, err := os.ReadFile(f.local)
		if err != nil {
			return nil, err
		}
		var images map[string]string
		if json.Unmarshal(data, &images) != nil || images["backend"] == "" || images["frontend"] == "" {
			return nil, errors.New("invalid local image map")
		}
		return images, nil
	}
	m, err := f.signedRelease(ctx)
	if err != nil {
		return nil, err
	}
	return m.Images, nil
}

func (f targetFlags) deploymentImages(ctx context.Context, path string, before *config.Deployment, persist bool) (map[string]string, error) {
	if f.local != "" {
		return f.images(ctx)
	}
	m, err := f.signedRelease(ctx)
	if err != nil {
		return nil, err
	}
	var installed string
	if before != nil {
		installed = before.Version
	}
	if err := release.CheckDeployment(path, installed, m, persist); err != nil {
		return nil, err
	}
	return m.Images, nil
}

func (f targetFlags) signedRelease(ctx context.Context) (*release.Manifest, error) {
	if f.manifest == "" || f.version == "" {
		return nil, errors.New("select --release and --server-version or a local rehearsal with --local-images")
	}
	if err := release.IndependentMirrors(f.mirrors, filepath.Dir(f.manifest)); err != nil {
		return nil, err
	}
	m, err := release.Verify(ctx, f.manifest, f.version, release.Policy{Installer: installerVersion, TrustedRoot: f.trustedRoot})
	if err != nil {
		return nil, err
	}
	schema, err := config.Schema()
	if err != nil {
		return nil, err
	}
	if err = m.VerifyAsset("kaede.schema.json", schema); err != nil {
		return nil, err
	}
	return m, release.Remap(f.mirrors, m)
}

const bundledDatabaseWarning = "Bundled PostgreSQL has no continuous WAL archive or point-in-time recovery. Writes since the last backup can be lost. For a new managed installation, review --platform before deploying."

type workerPlan struct {
	Credentials []string                `json:"credential_references,omitempty"`
	Placement   *config.WorkerPlacement `json:"placement,omitempty"`
	Name        string                  `json:"name"`
	Roles       []string                `json:"roles,omitempty"`
	Replicas    int                     `json:"replicas"`
	Processes   int                     `json:"processes_per_replica"`
	Requests    kubernetes.Object       `json:"requests,omitempty"`
	Limits      kubernetes.Object       `json:"limits,omitempty"`
}

func (p *overview) workers(c *config.Config, items []kubernetes.Object, access roleSet) {
	p.Database = webConnections(c, items)
	pools := map[string]config.Pool{}
	if len(c.Workers) == 0 {
		pools["worker"] = c.CombinedWorker
	}
	for name, pool := range c.Workers {
		pools["worker-"+name] = pool
	}
	for name, pool := range pools {
		w := workerPlan{Name: name, Placement: pool.Placement, Roles: pool.Roles, Replicas: pool.Replicas, Processes: pool.Concurrency}
		for key, role := range access {
			if key == name || strings.HasPrefix(key, "Deployment/"+name+"/") {
				w.Credentials = append(w.Credentials, role.Credentials...)
			}
		}
		slices.Sort(w.Credentials)
		w.Credentials = slices.Compact(w.Credentials)
		// The managed platform can raise replica counts for availability.
		for _, item := range items {
			if item["kind"] != "Deployment" || item["metadata"].(kubernetes.Object)["name"] != name {
				continue
			}
			spec := item["spec"].(kubernetes.Object)
			w.Replicas = spec["replicas"].(int)
			pod := spec["template"].(kubernetes.Object)["spec"].(kubernetes.Object)
			resources := pod["containers"].([]kubernetes.Object)[0]["resources"].(kubernetes.Object)
			w.Requests, _ = resources["requests"].(kubernetes.Object)
			w.Limits, _ = resources["limits"].(kubernetes.Object)
			break
		}
		p.Workers = append(p.Workers, w)
	}
	sort.Slice(p.Workers, func(i, j int) bool { return p.Workers[i].Name < p.Workers[j].Name })
}

type overview struct {
	Database *databasePlan       `json:"postgres_connections,omitempty"`
	Unsaved  bool                `json:"unsaved_edits,omitempty"`
	Workers  []workerPlan        `json:"worker_pools,omitempty"`
	Warning  string              `json:"warning,omitempty"`
	Profile  string              `json:"profile"`
	Revision string              `json:"revision"`
	Verified bool                `json:"signed_release"`
	Live     bool                `json:"live_checked"`
	Services []string            `json:"services"`
	Changes  []kubernetes.Change `json:"changes,omitempty"`
}

func (o *options) preview(ctx context.Context, f targetFlags) (overview, error) {
	var plan overview
	s, err := config.Open(o.path)
	if err != nil {
		return plan, err
	}
	if d, e := config.ReadDeployment(o.path, false); e != nil {
		return plan, e
	} else if adoption.Adopted(d) {
		if f.cluster == "" || f.local != "" || f.manifest != "" || f.version != "" || f.trustedRoot != "" || f.mirrors != "" || f.platform != "" || f.infisical != "" || f.nativeSecrets || d.Revision != s.Revision || s.Modified() {
			return plan, errors.New("use --cluster alone to verify the unchanged adopted release before its first signed upgrade")
		}
		c, e := kubernetes.OpenTarget(ctx, f.cluster)
		if e != nil {
			return plan, e
		}
		services, e := adoption.Check(ctx, o.path, d, c)
		return overview{Profile: d.Profile, Revision: d.Revision, Services: services, Live: true}, e
	}
	f.publicTLS = f.publicTLS || s.Config.PublicTLS
	before, oldSettings, err := o.previousSettings(&f, s)
	if err != nil {
		return plan, err
	}
	images, err := f.deploymentImages(ctx, o.path, before, false)
	if err != nil {
		return plan, err
	}
	plan.Unsaved = s.Modified()
	plan.Profile = s.Config.Profile
	plan.Revision = s.Revision
	plan.Verified = f.local == ""
	if plan.Profile == "community" {
		if f.cluster != "" || f.namespace != "" || f.platform != "" || f.infisical != "" {
			return plan, errors.New("Kubernetes options cannot apply to Community")
		}
		p, err := compose.Plan(s, f.community(o.path, images))
		if err != nil {
			return plan, err
		}
		if before == nil {
			pending, e := config.ReadDeployment(o.path, true)
			if e != nil {
				return plan, e
			}
			if pending != nil {
				target := config.Deployment{Revision: s.Revision, Profile: s.Config.Profile, Version: f.installedVersion(), Project: p.Name, Digest: p.Digest}
				if e = p.CheckInstall(*pending, target); e != nil {
					return plan, e
				}
			}
		}
		if oldSettings != nil {
			previous, e := compose.Plan(oldSettings, f.community(o.path, images))
			if e != nil {
				return plan, e
			}
			if previous.Digest != before.Digest || previous.Name != before.Project {
				return plan, errors.New("previous Compose release mismatch")
			}
			roles, e := p.PreviewChanges(*previous)
			if e != nil {
				return plan, e
			}
			for _, name := range roles {
				if name == "storage-init" {
					plan.Changes = append(plan.Changes, storageVerification())
					continue
				}
				action := "recreate"
				if !slices.Contains(previous.Services, name) {
					action = "start"
				} else if !slices.Contains(p.Services, name) {
					action = "retire"
				}
				plan.Changes = append(plan.Changes, kubernetes.Change{Resource: kubernetes.Resource{Kind: "Service", Name: name}, Action: action})
			}
		}
		plan.Services = p.Services
		plan.workers(s.Config, nil, composeRoles(p.YAML))
		return plan, nil
	}
	client, items, err := f.kubernetes(ctx, s, images)
	if err != nil {
		return plan, err
	}
	plan.workers(s.Config, items, clusterRoles(items))
	for _, item := range items {
		switch item["kind"] {
		case "Deployment", "StatefulSet", "Job", "Cluster":
			plan.Services = append(plan.Services, item["metadata"].(kubernetes.Object)["name"].(string))
		}
	}
	if plan.Profile == "production" && f.platform == "" {
		plan.Warning = bundledDatabaseWarning
		if !slices.Contains(plan.Services, "caddy-bridge") {
			plan.Warning += " No host edge route configured. Connect a trusted ingress to the caddy Service or set bundled.edge_port on the pinned target."
		}
	}
	sort.Strings(plan.Services)
	if client != nil {
		if warning := client.PlatformWarning(); warning != "" {
			plan.Warning = warning
		}
		if err := client.CheckWorkerCapacity(ctx, s.Config, items); err != nil {
			return plan, err
		}
		installed, err := client.Release(ctx)
		if err != nil {
			return plan, err
		}
		var saved []kubernetes.Object
		if before == nil && installed == nil {
			hash, e := kubernetes.Fingerprint(items)
			if e != nil {
				return plan, e
			}
			target := config.Deployment{Revision: s.Revision, Version: f.installedVersion(), Profile: s.Config.Profile, Digest: hash, Infisical: f.mapping, Phase: "kubernetes", Project: client.Identity()}
			oldHash, e := o.installCheckpoint(nil, target)
			if e != nil {
				return plan, e
			}
			plan.Changes, err = client.PreviewInstall(ctx, items, oldHash)
			plan.Live = true
			return plan, err
		}
		if oldSettings != nil {
			if installed["inventory"] != before.Digest || installed["revision"] != before.Revision || installed["version"] != before.Version {
				return plan, errors.New("cluster release differs from local deployment")
			}
			previous, e := f.previousInventory(ctx, o.path, client, oldSettings, images, before)
			if e != nil {
				return plan, e
			}
			if config.NamedPoolChange(oldSettings.Config, s.Config) {
				if err = client.CheckPoolMove(previous, items, before.Infisical, f.mapping); err != nil {
					return plan, err
				}
			}
			saved = kubernetes.Workloads(previous)
			items = kubernetes.Workloads(items)
		} else if installed != nil {
			if before == nil || before.Project != client.Identity() || installed["inventory"] != before.Digest || installed["revision"] != before.Revision || installed["version"] != before.Version {
				return plan, errors.New("cluster release differs from local deployment")
			}
			previous, e := config.InstalledInventory(o.path, before.Digest, items)
			if e != nil {
				return plan, e
			}
			saved = kubernetes.Workloads(previous)
			items = kubernetes.Workloads(items)
		}
		plan.Changes, err = client.Preview(ctx, saved, items)
		if err != nil {
			return plan, err
		}
		if oldSettings != nil && config.BrokerChanged(oldSettings, s) {
			check := kubernetes.Change{Resource: kubernetes.Resource{Kind: "Job", Name: "preflight"}, Action: "verify-broker"}
			plan.Changes = append([]kubernetes.Change{check}, plan.Changes...)
		}
		if oldSettings != nil && config.S3Changed(oldSettings, s) {
			plan.Changes = append([]kubernetes.Change{storageVerification()}, plan.Changes...)
		}
		plan.Live = true
	}
	return plan, nil
}

func storageVerification() kubernetes.Change {
	return kubernetes.Change{Resource: kubernetes.Resource{Kind: "Job", Name: "storage-init"}, Action: "verify"}
}

func (o *options) plan() *cobra.Command {
	var flags targetFlags
	cmd := &cobra.Command{Use: "plan", Short: "Review target services and check a pinned cluster for conflicts", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			plan, err := o.preview(cmd.Context(), flags)
			if err != nil {
				return err
			}
			if o.output == "json" {
				return json.NewEncoder(cmd.OutOrStdout()).Encode(plan)
			}
			cmd.Printf("%s revision %s\n", plan.Profile, plan.Revision)
			if plan.Unsaved {
				cmd.Println("Preview includes unsaved edits. Run kaedectl config save --yes and review the saved revision before deployment.")
			}
			if plan.Warning != "" {
				cmd.Println(plan.Warning)
			}
			if !plan.Verified {
				cmd.Println("Local rehearsal with unsigned images.")
			}
			if !plan.Live {
				cmd.Println("Offline preview. Live resources and readiness remain unchecked.")
			}
			for _, service := range plan.Services {
				cmd.Printf("  %s\n", service)
			}
			if db := plan.Database; db != nil {
				cmd.Printf("PostgreSQL web pools can use %d connections (%d API and %d public pages processes × %d each, %d gateway processes × %d).\n", db.WebTotal, db.APIProcesses, db.PublicProcesses, db.APIConnections, db.GatewayProcesses, db.GatewayConnections)
				if db.WithSurge > db.WebTotal {
					cmd.Printf("Allow %d with one extra pod each for API, public pages and gateway.\n", db.WithSurge)
				}
				cmd.Println("Reserve additional connections for workers, migrations and administration.")
				if db.WithSurge >= 97 {
					cmd.Println("Warning: web pools alone could exhaust a default 100-connection PostgreSQL server. Check server limits before deployment.")
				}
			}
			for _, worker := range plan.Workers {
				roles := strings.Join(worker.Roles, ", ")
				if roles == "" {
					roles = "shared queue"
				}
				cmd.Printf("  %s (%s)   Replicas %d, processes per replica %d\n", worker.Name, roles, worker.Replicas, worker.Processes)
				if len(worker.Credentials) > 0 {
					cmd.Printf("    Credential references %s\n", strings.Join(worker.Credentials, ", "))
				}
				if placement := worker.Placement; placement != nil {
					if len(placement.NodeSelector) > 0 {
						cmd.Printf("    Required node labels %v\n", placement.NodeSelector)
					}
					for _, t := range placement.Tolerations {
						cmd.Printf("    Tolerates %s=%s (%s)\n", t.Key, t.Value, t.Effect)
					}
				}
				for _, key := range []string{"cpu", "memory", "ephemeral-storage"} {
					if value, ok := worker.Requests[key]; ok {
						cmd.Printf("    %s request %v", key, value)
						if limit, ok := worker.Limits[key]; ok {
							cmd.Printf(", limit %v", limit)
						}
						cmd.Println()
					}
				}
			}
			for _, change := range plan.Changes {
				fmt.Fprintf(cmd.OutOrStdout(), "%s %s/%s\n", change.Action, change.Kind, change.Name)
			}
			return nil
		}}
	flags.bind(cmd)
	flags.bindHandover(cmd)
	return cmd
}

func (f targetFlags) kubernetes(ctx context.Context, s *config.Snapshot, images map[string]string) (*kubernetes.Client, []kubernetes.Object, error) {
	if f.subnets != "" || f.port != 0 || f.publicTLS || f.gateway != "" {
		return nil, nil, errors.New("Community edge options cannot apply to Kubernetes")
	}
	var client *kubernetes.Client
	if f.cluster != "" {
		var err error
		client, err = kubernetes.OpenTarget(ctx, f.cluster)
		if err != nil {
			return nil, nil, err
		}
		t := client.Target()
		if f.namespace != "" && f.namespace != t.Namespace {
			return nil, nil, errors.New("mismatched Kubernetes namespace")
		}
		if s.Config.ClusterUID != "" && (t.ClusterUID != s.Config.ClusterUID || t.Namespace != s.Config.Settings["KAEDE_NAMESPACE"]) {
			return nil, nil, errors.New("cluster or namespace differs from the saved installation")
		}
		f.namespace = t.Namespace
	}
	if f.namespace == "" {
		f.namespace = s.Config.Settings["KAEDE_NAMESPACE"]
	}
	if f.namespace == "" {
		return nil, nil, errors.New("select a namespace or a pinned cluster")
	}
	opt := render.Options{Namespace: f.namespace, Backend: images["backend"], Frontend: images["frontend"], Images: images, Development: s.Config.Profile == "development"}
	if client != nil {
		opt.Bundled = client.Target().Bundled
	}
	if opt.Bundled != nil && f.platform != "" {
		return nil, nil, errors.New("bundled target settings cannot be combined with a managed platform")
	}
	var selected platform.Spec
	if f.platform != "" {
		var err error
		selected, err = platform.Load(f.platform)
		if err != nil {
			return nil, nil, err
		}
		uid := s.Config.ClusterUID
		if client != nil {
			uid = client.Target().ClusterUID
		}
		s, err = selected.Prepare(s, f.namespace, uid)
		if err != nil {
			return nil, nil, err
		}
		if client != nil {
			if err = client.PlatformCheck(ctx, selected); err != nil {
				return nil, nil, err
			}
		}
		opt.StorageClass = selected.Assessment.Request.StorageClass
	}
	list, err := render.KubernetesWithFiles(s, opt)
	if err != nil {
		return nil, nil, err
	}
	items := list["items"].([]kubernetes.Object)
	if f.platform != "" {
		items, err = selected.Configure(s, list, images)
		if err != nil {
			return nil, nil, err
		}
	}
	if f.infisical != "" || f.mapping != "" {
		if client == nil || s.Config.Profile != "production" {
			return nil, nil, errors.New("Infisical requires a pinned Production --cluster for sync verification")
		}
		var spec kubernetes.Infisical
		if f.mapping != "" {
			spec, err = kubernetes.DecodeInfisical([]byte(f.mapping))
		} else {
			spec, err = kubernetes.LoadInfisical(f.infisical)
		}
		if err != nil {
			return nil, nil, err
		}
		items, err = client.BindInfisical(ctx, spec, items)
		if err != nil {
			return nil, nil, err
		}
	}
	return client, items, nil
}
