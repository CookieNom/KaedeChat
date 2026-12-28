package development

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"time"

	deploy "github.com/CookieNom/KaedeChat/deploy"
)

const operator = "ghcr.io/cloudnative-pg/cloudnative-pg:1.31.0"
const operatorChecksum = "8c21ba315125dc9b32f7c7e91dd25afd417b13865d5d4b1fd924b3387a404520"
const clusterKind = "cluster.postgresql.cnpg.io"
const clusterName = "kaede-pg"

func useWriter(v map[string]string) error {
	u, err := url.Parse(v["KAEDE_DATABASE_URL"])
	if err != nil || u.Scheme != "postgresql+asyncpg" || u.Hostname() != "postgres" || u.Path != "/kaede" || u.User.Username() != "kaede" || u.RawQuery != "" || u.Fragment != "" || (u.Port() != "" && u.Port() != "5432") {
		return errors.New("development CNPG requires the local Kaede PostgreSQL database")
	}
	if pass, ok := u.User.Password(); !ok || pass == "" || pass != v["POSTGRES_PASSWORD"] {
		return errors.New("database credentials differ")
	}
	u.Host = clusterName + "-rw:5432"
	v["KAEDE_DATABASE_URL"] = u.String()
	return nil
}

func database(ns string, v map[string]string) ([]object, error) {
	data, err := deploy.Assets.ReadFile("server-images.json")
	var images map[string]string
	if err != nil || json.Unmarshal(data, &images) != nil || images["cnpg-postgres"] == "" {
		return nil, errors.New("missing CNPG image pin")
	}
	meta := func(name string) object {
		return object{"name": name, "namespace": ns, "labels": object{"app.kubernetes.io/part-of": "kaede"}}
	}
	owner := object{"kind": "Secret", "apiVersion": "v1", "metadata": meta("kaede-pg-owner"), "type": "kubernetes.io/basic-auth", "data": object{"username": base64.StdEncoding.EncodeToString([]byte("kaede")), "password": base64.StdEncoding.EncodeToString([]byte(v["POSTGRES_PASSWORD"]))}}
	spec := object{
		"instances": 1, "enablePDB": false, "imageName": images["cnpg-postgres"],
		"storage":   object{"storageClass": "local-path", "size": "20Gi"},
		"bootstrap": object{"initdb": object{"database": "kaede", "owner": "kaede", "secret": object{"name": "kaede-pg-owner"}}},
	}
	cluster := object{"kind": "Cluster", "apiVersion": "postgresql.cnpg.io/v1", "metadata": meta(clusterName), "spec": spec}
	return []object{owner, cluster}, nil
}

func managedDatabase(ns string, v map[string]string, items []object, retain bool) ([]object, error) {
	out, err := database(ns, v)
	if err != nil {
		return nil, err
	}
	for _, item := range items {
		name := item["metadata"].(object)["name"].(string)
		if name == "postgres" || name == "postgres-data" || name == "postgres-ingress-5432" || strings.HasPrefix(name, "postgres-env-") {
			if !retain {
				continue
			}
			if item["kind"] == "StatefulSet" {
				item["spec"].(object)["replicas"] = 0
			}
		}
		out = append(out, item)
	}
	return out, nil
}

type kube func(io.Reader, io.Writer, ...string) error

func (k kube) output(args ...string) (string, error) {
	var b bytes.Buffer
	err := k(nil, &b, args...)
	return strings.TrimSpace(b.String()), err
}

func (c Checkout) client(ctx context.Context) (kube, error) {
	if err := c.verify(ctx); err != nil {
		return nil, err
	}
	run := kube(func(in io.Reader, out io.Writer, args ...string) error {
		cmd := exec.CommandContext(ctx, "kubectl", append([]string{"--context=" + c.Context}, args...)...)
		cmd.Stdin, cmd.Stdout = in, out
		if err := cmd.Run(); err != nil {
			return errors.New("development kubectl operation failed, verify the selected node and resource status")
		}
		return nil
	})
	node, err := run.output("get", "nodes", "-o", "name")
	if err != nil || node != "node/k3d-"+c.Cluster+"-server-0" {
		return nil, errors.New("expected only this checkout's k3d development node")
	}
	return run, nil
}

