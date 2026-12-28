package cli

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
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
		// A new installation has no verified backup. Return the report once, with exit code 1.
		if Run(args, &out, &out) != 1 {
			t.Fatal(out.String())
		}
		var state summary
		if json.Unmarshal([]byte(out.String()), &state) != nil || len(state.Issues) == 0 || (state.Checks["public"] != nil) != enabled {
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
	for _, scenario := range []string{"success", "web-only", "private-turn", "no-voice", "wrong-host", "spa", "redirect", "skew", "wrong-instance"} {
		t.Run(scenario, func(t *testing.T) {
			c := &config.Config{Domain: "example.com", Settings: map[string]string{"KAEDE_VOICE_ENABLED": "true"}}
			if scenario == "success" || scenario == "web-only" || scenario == "private-turn" || scenario == "no-voice" {
				c.Settings["LIVEKIT_TURN_CERT_PATH"] = "configured"
				c.Settings["LIVEKIT_TURN_KEY_PATH"] = "configured"
			}
			if scenario == "no-voice" {
				c.Settings["KAEDE_VOICE_ENABLED"] = "false"
			}
			if scenario == "wrong-host" {
				c.Domain = "different.invalid"
			}
			if scenario == "success" || scenario == "private-turn" {
				c.Settings["LIVEKIT_TURN_DOMAIN"] = "www.example.com"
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
			var webDials atomic.Int32
			probe := publicProbe{roots: roots, lookup: func(_ context.Context, network, host string) ([]netip.Addr, error) {
				calls++
				if host == "www.example.com." {
					if scenario == "private-turn" {
						return []netip.Addr{netip.MustParseAddr("10.1.2.3")}, nil
					}
					return []netip.Addr{netip.MustParseAddr("9.9.9.9")}, nil
				}
				if host != c.Domain+"." || network != "ip" {
					t.Error("wrong DNS request")
				}
				return []netip.Addr{netip.MustParseAddr("8.8.8.8")}, nil
			}, dial: func(ctx context.Context, network, target string) (net.Conn, error) {

				host, port, err := net.SplitHostPort(target)
				if target == "8.8.8.8:443" {
					webDials.Add(1)
				}
				if target == "9.9.9.9:443" && scenario == "success" || scenario == "web-only" && target == "8.8.8.8:443" && webDials.Load() > 1 {
					client, conn := net.Pipe()
					go func() {
						defer conn.Close()
						stream := tls.Server(conn, server.TLS)
						var msg [20]byte
						if _, err := io.ReadFull(stream, msg[:]); err != nil || msg[1] != 1 {
							return
						}
						if scenario == "web-only" {
							io.WriteString(stream, "HTTP/1.1 400 Bad Request\r\n\r\n")
							return
						}
						if stream.ConnectionState().ServerName != "www.example.com" {
							return
						}
						msg[0] = 1
						msg[3] = 12
						stream.Write(append(msg[:], 0, 32, 0, 8, 0, 1, 0, 0, 0, 0, 0, 0))
					}()
					return client, nil
				}
				if err != nil || host != "8.8.8.8" || network != "tcp" || port != "443" && port != "7881" {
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
			want := 1
			if c.Settings["LIVEKIT_TURN_DOMAIN"] != "" {
				want = 2
			}
			if calls != want {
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
			if scenario == "web-only" && r.TURN != "STUN binding failed" {
				t.Fatal(report, issues)
			}
			if scenario == "success" || scenario == "no-voice" {
				if len(issues) != 0 || !r.Ready || !r.Discovery || r.ClockOffset == nil || r.CertificateExpires == nil {
					t.Fatal(string(data), issues)
				}
				if scenario == "success" && (r.Voice != "reachable" || r.RTC != "reachable" || report.TURN["IPv4"] != "reachable" || report.TURNExpires["IPv4"].IsZero()) {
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

func TestPublicAlertDelivery(t *testing.T) {
	now := time.Now()
	deadline := now.Add(14 * 24 * time.Hour)
	if !renewalDue(deadline, now) || renewalDue(deadline.Add(time.Second), now) {
		t.Fatal("expected a two week renewal warning")
	}
	path := filepath.Join(t.TempDir(), "kaede.yaml")
	snapshot, err := config.New("community", "test.localhost")
	if err != nil {
		t.Fatal(err)
	}
	if err = snapshot.Save(path); err != nil {
		t.Fatal(err)
	}
	payloads := make(chan []monitorAlert, 2)
	receiver := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var alerts []monitorAlert
		if err := json.NewDecoder(r.Body).Decode(&alerts); err != nil {
			t.Error(err)
		}
		payloads <- alerts
	}))
	defer receiver.Close()
	args := []string{"--config", path, "doctor", "--alertmanager", receiver.URL, "--instance", "drill"}
	var out strings.Builder
	if Run(args, &out, &out) == 0 || len(payloads) != 0 {
		t.Fatal("sent alerts without public opt-in")
	}
	out.Reset()
	if Run(append(args, "--public"), &out, &out) != 1 || len(payloads) != 1 {
		t.Fatal(out.String())
	}
	alerts := <-payloads
	if len(alerts) != 2 || alerts[0].Labels["alertname"] != "KaedePublicWatchdog" || alerts[1].Labels["alertname"] != "KaedePublicUnhealthy" || !strings.Contains(alerts[1].Annotations["summary"], "DNS") {
		t.Fatal(alerts)
	}
}
