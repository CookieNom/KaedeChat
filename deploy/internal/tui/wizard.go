package tui

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"sort"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

type section struct{ id, label, help string }

var sections = []section{
	{"target", "Installation target", "Choose Community on Docker or Production on Kubernetes."},
	{"network", "Domain and HTTPS", "The instance domain is part of its federation identity."},
	{"storage", "Storage and recovery", "Choose object storage, review replica and media budgets, and plan recovery."},
	{"access", "Access and federation", "Review peer access and account recovery."},
	{"integrations", "Integrations", "GIF search, sign-in protection, email and mobile push."},
	{"media", "Chat and media", "Voice, private search, sticker tools and uploads."},
	{"safety", "Safety", "Malware scanning is required. PhotoDNA matching is optional."},
	{"capacity", "Capacity", "Limit replicated history, cached media and request sizes."},
	{"operations", "Operations", "Monitor resource usage and application health."},
}

func Sections() []string {
	var names []string
	for _, s := range sections {
		names = append(names, s.id)
	}
	return names
}

type wizard struct {
	*UI
	path             string
	initial, current *config.Snapshot
	fresh, dry       bool
	progress         int
}

func (u *UI) Setup(path, profile, domain string, dry bool) (*config.Snapshot, error) {
	host, _ := os.Hostname()
	profiles := []string{"community", "production"}
	labels := []string{"Community   Docker Compose", "Production   Kubernetes", "Discard"}
	if !slices.Contains(profiles, profile) {
		return nil, errors.New("choose the community or production profile")
	}
	for {
		if profiles[0] != profile {
			profiles[0], profiles[1] = profiles[1], profiles[0]
			labels[0], labels[1] = labels[1], labels[0]
		}
		choice, err := u.Choose("Required 1 of 4   Installation target", "Host "+clean(host)+". Cluster checks run before deployment.", labels...)
		if err != nil || choice == 2 {
			return nil, ErrCancel
		}
		profile = profiles[choice]
		domain, err = u.Text("Required 2 of 4   Public domain", "Use the permanent public hostname. It identifies your instance to peers.", domain, false)
		if u.Back(err) {
			continue
		}
		if err != nil {
			return nil, err
		}
		domain = strings.TrimSpace(strings.ToLower(domain))
		if !strings.Contains(domain, ".") || strings.HasSuffix(domain, ".localhost") {
			u.Message("Provide a public hostname such as chat.example.org.")
			continue
		}
		s, err := config.New(profile, domain)
		if err != nil {
			u.Message(err.Error())
			continue
		}
		w := &wizard{UI: u, path: path, current: s, initial: s, fresh: true, dry: dry}
		if profile == "production" {
			err = w.cluster(s)
			if u.Back(err) {
				continue
			}
			if errors.Is(err, ErrCancel) {
				return nil, err
			}
			if err != nil {
				u.Message(err.Error())
				continue
			}
		}
		w.progress = 1
		return w.edit(1)
	}
}
func (u *UI) Edit(s *config.Snapshot, path, section string, dry bool) (*config.Snapshot, error) {
	idx := -1
	if section != "" {
		idx = slices.Index(Sections(), section)
		if idx < 0 {
			return nil, errors.New("unknown section, see configure --help")
		}
	}
	w := &wizard{UI: u, path: path, initial: s, current: s, dry: dry, progress: 4}
	return w.edit(idx)
}
func (w *wizard) edit(idx int) (*config.Snapshot, error) {
	review := len(sections)
	for {
		if idx < 0 {
			var choices []string
			for i, s := range sections {
				label := s.label
				if i < 4 && w.fresh {
					marker := "[ ] "
					if i < w.progress {
						marker = "[x] "
					}
					label = marker + label
				}
				choices = append(choices, label)
			}
			choices = append(choices, "Review changes", "Search settings", "Discard")
			if w.fresh && w.progress < 4 {
				choices = []string{"Continue with " + sections[w.progress].label, "Discard"}
			}
			selected, err := w.Choose("Configure "+w.current.Config.Domain, "Choose a section. Use / to search on interactive terminals.", choices...)
			if err != nil || selected == len(choices)-1 {
				return nil, ErrCancel
			}
			idx = selected
			if w.fresh && w.progress < 4 {
				idx = w.progress
			}
		}
		if idx == review {
			action := "Save configuration"
			if w.dry {
				action = "Finish preview"
			}
			if err := w.current.ValidateFeatures(); err != nil {
				w.Message(err.Error())
				idx = -1
				continue
			}
			w.Message(w.summary())
			choice, err := w.Choose("Review", "Saving leaves running services unchanged.", action, "Back to sections", "Discard")
			if w.Back(err) || choice == 1 {
				idx = -1
				continue
			}
			if err != nil || choice == 2 {
				return nil, ErrCancel
			}
			return w.current, nil
		}
		draft, err := w.current.Copy()
		if err != nil {
			return nil, err
		}
		if idx == review+1 {
			err = w.search(draft)
		} else {
			w.active = sections[idx].id
			err = w.section(draft, idx)
			w.active = ""
		}
		if errors.Is(err, ErrCancel) {
			return nil, err
		}
		if err != nil {
			if !w.Back(err) {
				w.Message(err.Error())
				continue
			}
			if w.fresh && w.progress < 4 && idx > 1 {
				idx--
				continue
			}
			idx = -1
			continue
		}
		w.current = draft
		if w.fresh && w.progress < 4 {
			w.progress = max(w.progress, idx+1)
			idx++
			if idx == 4 {
				answer, err := w.Choose("Required setup complete", "Skipped integrations stay off. You can enable them later.", "Skip optional setup", "Choose optional services", "Back to access")
				if errors.Is(err, ErrCancel) {
					return nil, err
				}
				if w.Back(err) || answer == 2 {
					idx = 3
					w.progress = 3
					continue
				}
				if answer == 0 {
					idx = review
				} else {
					idx = -1
				}
			}
		} else {
			idx = -1
		}
	}
}
func (w *wizard) summary() string {
	c := w.current.Config
	var lines []string
	lines = append(lines, "Target   "+c.Domain+"  /  "+c.Profile, "Settings   "+clean(w.path), "Editor schema and private revision   "+clean(filepath.Dir(w.path)))
	if c.Profile == "production" {
		lines = append(lines, "Namespace   "+c.Settings["KAEDE_NAMESPACE"])
		if c.ClusterUID != "" {
			lines = append(lines, "Cluster UID   "+c.ClusterUID)
		}
	}
	if c.Profile == "community" {
		route := "Trusted proxy"
		if c.PublicTLS {
			route = "Public HTTPS"
		}
		lines = append(lines, "Web access   "+route)
	}
	if w.fresh {
		lines = append(lines, "Back up .kaede and keep recovery keys off this host. Deleting the installation directory can erase credentials.")
	} else {
		changes := config.ChangedServices(w.initial, w.current)
		if len(changes) > 0 {
			lines = append(lines, "Affected roles   "+strings.Join(changes, ", "))
		}
		var changed []string
		if !reflect.DeepEqual(w.initial.Config.Workers, c.Workers) {
			changed = append(changed, "Worker pools")
		}
		if !reflect.DeepEqual(w.initial.Config.Scanners, c.Scanners) {
			changed = append(changed, "Scanner placement")
		}
		for path, kind := range config.PublicFields() {
			before, _ := w.initial.Config.FieldValue(path)
			now, _ := c.FieldValue(path)
			if now != before {
				label := path
				if kind != "string" {
					if before == "" {
						before = "Default"
					}
					if now == "" {
						now = "Default"
					}
					label += "   " + before + " → " + now
				}
				changed = append(changed, label)
			}
		}
		for key, ref := range c.Credentials {
			if w.initial.Secrets[ref] != w.current.Secrets[ref] {
				changed = append(changed, key+" (configured)")
			}
		}
		for key := range w.initial.Config.Credentials {
			if c.Credentials[key] == "" {
				changed = append(changed, key+" (removed)")
			}
		}
		sort.Strings(changed)
		if len(changed) > 0 {
			lines = append(lines, "Changed   "+strings.Join(changed, ", "))
		} else {
			lines = append(lines, "No settings changed.")
		}
	}
	var resources []string
	if len(c.Workers) == 0 {
		resources = append(resources, fmt.Sprintf("Combined worker   Replicas %d, processes per replica %d", c.CombinedWorker.Replicas, c.CombinedWorker.Concurrency))
	}
	for name, p := range c.Workers {
		resources = append(resources, fmt.Sprintf("Worker %s   %d replicas, %d processes each", name, p.Replicas, max(1, p.Concurrency)))
	}
	for name, scan := range c.Scanners {
		resources = append(resources, fmt.Sprintf("Scanner %s   %s %d replicas", name, scan.Mode, scan.Replicas))
	}
	sort.Strings(resources)
	lines = append(lines, resources...)
	for _, f := range features {
		state := "Off"
		if f.enabled(c) {
			state = "On"
		}
		lines = append(lines, fmt.Sprintf("%-24s %s", f.title, state))
	}
	if c.Settings["KAEDE_EMAIL_BACKEND"] == "disabled" {
		lines = append(lines, "Email is off. Users cannot reset passwords by email.")
	}
	if c.Settings["KAEDE_FEDERATION_HISTORY_IMPORT_ENABLED"] == "false" {
		lines = append(lines, "Remote history imports are off. Earlier messages may be unavailable.")
	}
	lines = append(lines, "Live checks are pending. Review deployment separately before changing services.")
	return strings.Join(lines, "\n")
}
