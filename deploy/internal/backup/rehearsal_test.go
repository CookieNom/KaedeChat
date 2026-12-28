package backup

import (
	"bytes"
	"context"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/CookieNom/KaedeChat/deploy/internal/render"
)

func TestIsolatedRehearsal(t *testing.T) {
	imageFile := os.Getenv("KAEDE_REHEARSAL_LOCAL_IMAGES")
	if imageFile == "" {
		t.Skip("requires isolated Docker with the pinned rehearsal image set")
	}
	raw, err := os.ReadFile(imageFile)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 12*time.Minute)
	defer cancel()
	root := t.TempDir()
	if err := os.Chmod(root, 0700); err != nil {
		t.Fatal(err)
	}
	checked := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	opt := compose.Options{AllowLocalImages: true, ConfigPath: filepath.Join(root, "source", "kaede.yaml"), SubnetPool: "10.222.0.0/21"}
	checked(json.Unmarshal(raw, &opt.Images))
	checked(os.Mkdir(filepath.Dir(opt.ConfigPath), 0700))
	source, err := config.New("community", "rehearsal.example.org")
	checked(err)
	identity := filepath.Join(root, "offline")
	recipient, err := Keygen(identity)
	checked(err)
	checked(source.Config.Set("backup.recipient", recipient))
	checked(source.Save(opt.ConfigPath))
	instance, err := compose.Stage(source, opt)
	checked(err)
	cleanup := func(p *compose.Project) {
		if err := p.Command(context.Background(), "--profile", "*", "down", "--volumes", "--remove-orphans", "--timeout", "5").Run(); err != nil {
			t.Errorf("failed cleanup of disposable project %s", p.Name)
		}
	}
	defer cleanup(instance)
	p := project{instance, ctx}
	checked(p.run("start test stores", nil, nil, "up", "--wait", "--wait-timeout", "90", "-d", "--no-deps", "postgres", "garage"))
	checked(p.run("start test broker", nil, nil, "up", "-d", "--no-deps", "dragonfly"))
	for _, job := range []string{"storage-init", "migrate"} {
		checked(p.run(job, nil, nil, "run", "--no-deps", "--rm", "-T", job))
	}
	const seed = `
import asyncio
from redis import Redis
from app.core.settings import get_settings
from app.media.storage import S3Storage
s=get_settings()
r=Redis.from_url(s.dragonfly_url.get_secret_value())
r.xadd('taskiq:role:test',{'data':'pending'})
r.xgroup_create('taskiq:role:test','taskiq',id='0')
r.xreadgroup('taskiq','test',{'taskiq:role:test':'>'},count=1)
asyncio.run(S3Storage(s).put(s.media_attachments_bucket,'private/seed','synthetic'.encode(),'text/plain'))

import base64, hashlib
from datetime import datetime, timezone
from app.db.session import create_engine_and_sessionmaker
from app.safety.models import ChildSafetyCase, ChildSafetyReport, ChildSafetyEvidence
from app.safety.storage import encrypt, encrypt_metadata, EvidenceStorage
async def seed_evidence():
    engine, factory = create_engine_and_sessionmaker(s.database_url.get_secret_value())
    async with factory.begin() as session:
        def seal(name):
            return encrypt_metadata(s, {"fixture": name}, name + ":42")
        session.add(ChildSafetyCase(id=42, source="user", details=seal("case"),
            subject_snapshot=seal("subject"),
            message_snapshot={"sealed":base64.b64encode(seal("message")).decode()}))
        await session.flush()
        session.add(ChildSafetyReport(report_id=42,case_id=42,snapshot=seal("report")))
        for name in ("buffered", "uploaded"):
            key = "evidence/42/" + name
            data = name.encode()
            if name == "uploaded":
                await EvidenceStorage(s).put(key,data)
            session.add(ChildSafetyEvidence(id=name,case_id=42,provenance="local_upload",
                object_key=key,size=len(data),sha256=hashlib.sha256(data).hexdigest(),
                filename="sample.txt",content_type="text/plain",stored_at=datetime.now(timezone.utc),
                pending_blob=encrypt(s,data,key) if name=="buffered" else None))
    await engine.dispose()
asyncio.run(seed_evidence())
`
	checked(p.run("synthetic objects", nil, nil, "run", "--no-deps", "--rm", "-T", "api", "python", "-c", seed))
	sql := func(statement string) {
		t.Helper()
		checked(p.database(nil, nil, "psql", "-U", "kaede", "-d", "kaede", "-v", "ON_ERROR_STOP=1", "-c", statement))
	}
	sql(`INSERT INTO users (id, origin_domain, username, is_local, account_type)
	     VALUES (101, 'rehearsal.example.org', 'recovery_probe', true, 'bot');
	     INSERT INTO guilds (id,origin_domain,name,owner_id,owner_domain)
	     VALUES (102,'rehearsal.example.org','Recovery',101,'rehearsal.example.org');
	     INSERT INTO guild_members (guild_id,guild_domain,user_id,user_domain,joined_at)
	     VALUES (102,'rehearsal.example.org',101,'rehearsal.example.org',now());
	     INSERT INTO attachments (id, origin_domain, uploader_id, uploader_domain, filename,
	                              content_type, size, object_key, scan_status, finalized_at, content_sha256)
	     SELECT n, 'rehearsal.example.org', 101, 'rehearsal.example.org', 'probe',
	            'text/plain', 9, 'private/missing', 'clean', now(), encode(sha256('synthetic'::bytea),'hex')
	     FROM generate_series(201,203) n`)
	if err := p.transfer("verify", nil, nil); err == nil {
		t.Fatal("accepted missing attachment")
	}
	sql(`UPDATE attachments SET deleted_at=now() WHERE id=203;
	     UPDATE attachments SET object_key='private/seed' WHERE id IN (201,202);
	     UPDATE attachments SET content_sha256=repeat('0',64) WHERE id=202`)
	if err := p.transfer("objects", nil, nil); err == nil {
		t.Fatal("accepted shared attachment with conflicting digest")
	}
	sql(`UPDATE attachments SET content_sha256=encode(sha256('synthetic'::bytea),'hex') WHERE id=202`)
	checked((config.Deployment{Profile: "community", Project: p.Name, Version: "local", Revision: source.Revision, Digest: p.Digest}).Record(opt.ConfigPath))
	archive := filepath.Join(root, "set.age")
	rec, err := Create(ctx, opt.ConfigPath, archive, "", Offsite{}, true, nil)
	checked(err)
	report, err := Verify(archive, identity)
	checked(err)
	if rec.SHA256 != report.SHA256 || !report.Manifest.StayStopped {
		t.Fatal("archive read-back mismatch")
	}
	if os.Getenv("KAEDE_REHEARSAL_LEGACY") == "1" {
		archive, rec = rehearseLegacy(t, ctx, p, source, opt, recipient, identity)
	}
	if pinned := os.Getenv("KAEDE_REHEARSAL_EMPTY_TARGET"); pinned != "" {
		cluster, err := kubernetes.OpenTarget(ctx, pinned)
		checked(err)
		option := opt
		option.SubnetPool = ""
		option.ConfigPath = filepath.Join(root, "cluster", "kaede.yaml")
		name := cluster.Target().Namespace
		if os.Getenv("KAEDE_REHEARSAL_MOVE") == "1" {
			checked(cluster.RequireNewNamespace(ctx))
			archive = filepath.Join(root, "move.age")
			rec, err = MoveCommunity(ctx, opt.ConfigPath, archive, recipient, identity, "local", option, cluster)
			checked(err)
			if !rec.Manifest.StayStopped {
				t.Fatal("move did not produce a final archive")
			}
		} else {
			restoredName, e := Restore(ctx, archive, identity, rec.SHA256, "local", option, cluster, RestorePolicy{})
			checked(e)
			if restoredName != name {
				t.Fatal("wrong Kubernetes destination")
			}
		}
		// Model a production source in maintenance without launching any
		// API process or publishing a port on the drill network.
		fixture, err := config.Open(option.ConfigPath)
		checked(err)
		deployed, err := config.ReadDeployment(option.ConfigPath, true)
		checked(err)
		if deployed == nil || deployed.Phase != "isolated-verified" {
			t.Fatal("restore not verified")
		}
		rendered, err := render.KubernetesWithFiles(fixture, render.Options{Bundled: cluster.Target().Bundled, Namespace: name, Backend: opt.Images["backend"], Frontend: opt.Images["frontend"], Images: opt.Images})
		checked(err)
		target := cluster.Target()
		publishFixture := func(item kubernetes.Object) {
			data, e := json.Marshal(item)
			checked(e)
			cmd := exec.CommandContext(ctx, "kubectl", "--context="+target.Context, "--kubeconfig="+target.Kubeconfig, "--namespace="+name, "create", "-f", "-")
			cmd.Stdin = bytes.NewReader(data)
			checked(cmd.Run())
		}
		for _, obj := range rendered["items"].([]kubernetes.Object) {
			if obj["kind"] == "Deployment" && obj["metadata"].(kubernetes.Object)["name"] == "api" {
				obj["spec"].(kubernetes.Object)["replicas"] = 0
				publishFixture(obj)
			}
		}
		publishFixture(kubernetes.Object{"apiVersion": "v1", "kind": "ConfigMap", "metadata": kubernetes.Object{"name": "kaede-release", "namespace": name}, "data": map[string]string{
			"revision": fixture.Revision, "inventory": deployed.Digest, "schema": "fixture", "infrastructure": "fixture", "migration_manifest": "fixture", "backend": opt.Images["backend"], "frontend": opt.Images["frontend"],
		}})
		deployed.Phase = ""
		checked(deployed.Record(option.ConfigPath))
		archive = filepath.Join(root, "production.age")
		rec, err = Create(ctx, option.ConfigPath, archive, "", Offsite{}, true, cluster)
		checked(err)
		if Health(option.ConfigPath).State != "complete" {
			t.Fatal("production backup status missing")
		}
	}
	restored := opt
	restored.ConfigPath = filepath.Join(root, "drill", "kaede.yaml")
	restored.SubnetPool = "10.222.8.0/21"
	name, err := Restore(ctx, archive, identity, rec.SHA256, "local", restored, nil, RestorePolicy{RotateBundled: true, RotateEvidence: true})
	if name != "" {
		files, _ := filepath.Glob(filepath.Join(root, "drill", ".kaede", "state", "recovery.yaml"))
		if len(files) == 1 {
			target := &compose.Project{Name: name, File: files[0]}
			defer cleanup(target)
			if err == nil {
				recovered, e := config.Open(restored.ConfigPath)
				checked(e)
				key := "KAEDE_SAFETY_EVIDENCE_KEY"
				if recovered.Secrets[recovered.Config.Credentials[key]] == source.Secrets[source.Config.Credentials[key]] {
					t.Fatal("restored the original evidence key")
				}
				const verifyEvidence = `
import asyncio, base64
from app.core.settings import get_settings
from app.db.session import create_engine_and_sessionmaker
from app.safety.models import ChildSafetyCase, ChildSafetyReport, ChildSafetyEvidence
from app.safety.service import read_evidence
from app.safety.storage import decrypt_metadata
s=get_settings()
async def check():
    engine, factory = create_engine_and_sessionmaker(s.database_url.get_secret_value())
    async with factory() as session:
        case=await session.get(ChildSafetyCase,42)
        report=await session.get(ChildSafetyReport,42)
        assert case.created_at == case.updated_at
        for name,raw in (("case",case.details),("subject",case.subject_snapshot),
                         ("message",base64.b64decode(case.message_snapshot["sealed"])),
                         ("report",report.snapshot)):
            assert decrypt_metadata(s,raw,name+":42") == {"fixture":name}
        for name in ("uploaded","buffered"):
            item=await session.get(ChildSafetyEvidence,name)
            assert await read_evidence(s,item) == name.encode()
    await engine.dispose()
asyncio.run(check())
`
				checked((project{target, ctx}).run("verify rotated evidence", nil, nil, "run", "--no-deps", "--rm", "-T", "api", "python", "-c", verifyEvidence))
				var result bytes.Buffer
				expected := "last_event_seq>1000000000000000"
				if rec.Manifest.StayStopped {
					expected = "last_event_seq=0"
				}
				checked((project{target, ctx}).database(nil, &result, "psql", "-XAt", "-U", "kaede", "-d", "kaede", "-c",
					"SELECT next_event_seq=last_event_seq+1 AND "+expected+" FROM guilds WHERE id=102"))
				if result.String() != "t\n" {
					t.Fatal("unexpected restored federation cursor", result.String())
				}
				running, e := target.Command(ctx, "ps", "--services", "--status", "running").Output()
				checked(e)
				if bytes.Contains(running, []byte("api")) || bytes.Contains(running, []byte("worker")) {
					t.Fatal("drill started application traffic")
				}
			}
		}
	}
	checked(err)
	if _, err = Restore(ctx, archive, identity, rec.SHA256, "local", restored, nil, RestorePolicy{}); err == nil {
		t.Fatal("nonempty restore accepted")
	}
}
