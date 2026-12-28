package infra

import (
	"strings"
	"testing"
)

func TestHelperCredentialScope(t *testing.T) {
	for _, tc := range []struct{ stage, provider, backend, want string }{
		{"provision", "hcloud", "file:///state", "HCLOUD_TOKEN"},
		{"provision", "openstack", "https://api.pulumi.com", "OS_PASSWORD PULUMI_ACCESS_TOKEN"},
		{"provision", "proxmoxve", "file:///state", "PROXMOX_VE_API_TOKEN SSL_CERT_FILE SSH_AUTH_SOCK"},
		{"provision", "aws", "file:///state", "AWS_SECRET_ACCESS_KEY"},
		{"platform", "aws", "file:///state", "SSH_AUTH_SOCK"},
		{"platform", "hcloud", "s3://stack", "AWS_SECRET_ACCESS_KEY SSH_AUTH_SOCK"},
	} {
		ambient := []string{"PULUMI_BACKEND_URL=" + tc.backend, "HOME=/ambient", "PATH=/ambient", "PULUMI_HOME=/ambient"}
		sensitive := strings.Fields("OS_PASSWORD AWS_SECRET_ACCESS_KEY HCLOUD_TOKEN PROXMOX_VE_API_TOKEN SSL_CERT_FILE SSH_AUTH_SOCK PULUMI_ACCESS_TOKEN PULUMI_CONFIG_PASSPHRASE GITHUB_TOKEN MYSQL_PASSWORD KAEDE_DATABASE_URL LD_PRELOAD")
		for _, key := range sensitive {
			ambient = append(ambient, key+"=synthetic")
		}
		got := map[string]string{}
		for _, kv := range helperEnvironment(Request{Stage: tc.stage, Provider: tc.provider}, "/private", ambient) {
			k, v, _ := strings.Cut(kv, "=")
			if v == "/ambient" {
				t.Fatal("ambient path inherited")
			}
			got[k] = v
		}
		if strings.Contains(got["PATH"], "/usr/local/bin") != (tc.stage == "provision" && tc.provider == "aws") || strings.Contains(got["PATH"], "/ambient") {
			t.Fatal("unexpected AWS CLI search path")
		}
		if got["HOME"] != "/private" || got["PULUMI_HOME"] != "/private" || got["PULUMI_BACKEND_URL"] != tc.backend {
			t.Fatal("invalid workspace")
		}
		for _, key := range sensitive {
			if (got[key] == "synthetic") != strings.Contains(" "+tc.want+" ", " "+key+" ") {
				t.Errorf("%+v: unexpected scope for %s", tc, key)
			}
		}
	}
}

func TestBackendOptions(t *testing.T) {
	for _, raw := range []string{
		"https://api.pulumi.com", "s3://state-bucket/project",
		"s3://state-bucket/project?endpoint=https%3A%2F%2Fobjects.example.org%3A8443&region=garage&s3ForcePathStyle=true",
	} {
		if !ValidBackend(raw) {
			t.Fatalf("rejected %s", raw)
		}
	}
	for _, raw := range []string{
		"s3://state?endpoint=http://objects.example.org", "s3://state?endpoint=https://user:pass@objects.example.org",
		"s3://state?endpoint=https://objects.example.org%3Ftoken=example",
		"s3://state?endpoint=https://one&endpoint=https://two", "s3://state?region=us-east-1&region=garage",
		"s3://state?s3ForcePathStyle=yes", "s3://state?profile=other", "s3://state?region=bad%zz",
		"https://api.pulumi.com?region=garage", "file:///tmp/state?region=garage", "s3://user@state",
	} {
		if ValidBackend(raw) {
			t.Fatalf("accepted %s", raw)
		}
	}
}
