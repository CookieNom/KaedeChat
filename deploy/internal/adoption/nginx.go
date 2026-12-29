package adoption

import (
	"errors"
	"io"
	"os"
	"slices"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy"
)

// NginxReview is a static comparison with the shipped site fragment. Never
// return lines from the supplied file: proxy headers contain the edge secret.
type NginxReview struct {
	Issues []string `json:"issues"`
	HTTP   []string `json:"http_directives,omitempty"`
	Server []string `json:"chat_server_directives,omitempty"`
}

type section struct {
	name     string
	lines    []string
	children []*section
}

// Parse the site's directive boundaries without expanding includes or invoking
// nginx. Quoted header values can contain semicolons, braces and comments.
func siteSections(data string) (*section, error) {
	root := &section{}
	stack := []*section{root}
	var buf strings.Builder
	var quote rune
	var comment, escaped bool
	for _, r := range data {
		switch {
		case comment:
			if r == '\n' {
				comment = false
				buf.WriteByte(' ')
			}
		case escaped:
			buf.WriteRune(r)
			escaped = false
		case r == '\\':
			buf.WriteRune(r)
			escaped = true
		case quote != 0:
			buf.WriteRune(r)
			if r == quote {
				quote = 0
			}
		case r == '"' || r == '\'':
			quote = r
			buf.WriteRune(r)
		case r == '#':
			comment = true
		case r == '{' || r == '}' || r == ';':
			line := strings.Join(strings.Fields(buf.String()), " ")
			buf.Reset()
			parent := stack[len(stack)-1]
			switch r {
			case '}':
				if len(stack) == 1 || line != "" {
					return nil, errSite
				}
				stack = stack[:len(stack)-1]
			case '{':
				if line == "" || len(stack) > 16 {
					return nil, errSite
				}
				s := &section{name: line}
				parent.children = append(parent.children, s)
				stack = append(stack, s)
			case ';':
				if line == "" {
					return nil, errSite
				}
				parent.lines = append(parent.lines, line+";")
			}
		default:
			buf.WriteRune(r)
		}
	}
	if len(stack) != 1 || strings.TrimSpace(buf.String()) != "" {
		return nil, errSite
	}
	return root, nil
}

var errSite = errors.New("expected a Kaede nginx site fragment with a single identifiable chat server")

func (s *section) chat() (*section, error) {
	var gateways, sites []*section
	for _, server := range s.children {
		if server.name != "server" {
			continue
		}
		for _, loc := range server.children {
			if strings.HasPrefix(loc.name, "location ") && strings.Contains(loc.name, "gateway") {
				gateways = append(gateways, server)
				break
			}
		}
		names := server.directives("server_name")
		if len(names) != 1 || strings.HasPrefix(names[0], "server_name media.") || strings.HasPrefix(names[0], "server_name push.") {
			continue
		}
		for _, line := range server.directives("listen") {
			if strings.Contains(" "+strings.TrimSuffix(line, ";")+" ", " ssl ") {
				sites = append(sites, server)
				break
			}
		}
	}
	if len(gateways) == 1 {
		return gateways[0], nil
	}
	if len(gateways) == 0 && len(sites) == 1 {
		return sites[0], nil
	}
	return nil, errSite
}

func (s *section) directives(prefix string) []string {
	var found []string
	for _, line := range s.lines {
		if strings.HasPrefix(line, prefix+" ") {
			found = append(found, line)
		}
	}
	return found
}

func ReviewNginx(path string, cloudflare bool) (*NginxReview, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, errors.New("cannot open nginx site fragment")
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() {
		return nil, errSite
	}
	raw, err := io.ReadAll(io.LimitReader(f, 1<<20+1))
	if err != nil || len(raw) > 1<<20 {
		return nil, errSite
	}
	root, err := siteSections(string(raw))
	if err != nil {
		return nil, err
	}
	chat, err := root.chat()
	if err != nil {
		return nil, err
	}
	ref, err := deploy.Assets.ReadFile("nginx/kaede.conf.example")
	if err != nil {
		return nil, err
	}
	template, err := siteSections(string(ref))
	if err != nil {
		return nil, err
	}
	server, err := template.chat()
	if err != nil {
		return nil, err
	}
	report := &NginxReview{Issues: []string{}}
	report.publicRoutes(template, server, root, chat)
	report.visitorAddresses(root, chat, string(ref), cloudflare)
	return report, nil
}