func (c Checkout) install(k kube) error {
	image, err := k.output("-n", "cnpg-system", "get", "deployment", "cnpg-controller-manager", "--ignore-not-found", "-o", "jsonpath={.spec.template.spec.containers[0].image}")
	if err != nil {
		return err
	}
	switch image {
	case operator:
	case "":
		raw, e := os.ReadFile(filepath.Join(c.Root, ".kaede-tools/cnpg-1.31.0.yaml"))
		if e != nil || fmt.Sprintf("%x", sha256.Sum256(raw)) != operatorChecksum {
			return errors.New("run make tools CNPG=1 to prepare the verified operator")
		}
		// Create only. Never take ownership of an existing cluster component.
		if e = k(bytes.NewReader(raw), nil, "create", "-f", "-"); e != nil {
			return errors.New("operator creation failed, check for existing CRDs before retrying")
		}
	default:
		return errors.New("a different CNPG controller is already installed")
	}
	return k(nil, nil, "-n", "cnpg-system", "rollout", "status", "deployment/cnpg-controller-manager", "--timeout=180s")
}

func (k kube) uid(ns, kind, name string) (string, error) {
	return k.output("-n", ns, "get", kind, name, "--ignore-not-found", "-o", "jsonpath={.metadata.uid}")
}

// Prepare checks for stale or partial switches before Tilt reconciles any
// resources. Migrated namespaces retain the original, stopped PostgreSQL.
func (c Checkout) Prepare(ctx context.Context, cnpg bool) ([]string, error) {
	k, err := c.client(ctx)
	if err != nil {
		return nil, err
	}
	if cnpg {
		if err = c.install(k); err != nil {
			return nil, err
		}
	}
	var retain []string
	for _, ns := range c.Namespaces {
		marker, e := k.output("-n", ns, "get", "configmap", "kaede-dev-migration", "--ignore-not-found", "-o", "jsonpath={.data.identity}")
		if e != nil {
			return nil, e
		}
		if !cnpg {
			owner, err := k.uid(ns, "secret", "kaede-pg-owner")
			if err != nil {
				return nil, err
			}
			if marker != "" || owner != "" {
				return nil, errors.New("checkout has CNPG data, use CNPG=1 or inspect the interrupted migration first")
			}
			continue
		}
		source, e := k.uid(ns, "statefulset", "postgres")
		if e != nil {
			return nil, e
		}
		target, e := k.uid(ns, clusterKind, clusterName)
		if e != nil {
			return nil, e
		}
		pvc, e := k.uid(ns, "pvc", "postgres-data")
		if e != nil {
			return nil, e
		}
		if source != "" || marker != "" || pvc != "" {
			if target == "" || source == "" || pvc == "" || marker != source+"/"+target {
				return nil, fmt.Errorf("use dev migrate-db first for %s", ns)
			}
			retain = append(retain, ns)
		}
	}
	return retain, nil
}

const idleSQL = "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() AND backend_type='client backend'"
const inventorySQL = `SELECT format('SELECT %L, count(*) FROM %I.%I', schemaname||'.'||tablename,schemaname,tablename) FROM pg_tables WHERE schemaname='public' ORDER BY tablename
\gexec
SELECT version_num FROM public.alembic_version ORDER BY version_num;
`

func (k kube) sql(ns, pod, user, sql string) (string, error) {
	var b bytes.Buffer
	err := k(strings.NewReader(sql), &b, "-n", ns, "exec", "-i", pod, "--", "psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-U", user, "-d", "kaede")
	return b.String(), err
}

// Migrate requires quiesced writers and a completely new destination. A
// failed import leaves the old database intact and never issues a marker.
func (c Checkout) Migrate(ctx context.Context, ns, env string) error {
	if !slices.Contains(c.Namespaces, ns) {
		return errors.New("select an exact namespace from dev metadata")
	}
	v, err := c.environment(ns, env)
	if err != nil {
		return err
	}
	if err = useWriter(v); err != nil {
		return err
	}
	db, err := database(ns, v)
	if err != nil {
		return err
	}
	op, cancel := context.WithTimeout(ctx, 30*time.Minute)
	defer cancel()
	k, err := c.client(op)
	if err != nil {
		return err
	}
	source, err := k.uid(ns, "statefulset", "postgres")
	if err != nil || source == "" {
		return errors.New("missing original development StatefulSet")
	}
	if err = c.install(k); err != nil {
		return err
	}
	return k.migrate(ns, source, db)
}

