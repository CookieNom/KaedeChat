package backup

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/json"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/backupstream"
	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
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
import asyncio, secrets, sys
from redis import Redis
from app.core.settings import get_settings
from app.media.storage import S3Storage
s=get_settings()
r=Redis.from_url(s.dragonfly_url.get_secret_value())
r.set("auth:access:restore-probe", "expired-grant")
r.sadd("auth:session_access:probe", "restore-probe")
r.hset("gateway:session:probe", "sequence", 1)
r.set("gateway:cache:ready", "ready")
r.set("auth:mfa_ticket:probe", "stale")
r.set("auth:lock:account:probe", "locked")
r.xadd('taskiq:role:test',{'data':'pending'})
r.xgroup_create('taskiq:role:test','taskiq',id='0')
r.xreadgroup('taskiq','test',{'taskiq:role:test':'>'},count=1)
asyncio.run(S3Storage(s).put(s.media_attachments_bucket,'private/seed','synthetic'.encode(),'text/plain'))

import base64, hashlib
from datetime import datetime, timezone
from app.db.session import create_engine_and_sessionmaker
from app.safety.models import ChildSafetyCase, ChildSafetyReport, ChildSafetyEvidence
from app.safety.storage import encrypt, encrypt_metadata, EvidenceStorage
from datetime import timedelta
from app.auth.security import encrypt_secret, hash_password
from scripts.verification import authentication_secret
from app.db.models import User, RTCConfiguration, EmailOutbox, OneTimeToken
from app.email.outbox import encrypt_email_payload, OutboundEmail
from app.voice.rtc import seal as seal_rtc
from app.db.models import PushDevice, PushRelaySubscription
from app.push.service import PUSH_TOKEN_CONTEXT
from app.push.relay import encrypt_provider_token, encrypt_wake_secret
async def seed_records():
    engine, factory = create_engine_and_sessionmaker(s.database_url.get_secret_value())
    async with factory.begin() as session:
        password = sys.stdin.buffer.read().hex()
        for uid, name in ((101, "recovery_probe"), (107, "outsider")):
            salt = secrets.token_bytes(16)
            secret = authentication_secret(password, s.domain, salt)
            session.add(User(id=uid,origin_domain=s.domain,username=name,is_local=True,
                account_type="human",password_hash=hash_password(secret),
                password_kdf_version=2,password_auth_salt=salt,
                e2ee_vault_salt=secrets.token_bytes(16),email=name+"@example.org",
                email_verified_at=datetime.now(timezone.utc)))
        expires = datetime.now(timezone.utc) + timedelta(days=1)
        session.add(User(id=103,origin_domain=s.domain,username="otp_probe",is_local=True,
            account_type="human",password_hash="fixture",
            password_kdf_version=2,password_auth_salt=b"a"*16,e2ee_vault_salt=b"b"*16,
            totp_secret_encrypted=encrypt_secret("sample",s.secret_key_bytes,context=f"totp:103@{s.domain}".encode())))
        await session.flush()
        from app.db.models import Session
        from app.auth.security import token_hash
        session.add(Session(id="captured",user_id=101,user_domain=s.domain,
            refresh_token_hash=token_hash("kc1_rt_"+password),
            expires_at=expires,absolute_expires_at=expires))
        session.add(PushDevice(id="direct",user_id=103,user_domain=s.domain,platform="android",
            transport="direct_fcm",token_hash=hashlib.sha256(b"direct").digest(),
            token_encrypted=encrypt_secret("direct",s.secret_key_bytes,context=PUSH_TOKEN_CONTEXT)))
        session.add(PushDevice(id="relay",user_id=103,user_domain=s.domain,platform="ios",
            relay_origin=s.domain,relay_subscription_id="sub",relay_route_id="route",
            relay_wake_secret_encrypted=encrypt_wake_secret("wake",s),
            relay_voip_subscription_id="call",relay_voip_route_id="voice",
            relay_voip_wake_secret_encrypted=encrypt_wake_secret("call",s)))
        session.add(PushRelaySubscription(id="sub",grant_id="grant",home_origin=s.domain,
            app_id="fixture",platform="ios",route_id="route",expires_at=expires,
            management_secret_hash=b"m"*32,provider_token_hash=hashlib.sha256(b"provider").digest(),
            provider_token_encrypted=encrypt_provider_token("provider",s)))
        session.add(OneTimeToken(id="change",purpose="email_change",user_id=103,user_domain=s.domain,
            expires_at=expires,token_hash=b"t"*32,payload={"email_encrypted":encrypt_secret(
                "test@example.org",s.secret_key_bytes,context=b"kaede-email-change:v1:change").hex()}))
        await session.flush()
        session.add(EmailOutbox(id="mail",one_time_token_id="change",expires_at=expires,
            encrypted_payload=encrypt_email_payload(s,"mail","change",OutboundEmail("test@example.org","test","sample"))))
        session.add(RTCConfiguration(domain=s.domain,configuration={},credentials=seal_rtc(s,{"token":"sample"})))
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
asyncio.run(seed_records())
`
	password := make([]byte, 32)
	_, err = rand.Read(password)
	checked(err)
	checked(p.run("synthetic objects", bytes.NewReader(password), nil, "run", "--no-deps", "--rm", "-T", "api", "python", "-c", seed))
	checkSessions := func(site project, expected string) {
		t.Helper()
		const script = `
