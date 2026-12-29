package cli

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy"
	"github.com/CookieNom/KaedeChat/deploy/internal/adoption"
)

func TestReviewNginxSite(t *testing.T) {
	ref, err := deploy.Assets.ReadFile("nginx/kaede.conf.example")
	if err != nil {
		t.Fatal(err)
	}
	const secret = "private-test-edge-value"
	site := strings.ReplaceAll(string(ref), "replace-with-kaede-edge-secret", secret)
	path := filepath.Join(t.TempDir(), "site.conf")
	check := func(data string, code int, args ...string) adoption.NginxReview {
		t.Helper()
		if err := os.WriteFile(path, []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
		var out bytes.Buffer
		got := Run(append([]string{"--output", "json", "migrate", "check-nginx", path}, args...), &out, &out)
		if strings.Contains(out.String(), secret) {
			t.Fatal("leaked edge credential")
		}
		if got != code {
			t.Fatalf("exit %d: %s", got, out.String())
		}
		after, err := os.ReadFile(path)
		if err != nil || string(after) != data {
			t.Fatal("changed site")
		}
		var report adoption.NginxReview
		if err := json.Unmarshal(out.Bytes(), &report); err != nil {
			t.Fatal(err)
		}
		return report
	}
	check(site, 0)
	missing := check(site, 1, "--cloudflare")
	if len(missing.Server) != 23 || len(missing.Issues) != 1 {
		t.Fatal("expected only Cloudflare header and ranges")
	}
	enabled := strings.NewReplacer("#set_real_ip_from ", "set_real_ip_from ", "#real_ip_header ", "real_ip_header ").Replace(site)
	check(enabled, 0, "--cloudflare")
	check(enabled, 1)
	check(strings.Replace(enabled, "173.245.48.0/20", "0.0.0.0/0", 1), 1, "--cloudflare")
	check(strings.Replace(enabled, "location /media/public/ {", "location /media/public/ {\nreal_ip_header X-Forwarded-For;", 1), 1, "--cloudflare")
	older := strings.Replace(site, "proxy_max_temp_file_size 0;", "# disabled", 1)
	older = strings.Replace(older, "zone=kaede_public_page_requests:10m", "zone=old:10m", 1)
	diff := check(older, 1)
	if len(diff.HTTP) != 1 || !strings.Contains(strings.Join(diff.Server, "\n"), "proxy_max_temp_file_size 0;") {
		t.Fatal("missing public media or limit changes")
	}
	legacy := "server { listen 443 ssl; server_name dev.example.org; location / { proxy_pass http://kaede_caddy; } }"
	missing = check(legacy, 1, "--cloudflare")
	if len(missing.HTTP) != 4 || len(missing.Issues) != 5 {
		t.Fatal("missing catch-all site findings")
	}
	scoped := strings.Join(missing.HTTP, "\n") + "\n" + strings.Replace(legacy, "location /", strings.Join(missing.Server, "\n")+"\nlocation /", 1)
	remaining := check(scoped, 1, "--cloudflare")
	if len(remaining.Issues) != 1 || !strings.Contains(remaining.Issues[0], "gateway") {
		t.Fatal("suggested settings did not resolve route and address findings")
	}
	check(site+"\n"+secret, 2)
}