func (k kube) migrate(ns, source string, db []object) error {
	for _, obj := range [][2]string{{clusterKind, clusterName}, {"secret", "kaede-pg-owner"}, {"configmap", "kaede-dev-migration"}} {
		if uid, err := k.uid(ns, obj[0], obj[1]); err != nil || uid != "" {
			return errors.New("existing or uncertain CNPG target, refusing to overwrite")
		}
	}
	idle := func() error {
		running, err := k.output("-n", ns, "get", "pods", "-l", "app in (api,gateway,public,worker,scheduler,migrate)", "--field-selector=status.phase!=Succeeded,status.phase!=Failed", "-o", "name")
		if err != nil || running != "" {
			return errors.New("scale down application writers and wait for active pods to terminate")
		}
		sessions, err := k.sql(ns, "postgres-0", "kaede", idleSQL)
		if err != nil || strings.TrimSpace(sessions) != "0" {
			return errors.New("stop Tilt and quiesce all development database clients first")
		}
		return nil
	}
	if err := idle(); err != nil {
		return err
	}
	inventory, err := k.sql(ns, "postgres-0", "kaede", inventorySQL)
	if err != nil || !strings.Contains(inventory, "public.alembic_version|") {
		return errors.New("cannot verify source schema")
	}
	file, err := os.CreateTemp("", "kaede-dev-*.dump")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	defer file.Close()
	hash := sha256.New()
	if err = k(nil, io.MultiWriter(file, hash), "-n", ns, "exec", "postgres-0", "--", "pg_dump", "--format=custom", "--no-owner", "--no-acl", "-U", "kaede", "-d", "kaede"); err != nil {
		return errors.New("source dump failed")
	}
	if _, err = file.Seek(0, io.SeekStart); err != nil {
		return err
	}
	check := sha256.New()
	if n, e := io.Copy(check, file); e != nil || n == 0 || !bytes.Equal(check.Sum(nil), hash.Sum(nil)) {
		return errors.New("development dump checksum mismatch")
	}
	if _, err = file.Seek(0, io.SeekStart); err != nil {
		return err
	}
	if err = k(file, nil, "-n", ns, "exec", "-i", "postgres-0", "--", "pg_restore", "--file=/dev/null"); err != nil {
		return errors.New("dump verification failed")
	}
	if err = idle(); err != nil {
		return err
	}
	for _, item := range db {
		b, _ := json.Marshal(item)
		if err = k(bytes.NewReader(b), nil, "-n", ns, "create", "-f", "-"); err != nil {
			return err
		}
	}
	if err = k(nil, nil, "-n", ns, "wait", "--for=condition=Ready", clusterKind+"/"+clusterName, "--timeout=600s"); err != nil {
		return errors.New("new CNPG database is not ready")
	}
	target, err := k.uid(ns, clusterKind, clusterName)
	if err != nil || target == "" {
		return errors.New("cannot verify the new cluster UID")
	}
	if _, err = file.Seek(0, io.SeekStart); err != nil {
		return err
	}
	if err = k(file, nil, "-n", ns, "exec", "-i", clusterName+"-1", "-c", "postgres", "--", "pg_restore", "--single-transaction", "--exit-on-error", "--role=kaede", "--no-owner", "--no-acl", "-U", "postgres", "-d", "kaede"); err != nil {
		return errors.New("transactional CNPG import failed, original database retained")
	}
	imported, err := k.sql(ns, clusterName+"-1", "postgres", inventorySQL)
	if err != nil || imported != inventory {
		return errors.New("imported row counts or schema revision differ from the original")
	}
	current, err := k.sql(ns, "postgres-0", "kaede", inventorySQL)
	if err != nil || current != inventory {
		return errors.New("source changed during migration")
	}
	if err = idle(); err != nil {
		return err
	}
	for _, pair := range [][3]string{{"statefulset", "postgres", source}, {clusterKind, clusterName, target}} {
		if uid, e := k.uid(ns, pair[0], pair[1]); e != nil || uid != pair[2] {
			return errors.New("database identity changed during migration")
		}
	}
	return k(nil, nil, "-n", ns, "create", "configmap", "kaede-dev-migration", "--from-literal=identity="+source+"/"+target, "--from-literal=sha256="+fmt.Sprintf("%x", hash.Sum(nil)))
}
