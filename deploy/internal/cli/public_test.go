package cli

import (
	"context"
	"crypto/x509"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func TestDoctorPublicOptIn(t *testing.T) {
	path := filepath.Join(t.TempDir(), "kaede.yaml")
	snapshot, err := config.New("community", "test.localhost")
	if err != nil {
		t.Fatal(err)
	}
	if err = snapshot.Save(path); err != nil {
		t.Fatal(err)
	}
	for _, enabled := range []bool{false, true} {
		args := []string{"--config", path, "--output", "json", "doctor"}
		if enabled {
			args = append(args, "--public")
		}
		var out strings.Builder
		if Run(args, &out, &out) != 0 {
			t.Fatal(out.String())
		}
		var state summary
		if json.Unmarshal([]byte(out.String()), &state) != nil || (state.Checks["public"] != nil) != enabled {
			t.Fatal(out.String())
		}
	}
}

func TestDoctorRejectsMixedDNS(t *testing.T) {
	for _, bad := range []string{"10.0.0.1", "169.254.169.254", "127.0.0.1", "::1", "::ffff:192.168.0.1", "fe80::1%eth0", "100.64.0.1", "64:ff9b::7f00:1", "2002:7f00:1::"} {
		probe := publicProbe{lookup: func(context.Context, string, string) ([]netip.Addr, error) {
			return []netip.Addr{netip.MustParseAddr("8.8.8.8"), netip.MustParseAddr(bad)}, nil
		}, dial: func(context.Context, string, string) (net.Conn, error) { t.Fatal("unexpected dial"); return nil, nil }}
		report, issues := probe.check(context.Background(), &config.Config{Domain: "example.com"})
		if len(issues) != 1 || len(report.Routes) != 0 {
			t.Fatal("private DNS accepted", bad)
		}
	}
}

// Drive the HTTP and TLS implementations through in-memory connections
// without opening any sockets, including loopback listeners.
type diagnosticListener struct {
	clients chan net.Conn
	done    chan struct{}
	once    sync.Once
}

func (l *diagnosticListener) Accept() (net.Conn, error) {
	select {
	case conn := <-l.clients:
		return conn, nil
	case <-l.done:
		return nil, net.ErrClosed
	}
}
func (l *diagnosticListener) Addr() net.Addr {
	return &net.TCPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 443}
}
func (l *diagnosticListener) Close() error { l.once.Do(func() { close(l.done) }); return nil }

func TestPublicEdgeChecks(t *testing.T) {
	for _, scenario := range []string{"success", "no-voice", "wrong-host", "spa", "redirect", "skew", "wrong-instance"} {
		t.Run(scenario, func(t *testing.T) {
			c := &config.Config{Domain: "example.com", Settings: map[string]string{"KAEDE_VOICE_ENABLED": "true", "LIVEKIT_TURN_CERT_PATH": "configured", "LIVEKIT_TURN_KEY_PATH": "configured"}}
			if scenario == "no-voice" {
				c.Settings["KAEDE_VOICE_ENABLED"] = "false"
			}
			if scenario == "wrong-host" {
				c.Domain = "different.invalid"
			}
			listener := &diagnosticListener{clients: make(chan net.Conn), done: make(chan struct{})}
			server := &httptest.Server{Listener: listener, Config: &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Host != "example.com" || r.Header.Get("Authorization") != "" || r.Header.Get("Cookie") != "" {
					t.Error("wrong public request")
				}
				switch r.URL.Path {
				case "/health/ready":
					if scenario == "spa" {
						fmt.Fprint(w, "<html>secret</html>")
						return
					}
					if scenario == "redirect" {
						http.Redirect(w, r, "https://example.com/secret", 302)
						return
					}
					if scenario == "skew" {
						w.Header().Set("Date", time.Now().UTC().Add(time.Hour).Format(http.TimeFormat))
					}
					w.Header().Set("Content-Type", "application/json")
					fmt.Fprint(w, `{"status":"ready"}`)
				case "/.well-known/kaede/server":
					if scenario == "wrong-instance" {
						fmt.Fprint(w, `{"server":"secret"}`)
						return
					}
					fmt.Fprint(w, `{"server":"example.com"}`)
				case "/livekit/":
					if scenario == "no-voice" || scenario == "wrong-instance" {
						t.Error("unexpected voice request")
					}
					fmt.Fprint(w, "OK")
				default:
					t.Error("unexpected route")
				}
			})}}
			server.StartTLS()
			defer server.Close()
			roots := x509.NewCertPool()
			roots.AddCert(server.Certificate())
			calls := 0
			probe := publicProbe{roots: roots, lookup: func(_ context.Context, network, host string) ([]netip.Addr, error) {
				calls++
				if host != c.Domain+"." || network != "ip" {
					t.Error("wrong DNS request")
				}
				return []netip.Addr{netip.MustParseAddr("8.8.8.8")}, nil
			}, dial: func(ctx context.Context, network, target string) (net.Conn, error) {

				host, port, err := net.SplitHostPort(target)
				if err != nil || host != "8.8.8.8" || network != "tcp" || port != "443" && port != "7881" && port != "5349" {
					return nil, fmt.Errorf("unexpected destination")
				}
				client, conn := net.Pipe()
				select {
				case listener.clients <- conn:
					return client, nil
				case <-ctx.Done():
					client.Close()
					conn.Close()
					return nil, ctx.Err()
				}
			}}
			report, issues := probe.check(context.Background(), c)
			if calls != 1 {
				t.Fatalf("resolved %d times", calls)
			}
			r := report.Routes["IPv4"]
			if r == nil {
				t.Fatal(issues)
			}
			data, _ := json.Marshal(report)
			if strings.Contains(string(data)+strings.Join(issues, ""), "secret") {
				t.Fatal("echoed remote text")
			}
			if scenario == "success" || scenario == "no-voice" {
				if len(issues) != 0 || !r.Ready || !r.Discovery || r.ClockOffset == nil || r.CertificateExpires == nil {
					t.Fatal(string(data), issues)
				}
				if scenario == "success" && (r.Voice != "reachable" || r.RTC != "reachable" || r.TURN != "reachable") {
					t.Fatal(string(data))
				}
				if scenario == "no-voice" && (r.Voice != "" || r.RTC != "" || r.TURN != "") {
					t.Fatal("voice checks enabled unexpectedly")
				}
			} else if len(issues) == 0 {
				t.Fatal("did not reject unhealthy edge", string(data))
			}
		})
	}
}
