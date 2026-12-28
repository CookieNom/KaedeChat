package cli

import (
	"context"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
	"mime"
	"net"
	"net/http"
	"net/netip"
	"strconv"
	"strings"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

// Public checks use only configured instance and TURN domains. Resolve once, reject
// mixed public/private answers and never follow redirects or proxy settings.
type publicProbe struct {
	lookup func(context.Context, string, string) ([]netip.Addr, error)
	dial   func(context.Context, string, string) (net.Conn, error)
	roots  *x509.CertPool
}

func renewalDue(expires, now time.Time) bool {
	return !expires.After(now.Add(14 * 24 * time.Hour))
}

type publicReport struct {
	TURNExpires map[string]time.Time   `json:"turn_certificate_expires,omitempty"`
	TURN        map[string]string      `json:"turn_tls,omitempty"`
	DNS         string                 `json:"dns"`
	Answers     int                    `json:"answers"`
	Routes      map[string]*edgeResult `json:"routes,omitempty"`
}
type edgeResult struct {
	HTTPS              string     `json:"https"`
	CertificateExpires *time.Time `json:"certificate_expires,omitempty"`
	Status             int        `json:"http_status,omitempty"`
	Ready              bool       `json:"api_ready"`
	ClockOffset        *int64     `json:"date_offset_seconds,omitempty"`
	Discovery          bool       `json:"discovery"`
	Voice              string     `json:"voice_signaling,omitempty"`
	RTC                string     `json:"rtc_tcp,omitempty"`
	TURN               string     `json:"turn_tls,omitempty"`
	Media              string     `json:"voice_media,omitempty"`
}

func publicIP(ip netip.Addr) bool {
	if ip.Zone() != "" {
		return false
	}
	ip = ip.Unmap()
	if !ip.IsGlobalUnicast() || ip.IsPrivate() {
		return false
	}
	if ip.Is6() && !netip.MustParsePrefix("2000::/3").Contains(ip) {
		return false
	}
	for _, block := range []string{
		"0.0.0.0/8", "100.64.0.0/10", "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24",
		"198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "240.0.0.0/4",
		"2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20",
	} {
		if netip.MustParsePrefix(block).Contains(ip) {
			return false
		}
	}
	return true
}

func (p publicProbe) check(ctx context.Context, c *config.Config) (publicReport, []string) {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	routes, count, reason := p.resolve(ctx, c.Domain)
	if reason != "" {
		return publicReport{DNS: reason}, []string{"Public DNS " + reason + ". Verify the instance A and AAAA records and retry kaedectl doctor --public."}
	}
	report := publicReport{DNS: "resolved", Answers: count, Routes: map[string]*edgeResult{}}
	var issues []string
	for _, family := range []string{"IPv4", "IPv6"} {
		ip, ok := routes[family]
		if !ok {
			continue
		}
		result := &edgeResult{HTTPS: "unreachable"}
		report.Routes[family] = result
		p.route(ctx, c, ip, result, func(reason string) {
			issues = append(issues, family+" "+reason+" Retry kaedectl doctor --public after correction.")
		})
	}
	if c.Settings["KAEDE_VOICE_ENABLED"] == "true" && c.Settings["LIVEKIT_TURN_CERT_PATH"] != "" && c.Settings["LIVEKIT_TURN_KEY_PATH"] != "" {
		host := c.Settings["LIVEKIT_TURN_DOMAIN"]
		if host == "" {
			host = c.Domain
		}
		if host != c.Domain {
			routes, _, reason = p.resolve(ctx, host)
			if reason != "" {
				issues = append(issues, "TURN DNS "+reason+". Check the public TURN hostname.")
			}
		}
		report.TURN = map[string]string{}
		report.TURNExpires = map[string]time.Time{}
		for _, family := range []string{"IPv4", "IPv6"} {
			ip, ok := routes[family]
			if !ok {
				continue
			}
			result := p.voicePort(ctx, ip, "", 443, &tls.Config{ServerName: host, RootCAs: p.roots, MinVersion: tls.VersionTLS12, VerifyConnection: func(state tls.ConnectionState) error {
				expires := state.PeerCertificates[0].NotAfter.UTC()
				report.TURNExpires[family] = expires
				if renewalDue(expires, time.Now()) {
					issues = append(issues, family+" TURN certificate expires within 14 days. Renew it and reload LiveKit.")
				}
				return nil
			}})
			report.TURN[family] = result
			if host == c.Domain {
				report.Routes[family].TURN = result
			}
			if result != "reachable" {
				issues = append(issues, family+" TURN TLS failed. Check certificate and TCP 443 forwarding to LiveKit.")
			}
		}
	}
	return report, issues
}

func (p publicProbe) resolve(ctx context.Context, host string) (map[string]netip.Addr, int, string) {
	if !strings.Contains(host, ".") || strings.HasSuffix(host, ".localhost") || net.ParseIP(host) != nil {
		return nil, 0, "requires a public hostname"
	}
	dns, stop := context.WithTimeout(ctx, 5*time.Second)
	addresses, err := p.lookup(dns, "ip", host+".")
	stop()
	if err != nil || len(addresses) == 0 {
		return nil, 0, "lookup failed"
	}
	// Sample one endpoint per protocol family. A broken IPv6 route must not
	// disappear behind an automatic IPv4 fallback.
	routes := map[string]netip.Addr{}
	for _, ip := range addresses {
		if !publicIP(ip) {
			return nil, 0, "returned a non-public address"
		}
		family := "IPv4"
		if ip.Unmap().Is6() {
			family = "IPv6"
		}
		if _, ok := routes[family]; !ok {
			routes[family] = ip.Unmap()
		}
	}
	return routes, len(addresses), ""
}

func publicGet(ctx context.Context, client *http.Client, host, path string) (*http.Response, []byte, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "https://"+host+path, nil)
	if err != nil {
		return nil, nil, err
	}
	req.Header.Set("Cache-Control", "no-cache")
	resp, err := client.Do(req)
	if err != nil {
		return nil, nil, err
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(io.LimitReader(resp.Body, 16385))
	if err != nil || len(data) > 16384 {
		return resp, nil, errors.New("invalid probe body")
	}
	return resp, data, nil
}

func (p publicProbe) route(ctx context.Context, c *config.Config, ip netip.Addr, r *edgeResult, issue func(string)) {
	tlsConfig := &tls.Config{ServerName: c.Domain, RootCAs: p.roots, MinVersion: tls.VersionTLS12}
	t := &http.Transport{
		TLSClientConfig: tlsConfig, MaxResponseHeaderBytes: 32768, DisableCompression: true,
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return p.dial(ctx, "tcp", net.JoinHostPort(ip.String(), "443"))
		},
	}
	defer t.CloseIdleConnections()
	client := &http.Client{Transport: t, Timeout: 5 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	start := time.Now()
	resp, data, err := publicGet(ctx, client, c.Domain, "/health/ready")
	if resp == nil {
		var invalid *tls.CertificateVerificationError
		if errors.As(err, &invalid) {
			r.HTTPS = "certificate rejected"
			issue("TLS validation failed. Check the hostname, chain, certificate validity and system clock.")
		} else {
			issue("HTTPS connection failed. Check the edge listener, routing and TCP 443.")
		}
		return
	}
	r.HTTPS = "verified"
	expires := resp.TLS.PeerCertificates[0].NotAfter.UTC()
	r.CertificateExpires = &expires
	if renewalDue(expires, time.Now()) {
		issue("HTTPS certificate expires within 14 days. Check renewal and the certificate served by the edge.")
	}
	r.Status = resp.StatusCode
	date, e := http.ParseTime(resp.Header.Get("Date"))
	if e != nil {
		issue("Cannot compare clocks. Check the edge Date header and time synchronization.")
	} else {
		offset := date.Sub(start.Add(time.Since(start) / 2))
		seconds := int64(offset / time.Second)
		r.ClockOffset = &seconds
		limit, _ := strconv.Atoi(c.Settings["KAEDE_FEDERATION_CLOCK_SKEW_SECONDS"])
		if limit < 30 || limit > 900 {
			limit = 300
		}
		if offset.Abs() > time.Duration(limit)*time.Second {
			issue("The HTTP Date differs by more than the federation allowance. Check host and edge time synchronization.")
		}
	}
	var body struct {
		Status string `json:"status"`
	}
	typ, _, _ := mime.ParseMediaType(resp.Header.Get("Content-Type"))
	r.Ready = err == nil && r.Status == 200 && typ == "application/json" && json.Unmarshal(data, &body) == nil && body.Status == "ready"
	if !r.Ready {
		issue("Unexpected /health/ready response. Check API readiness and edge routing before the SPA fallback.")
	}
	discovery, data, err := publicGet(ctx, client, c.Domain, "/.well-known/kaede/server")
	var info struct {
		Server string `json:"server"`
	}
	r.Discovery = err == nil && discovery.StatusCode == 200 && json.Unmarshal(data, &info) == nil && info.Server == c.Domain
	if !r.Discovery {
		issue("Discovery failed. Verify the configured domain and /.well-known/kaede/server route.")
	}
	if c.Settings["KAEDE_VOICE_ENABLED"] != "true" {
		return
	}
	r.Media = "UDP and real calls require a separate client test"
	r.Voice = "not checked"
	if !r.Discovery {
		return
	}
	voice, data, err := publicGet(ctx, client, c.Domain, "/livekit/")
	if err != nil || voice.StatusCode != 200 || strings.TrimSpace(string(data)) != "OK" {
		r.Voice = "failed"
		issue("LiveKit signaling failed. Check the /livekit/ route and the control listener.")
	} else {
		r.Voice = "reachable"
	}
	r.RTC = p.voicePort(ctx, ip, c.Settings["LIVEKIT_RTC_TCP_PORT"], 7881, nil)
	if r.RTC != "reachable" {
		issue("RTC TCP failed. Check media host routing and the public LiveKit TCP port.")
	}

}

func (p publicProbe) voicePort(ctx context.Context, ip netip.Addr, raw string, port int, secure *tls.Config) string {
	if raw != "" {
		port, _ = strconv.Atoi(raw)
	}
	if (port < 1024 && !(port == 443 && secure != nil)) || port > 65535 {
		return "unsupported port"
	}
	op, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	conn, err := p.dial(op, "tcp", net.JoinHostPort(ip.String(), strconv.Itoa(port)))
	if err != nil {
		return "connection failed"
	}
	defer conn.Close()
	if secure != nil {
		stream := tls.Client(conn, secure)
		deadline, _ := op.Deadline()
		if conn.SetDeadline(deadline) != nil || stream.HandshakeContext(op) != nil {
			return "TLS failed"
		}
		if !stunBinding(stream) {
			return "STUN binding failed"
		}
	}
	return "reachable"
}

func publicDiagnostics(ctx context.Context, c *config.Config) (publicReport, []string) {
	return (publicProbe{lookup: net.DefaultResolver.LookupNetIP, dial: (&net.Dialer{}).DialContext}).check(ctx, c)
}

// A successful HTTPS handshake on port 443 does not establish TURN routing.
// RFC 8489 Binding uses no credentials and creates no relay allocation.
func stunBinding(stream io.ReadWriter) bool {
	request := [20]byte{0, 1, 0, 0, 0x21, 0x12, 0xa4, 0x42}
	if _, err := rand.Read(request[8:]); err != nil {
		return false
	}
	if n, err := stream.Write(request[:]); err != nil || n != len(request) {
		return false
	}
	var reply [20]byte
	if _, err := io.ReadFull(stream, reply[:]); err != nil || reply[0] != 1 || reply[1] != 1 || string(reply[4:]) != string(request[4:]) {
		return false
	}
	size := int(binary.BigEndian.Uint16(reply[2:]))
	if size > 4096 || size%4 != 0 {
		return false
	}
	data := make([]byte, size)
	if _, err := io.ReadFull(stream, data); err != nil {
		return false
	}
	for len(data) >= 4 {
		n := int(binary.BigEndian.Uint16(data[2:]))
		if n > len(data)-4 {
			return false
		}
		if binary.BigEndian.Uint16(data) == 0x0020 && ((n == 8 && data[5] == 1) || (n == 20 && data[5] == 2)) {
			return true
		}
		data = data[4+((n+3)&^3):]
	}
	return false
}