import sys
from redis import Redis
from app.core.settings import get_settings
r = Redis.from_url(get_settings().dragonfly_url.get_secret_value())
assert r.exists("auth:access:restore-probe", "auth:session_access:probe",
                "gateway:session:probe", "gateway:cache:ready", "auth:mfa_ticket:probe") == int(sys.argv[1])
assert r.get("auth:lock:account:probe") == b"locked"
assert r.xpending("taskiq:role:test", "taskiq")["pending"] == 1
`
		checked(site.run("verify session isolation", nil, nil, "run", "--no-deps", "--rm", "-T", "api", "python", "-c", script, expected))
	}
	// Exercise the external broker format on an isolated local network.
	// Only the source transport differs from the HA TLS endpoint.
	func() {
		var stream bytes.Buffer
		script := strings.Replace(helper, `url.startswith("rediss://")`, "True", 1)
		checked(backupstream.Receive(&stream, func(w io.Writer) error {
			return p.run("logical capture", nil, w, "run", "--no-deps", "--rm", "-T", "api", "python", "-c", script, "save-broker")
		}))
		checked(checkBroker(bytes.NewReader(stream.Bytes())))
		targetOpt := opt
		targetOpt.ConfigPath = filepath.Join(root, "broker", "kaede.yaml")
		targetOpt.SubnetPool = "10.222.8.0/21"
		checked(os.Mkdir(filepath.Dir(targetOpt.ConfigPath), 0700))
		target, err := config.New("community", "rehearsal.example.org")
		checked(err)
		checked(target.Save(targetOpt.ConfigPath))
		bundled, err := compose.Stage(target, targetOpt)
		checked(err)
		defer cleanup(bundled)
		dest := project{bundled, ctx}
		checked(dest.run("prepare broker", nil, nil, "create", "dragonfly"))
		checked(dest.transfer("empty-broker", nil, nil))
		checked(dest.run("start broker", nil, nil, "start", "dragonfly"))
		checked(dest.transfer("restore-broker", bytes.NewReader(stream.Bytes()), nil))
		checkSessions(dest, "0")
		checkSessions(p, "5")
		if dest.transfer("restore-broker", bytes.NewReader(stream.Bytes()), nil) == nil {
			t.Fatal("restored over populated broker")
		}
	}()
	sql := func(statement string) {
		t.Helper()
		checked(p.database(nil, nil, "psql", "-U", "kaede", "-d", "kaede", "-v", "ON_ERROR_STOP=1", "-c", statement))
	}
	sql(`INSERT INTO guilds (id,origin_domain,name,owner_id,owner_domain)
	     VALUES (102,'rehearsal.example.org','Recovery',101,'rehearsal.example.org');
	     INSERT INTO guild_members (guild_id,guild_domain,user_id,user_domain,joined_at)
	     VALUES (102,'rehearsal.example.org',101,'rehearsal.example.org',now());
	     INSERT INTO instances (domain) VALUES ('peer.example.org');
	     INSERT INTO users (id,origin_domain,username,is_local,federation_introduced_by_domain)
	     VALUES (104,'peer.example.org','remote_probe',false,'peer.example.org');
	     INSERT INTO guild_members (guild_id,guild_domain,user_id,user_domain,joined_at)
	     VALUES (102,'rehearsal.example.org',104,'peer.example.org',now());
	     INSERT INTO guild_history_exports (id,guild_id,guild_domain,requester_origin,requester_user_id,
	       requester_user_domain,requester_member_version,baseline_seq,permission_generation,
	       history_policy_generation,status,expires_at)
	     SELECT n,102,'rehearsal.example.org','peer.example.org',104,'peer.example.org',1,0,1,1,
	       state,now()+interval '1 hour' FROM (VALUES (105,'active'),(106,'completed')) grants(n,state);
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
	for _, step := range []string{"verify", "verify-recovery"} {
		if err := p.transfer(step, nil, nil); err == nil {
			t.Fatalf("%s accepted a same-size attachment with a conflicting digest", step)
		}
	}
	sql(`UPDATE attachments SET content_sha256=encode(sha256('synthetic'::bytea),'hex') WHERE id=202;
	     INSERT INTO channels (id,origin_domain,guild_id,guild_domain,type,name,created_floor_id)
	     VALUES (207,'rehearsal.example.org',102,'rehearsal.example.org',0,'general',1);
	     INSERT INTO messages (id,origin_domain,channel_id,channel_domain,author_id,author_domain,content)
	     VALUES (208,'rehearsal.example.org',207,'rehearsal.example.org',101,'rehearsal.example.org','before backup');
	     UPDATE attachments SET message_id=208,message_domain=origin_domain,
	         upload_channel_id=207,upload_channel_domain=origin_domain WHERE id=201`)
	checked(p.transfer("verify", nil, nil))
	// The last PUT could have started just before the deleted ticket expired.
	// Observe the real drain decision without waiting fifteen minutes in CI.
	sql(`UPDATE attachments SET upload_expires_at=now()-interval '1 minute' WHERE id=203`)
	probe := `import asyncio
sleep = asyncio.sleep
waits = []
async def observe(delay, *args, **kwargs):
    if delay < 60:
        return await sleep(delay, *args, **kwargs)
    waits.append(delay)
asyncio.sleep = observe
` + transferScript("drain") + "\nassert len(waits) == 1 and 840 < waits[0] <= 902\n"
	checked(p.run("in-flight upload", nil, nil, "run", "--no-deps", "--rm", "-T", "api", "python", "-c", probe, "drain"))
	sql(`UPDATE attachments SET upload_expires_at=now()-interval '17 minutes' WHERE id=203;
	     UPDATE search_index_state SET enabled=true, reset_required=false, backfill_completed=true,
	     backfill_after_id=208, backfill_after_domain='rehearsal.example.org' WHERE id=1`)
	checked((config.Deployment{Profile: "community", Project: p.Name, Version: "local", Revision: source.Revision, Digest: p.Digest}).Record(opt.ConfigPath))
	archive := filepath.Join(root, "set.age")
	denied := strings.Repeat("c", 64)
	channel := release.ChannelState{Version: "1.2.0", Digest: strings.Repeat("d", 64), Revoked: map[string]bool{denied: true}}
	checked(channel.Restore(opt.ConfigPath))
	rec, err := Create(ctx, opt.ConfigPath, archive, "", Offsite{}, true, nil)
	checked(err)
	report, err := Verify(archive, identity)
	checked(err)
	if rec.SHA256 != report.SHA256 || !report.Manifest.StayStopped || report.Manifest.Channel == nil || !report.Manifest.Channel.Revoked[denied] {
		t.Fatal("archive read-back mismatch")
	}
	if os.Getenv("KAEDE_REHEARSAL_LEGACY") == "1" {
		archive, rec = rehearseLegacy(t, ctx, p, source, opt, recipient, identity)
	}
	// A second, final capture after recovery cannot revive credentials
	// or federation grants invalidated on the first restore.
	originalHandoff := rec.Manifest.StayStopped
	rotation := RestorePolicy{RotateBundled: true, RotateEvidence: true, RotateApplication: true}
	checkRotation := func(before, after *config.Snapshot) {
		t.Helper()
		for _, key := range []string{"KAEDE_SAFETY_EVIDENCE_KEY", "KAEDE_SECRET_KEY"} {
			if after.Secrets[after.Config.Credentials[key]] == before.Secrets[before.Config.Credentials[key]] {
				t.Fatalf("restored the original %s", key)
			}
		}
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
			rec, err = MoveCommunity(ctx, opt.ConfigPath, archive, recipient, identity, nil, option, cluster)
			checked(err)
			if !rec.Manifest.StayStopped {
				t.Fatal("move did not produce a final archive")
			}
		} else {
			restoredName, e := Restore(ctx, archive, identity, rec.SHA256, "local", option, cluster, rotation)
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
		// The recipient used for a legacy conversion isn't a saved setting.
		rec, err = Create(ctx, option.ConfigPath, archive, recipient, Offsite{}, true, cluster)
		checked(err)
		if Health(option.ConfigPath).State != "complete" {
			t.Fatal("production backup status missing")
		}
	}
	restored := opt
	restored.ConfigPath = filepath.Join(root, "drill", "kaede.yaml")
	restored.SubnetPool = "10.222.8.0/21"
	info, err := os.Stat(archive)
	checked(err)
	started := time.Now()
	name, err := Restore(ctx, archive, identity, rec.SHA256, "local", restored, nil, rotation)
	if name == "" {
		checked(err)
		t.Fatal("restore returned no recovery project")
	}
	file := filepath.Join(root, "drill", ".kaede", "state", "recovery.yaml")
	if _, statErr := os.Stat(file); statErr != nil {
		checked(err)
		t.Fatal(statErr)
	}
	target := &compose.Project{Name: name, File: file}
	defer cleanup(target)
	checked(err)
	recovered, e := config.Open(restored.ConfigPath)
	checked(e)
	checkRotation(source, recovered)
	if rec.Manifest.Channel != nil {
		saved, err := release.ReadChannel(restored.ConfigPath)
		checked(err)
		if saved == nil || saved.Version != channel.Version || !saved.Revoked[denied] {
			t.Fatal("restore lost release history")
		}
	}
	drill := project{target, ctx}
	checkSearch := func(db project, want string) {
		t.Helper()
		var cursor bytes.Buffer
		checked(db.database(nil, &cursor, "psql", "-XAt", "-U", "kaede", "-d", "kaede", "-c",
			"SELECT reset_required,backfill_completed,backfill_after_id,backfill_after_domain FROM search_index_state WHERE id=1"))
		if cursor.String() != want {
			t.Fatalf("unexpected search cursor for %s: %q", db.Name, cursor.String())
		}
	}
	checkSearch(drill, "t|f||\n")
	if os.Getenv("KAEDE_REHEARSAL_LEGACY") != "1" {
		// The legacy export stops the original database.
		checkSearch(p, "f|t|208|rehearsal.example.org\n")
	}
	// Check the same fingerprint used at cutover. Keep the stream ID, group,
	// owner and pending count fixed while changing only the queued job.
	checkpoint, err := config.ReadDeployment(restored.ConfigPath, true)
	checked(err)
	proof, err := recoveryProof(drill, rec.Manifest.StayStopped)
	checked(err)
	if checkpoint == nil || proof != checkpoint.RecoverySHA256 {
		t.Fatal("unchanged restore failed cutover verification")
	}
	if originalHandoff {
		if _, err := recoveryProof(drill, false); err == nil {
			t.Fatal("disaster recovery accepted captured sessions from a handoff")
		}
	}
	t.Logf("Community: %d-byte archive restored and isolated recovery proof verified in %s before cutover", info.Size(), time.Since(started))
	checkSessions(drill, "0")
	const replaceJob = `
from redis import Redis
from app.core.settings import get_settings
r = Redis.from_url(get_settings().dragonfly_url.get_secret_value())
key = "taskiq:role:test"
[(identifier, fields)] = r.xrange(key)
assert fields == {b"data": b"pending"}
assert r.xpending(key, "taskiq")["pending"] == 1
assert r.delete(key) == 1
r.xadd(key, {"data": "changed"}, id=identifier)
r.xgroup_create(key, "taskiq", id="0")
r.xreadgroup("taskiq", "test", {key: ">"}, count=1)
assert r.xpending(key, "taskiq")["pending"] == 1
`
	checked(drill.run("replace pending job", nil, nil, "run", "--no-deps", "--rm", "-T", "api", "python", "-c", replaceJob))
	changed, err := recoveryProof(drill, rec.Manifest.StayStopped)
	checked(err)
	if changed == proof {
		t.Fatal("cutover accepted a replacement job with the same pending count")
	}
	// Count-only archives can still be restored. A new snapshot must also
	// match the saved fingerprint even if all those counts are correct.
	const counts = `{"taskiq:role:test":[1,[["taskiq",1]]]}`
	checked(drill.transfer("check-broker", strings.NewReader(counts), nil))
	wrong := `{"streams":` + counts + `,"sha256":"` + strings.Repeat("0", 64) + `"}`
	if drill.transfer("check-broker", strings.NewReader(wrong), nil) == nil {
		t.Fatal("restore accepted the wrong source queue fingerprint")
	}
	const verifySecrets = `
import asyncio, base64, sys
from app.core.settings import get_settings
from app.db.session import create_engine_and_sessionmaker
from app.safety.models import ChildSafetyCase, ChildSafetyReport, ChildSafetyEvidence
from app.safety.service import read_evidence
from app.safety.storage import decrypt_metadata
s=get_settings()
async def check():
    engine, factory = create_engine_and_sessionmaker(s.database_url.get_secret_value())
    async with factory() as session:
        from app.auth.security import decrypt_secret
        from app.db.models import User, RTCConfiguration, EmailOutbox, OneTimeToken
        from app.email.outbox import decrypt_email_payload
        from app.voice.rtc import unseal
        from app.db.models import PushDevice, PushRelaySubscription
        from app.push.service import decrypt_device_token
        from app.push.relay import decrypt_provider_token, decrypt_wake_secret
        assert decrypt_device_token(await session.get(PushDevice,"direct"),s)=="direct"
        device=await session.get(PushDevice,"relay")
        assert decrypt_wake_secret(device.relay_wake_secret_encrypted,s)=="wake"
        assert decrypt_wake_secret(device.relay_voip_wake_secret_encrypted,s)=="call"
        sub=await session.get(PushRelaySubscription,"sub")
        assert decrypt_provider_token(sub.provider_token_encrypted,s)=="provider"
        user=await session.get(User,(103,s.domain))
        assert decrypt_secret(user.totp_secret_encrypted,s.secret_key_bytes,context=f"totp:103@{s.domain}".encode())=="sample"
        change=await session.get(OneTimeToken,"change")
        assert decrypt_secret(bytes.fromhex(change.payload["email_encrypted"]),s.secret_key_bytes,
            context=b"kaede-email-change:v1:change")=="test@example.org"
        mail=await session.get(EmailOutbox,"mail")
        if sys.argv[1]=="handoff":
            assert change.consumed_at is None and mail.status=="pending"
            assert mail.created_at==mail.updated_at
        else:
            assert change.consumed_at is not None and mail.status=="expired"
            assert mail.completed_at is not None
        assert decrypt_email_payload(s,"mail","change",mail.encrypted_payload).text=="sample"
        assert unseal(s,(await session.get(RTCConfiguration,s.domain)).credentials)=={"token":"sample"}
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
	capture := "recovery"
	if originalHandoff {
		capture = "handoff"
	}
	checked((project{target, ctx}).run("verify rotated secrets", nil, nil, "run", "--no-deps", "--rm", "-T", "api", "python", "-c", verifySecrets, capture))
	var result bytes.Buffer
	expected := "last_event_seq>1000000000000000"
	if originalHandoff {
		expected = "last_event_seq=0"
	}
	checked((project{target, ctx}).database(nil, &result, "psql", "-XAt", "-U", "kaede", "-d", "kaede", "-c",
		"SELECT next_event_seq=last_event_seq+1 AND "+expected+" FROM guilds WHERE id=102"))
	if result.String() != "t\n" {
		t.Fatal("unexpected restored federation cursor", result.String())
	}
	result.Reset()
	checked((project{target, ctx}).database(nil, &result, "psql", "-XAt", "-U", "kaede", "-d", "kaede", "-c",
		"SELECT status FROM guild_history_exports WHERE id IN (105,106) ORDER BY id"))
	grants := "revoked\nrevoked\n"
	if originalHandoff {
		grants = "active\ncompleted\n"
	}
	if result.String() != grants {
		t.Fatal("unexpected restored export grants", result.String())
	}
	script, e := os.ReadFile("testdata/restored_chat.py")
	checked(e)
	checked((project{target, ctx}).run("verify restored chat", bytes.NewReader(password), nil,
		"run", "--no-deps", "--rm", "-T", "api", "python", "-c", string(script), capture))
	running, e := target.Command(ctx, "ps", "--services", "--status", "running").Output()
	checked(e)
	if bytes.Contains(running, []byte("api")) || bytes.Contains(running, []byte("worker")) {
		t.Fatal("drill started application traffic")
	}
	if _, err = Restore(ctx, archive, identity, rec.SHA256, "local", restored, nil, RestorePolicy{}); err == nil {
		t.Fatal("nonempty restore accepted")
	}
}