func (report *NginxReview) publicRoutes(template, server, root, chat *section) {
	for _, line := range template.lines {
		if strings.Contains(line, "zone=kaede_public_") && !slices.Contains(root.lines, line) {
			report.HTTP = append(report.HTTP, line)
		}
	}
	if len(report.HTTP) > 0 {
		report.Issues = append(report.Issues, "Compare public page and media rate limit zones in the http context.")
	}
	for _, want := range server.children {
		if !strings.Contains(want.name, "/media/public/") && !strings.Contains(want.name, "api/v1/public") {
			continue
		}
		var actual *section
		for _, candidate := range chat.children {
			if candidate.name == want.name {
				actual = candidate
			}
		}
		match := actual != nil
		for _, block := range want.children {
			if actual == nil || !slices.ContainsFunc(actual.children, func(child *section) bool { return child.name == block.name && slices.Equal(child.lines, block.lines) }) {
				match = false
			}
		}
		for _, line := range want.lines {
			if strings.HasPrefix(line, "proxy_set_header X-Kaede-Edge-Secret ") {
				if actual == nil || len(actual.directives("proxy_set_header X-Kaede-Edge-Secret")) != 1 {
					match = false
				}
				continue
			}
			if actual == nil || !slices.Contains(actual.lines, line) {
				match = false
			}
		}
		if !match {
			report.Issues = append(report.Issues, "Compare "+want.name+" with the template. Retain the installed edge secret.")
			report.Server = append(report.Server, want.name+" {")
			for _, line := range want.lines {
				report.Server = append(report.Server, "    "+line)
			}
			for _, block := range want.children {
				report.Server = append(report.Server, "    "+block.name+" { "+strings.Join(block.lines, " ")+" }")
			}
			report.Server = append(report.Server, "}")
		}
	}
}

func (report *NginxReview) visitorAddresses(root, chat *section, ref string, cloudflare bool) {
	var ranges []string
	for _, line := range strings.Split(ref, "\n") {
		if strings.HasPrefix(line, "#set_real_ip_from ") {
			ranges = append(ranges, line[1:])
		}
	}
	const header = "real_ip_header CF-Connecting-IP;"
	trusted := chat.directives("set_real_ip_from")
	if len(trusted) == 0 {
		trusted = root.directives("set_real_ip_from")
	}
	headers := chat.directives("real_ip_header")
	if len(headers) == 0 {
		headers = root.directives("real_ip_header")
	}
	if cloudflare {
		ok := len(trusted) == len(ranges) && len(ranges) > 0 && slices.Equal(headers, []string{header})
		for _, line := range ranges {
			if !slices.Contains(trusted, line) {
				ok = false
			}
		}
		if !ok {
			report.Issues = append(report.Issues, "Replace visitor IP settings in the chat server with the exact Cloudflare ranges and header. Check inherited settings separately.")
			report.Server = append(report.Server, ranges...)
			report.Server = append(report.Server, header)
		}
	} else if len(trusted) > 0 || len(headers) > 0 {
		report.Issues = append(report.Issues, "Review trusted proxy settings. Remove Cloudflare trust for a DNS-only site.")
	}
	gateway, override := false, false
	for _, location := range chat.children {
		if strings.Contains(location.name, "gateway") {
			gateway = true
		}
		if strings.Contains(location.name, "gateway") && !slices.Equal(location.directives("proxy_set_header X-Forwarded-For"), []string{"proxy_set_header X-Forwarded-For $remote_addr;"}) {
			report.Issues = append(report.Issues, "In the gateway location, use proxy_set_header X-Forwarded-For $remote_addr;")
		}
		if len(location.directives("real_ip_header"))+len(location.directives("set_real_ip_from")) > 0 {
			override = true
		}
	}
	if override {
		report.Issues = append(report.Issues, "Review location overrides of visitor IP settings.")
	}
	if !gateway {
		report.Issues = append(report.Issues, "Compare gateway routing and WebSocket limits with the chat server template.")
	}
}
