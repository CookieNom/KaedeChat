package tui

import (
	"errors"
	"fmt"
	"sort"
	"strconv"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

type feature struct {
	section, title, flag, description string
	secrets                           []string
}

var features = []feature{
	{"integrations", "GIF search", "KAEDE_KLIPY_ENABLED", "KLIPY receives search terms and serves GIFs.", []string{"KAEDE_KLIPY_API_KEY"}},
	{"integrations", "Turnstile", "KAEDE_TURNSTILE_ENABLED", "Cloudflare receives browser challenge data for login and registration.", []string{"TURNSTILE_SECRET"}},
	{"integrations", "Email", "KAEDE_EMAIL_BACKEND", "Your provider receives recipients and verification or reset emails.", []string{"KAEDE_SMTP_URL", "KAEDE_MAILTRAP_API_TOKEN"}},
	{"integrations", "Mobile push relay", "KAEDE_PUSH_RELAY_ENABLED", "The official relay receives notification delivery requests. No Firebase key is required.", nil},
	{"media", "Voice and video", "KAEDE_VOICE_ENABLED", "LiveKit handles calls. Review media ports and certificate requirements before deployment.", []string{"LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"}},
	{"media", "Private search", "KAEDE_SEARCH_ENABLED", "Index messages on this installation using Meilisearch.", []string{"KAEDE_SEARCH_MASTER_KEY"}},
	{"media", "Sticker cutouts", "KAEDE_MEDIA_STICKER_BACKGROUND_REMOVAL_ENABLED", "Background removal downloads a model and uses extra memory.", nil},
	{"safety", "PhotoDNA matching", "KAEDE_PHOTODNA_ENABLED", "Microsoft receives image hashes. A licensed SDK directory is required.", []string{"KAEDE_PHOTODNA_SUBSCRIPTION_KEY"}},
	{"operations", "Monitoring", "KAEDE_OBSERVABILITY_ENABLED", "Collect service metrics and run Grafana, Prometheus and Loki.", []string{"GRAFANA_ADMIN_PASSWORD"}},
}
var labels = map[string]string{
	"KAEDE_KLIPY_API_KEY": "KLIPY API key", "TURNSTILE_SECRET": "Turnstile secret", "KAEDE_SMTP_URL": "SMTP URL with credentials", "KAEDE_MAILTRAP_API_TOKEN": "Mailtrap token", "LIVEKIT_API_KEY": "LiveKit API key", "LIVEKIT_API_SECRET": "LiveKit API secret", "KAEDE_SEARCH_MASTER_KEY": "Search key (32 characters minimum)", "KAEDE_PHOTODNA_SUBSCRIPTION_KEY": "PhotoDNA subscription key", "GRAFANA_ADMIN_PASSWORD": "Grafana administrator password", "KAEDE_MEDIA_S3_ACCESS_KEY": "S3 access key", "KAEDE_MEDIA_S3_SECRET_KEY": "S3 secret key",
}

func (f feature) enabled(c *config.Config) bool {
	v := c.Settings[f.flag]
	if f.flag == "KAEDE_EMAIL_BACKEND" {
		return v == "smtp" || v == "mailtrap_api"
	}
	if f.flag == "KAEDE_PUSH_RELAY_ENABLED" && v == "" {
		return true
	}
	return v == "true"
}
func (w *wizard) credential(s *config.Snapshot, key string, replace bool) error {
	if s.Config.Credentials[key] != "" && !replace {
		action, err := w.Choose(labels[key], "Configured. The existing value stays hidden.", "Keep", "Replace", "Back")
		if err != nil {
			return err
		}
		if action == 0 {
			return nil
		}
		if action == 2 {
			return back
		}
	}
	value, err := w.Text(labels[key], "Hidden input. Leave blank to go back.", "", true)
	if err != nil {
		return err
	}
	return s.SetSecret(key, value)
}
func (w *wizard) toggle(s *config.Snapshot, f feature) error {
	active := f.enabled(s.Config)
	action := "Enable"
	state := "Off"
	if active {
		action = "Disable"
		state = "On"
	}
	opts := []string{action, "Back"}
	if active && len(f.secrets) > 0 {
		opts = []string{action, "Review settings", "Back"}
	}
	choice, err := w.Choose(f.title+"   "+state, f.description, opts...)
	if err != nil {
		return err
	}
	if choice == len(opts)-1 {
		return back
	}
	if active && choice == 0 {
		if f.flag == "KAEDE_PHOTODNA_ENABLED" && s.Config.Scanners["photodna"].Mode == "dedicated" {
			if err = s.SetScanner("photodna", "embedded", 1); err != nil {
				return err
			}
		}
		raw := "false"
		if f.flag == "KAEDE_EMAIL_BACKEND" {
			raw = "disabled"
		}
		if err = s.Config.Set("settings."+f.flag, raw); err != nil {
			return err
		}
		var names []string
		for _, k := range f.secrets {
			if s.Config.Credentials[k] != "" {
				names = append(names, labels[k])
			}
		}
		if len(names) > 0 && (f.section == "integrations" || f.section == "safety") {
			action, err := w.Choose("Disable "+f.title, "Saved credentials   "+strings.Join(names, ", ")+". Previous revisions keep their copies.", "Keep credentials", "Remove from new revision", "Back")
			if err != nil {
				return err
			}
			if action == 2 {
				return back
			}
			if action == 1 {
				for _, key := range f.secrets {
					if err = s.RemoveIntegrationSecret(key); err != nil {
						return err
					}
				}
			}
		}
		return nil
	}
	changes := map[string]string{"settings." + f.flag: "true"}
	secrets := f.secrets
	switch f.flag {
	case "KAEDE_TURNSTILE_ENABLED":
		site, err := w.Text("Turnstile site key", "Public site key from Cloudflare.", s.Config.Settings["KAEDE_TURNSTILE_SITE_KEY"], false)
		if err != nil {
			return err
		}
		changes["settings.KAEDE_TURNSTILE_SITE_KEY"] = strconv.Quote(site)
	case "KAEDE_EMAIL_BACKEND":
		provider, err := w.Choose("Email provider", "Choose the service used to send verification and recovery messages.", "SMTP", "Mailtrap API", "Back")
		if err != nil {
			return err
		}
		if provider == 2 {
			return back
		}
		from, err := w.Text("From address", "Use an address authorized by your provider.", s.Config.Settings["KAEDE_EMAIL_FROM_ADDRESS"], false)
		if err != nil {
			return err
		}
		if !strings.Contains(from, "@") {
			return errors.New("provide a valid sender address")
		}
		changes["settings.KAEDE_EMAIL_FROM_ADDRESS"] = strconv.Quote(from)
		changes["settings.KAEDE_EMAIL_BACKEND"] = []string{"smtp", "mailtrap_api"}[provider]
		secrets = secrets[provider : provider+1]
	case "KAEDE_PHOTODNA_ENABLED":
		sdk, err := w.Text("SDK directory", "Use an absolute host path.", s.Config.Settings["PHOTODNA_EDGEHASHGENERATOR"], false)
		if err != nil {
			return err
		}
		if !strings.HasPrefix(sdk, "/") {
			return errors.New("provide an absolute SDK directory")
		}
		changes["settings.PHOTODNA_EDGEHASHGENERATOR"] = strconv.Quote(sdk)
	}
	for _, key := range secrets {
		if err = w.credential(s, key, false); err != nil {
			return err
		}
	}
	if err = s.Config.SetFields(changes); err != nil {
		return err
	}
	if f.flag == "KAEDE_PHOTODNA_ENABLED" {
		if err = w.scanner(s); err != nil {
			return err
		}
	}
	return s.ValidateFeatures()
}
func (w *wizard) section(s *config.Snapshot, i int) error {
	sec := sections[i]
	title := sec.label
	if w.fresh && i < 4 {
		title = fmt.Sprintf("Required %d of 4   %s", i+1, title)
	}
	c := s.Config
	switch sec.id {
	case "target":
		_, err := w.Choose(title, "Target   "+c.Profile+". Platform changes require a separate migration.", "Back")
		return err
	case "network":
		if c.Profile != "community" {
			_, err := w.Choose(title, c.Domain+" identifies your installation. Verify ingress and certificates during deployment.", "Continue")
			return err
		}
		current := "Existing proxy"
		if c.PublicTLS {
			current = "Public HTTPS"
		}
		choice, err := w.Choose(title, c.Domain+"\nCurrent route   "+current+"\nFor public HTTPS, use DNS only.\nTurn off Cloudflare proxying.", "Existing trusted proxy on this host", "Public HTTPS on ports 80 and 443", "Back")
		if err != nil {
			return err
		}
		if choice == 2 {
			return back
		}
		changes := map[string]string{"network.public_tls": strconv.FormatBool(choice == 1)}
		if choice == 0 {
			port := c.Settings["KAEDE_CADDY_HOST_PORT"]
			if port == "" {
				port = "18081"
			}
			raw, err := w.Text("Loopback port", "Your proxy must supply the configured edge credential.", port, false)
			if err != nil {
				return err
			}
			changes["settings.KAEDE_CADDY_HOST_PORT"] = raw
		}
		return c.SetFields(changes)
	case "access":
		mode := c.Settings["KAEDE_FEDERATION_MODE"]
		if mode == "" {
			mode = "open"
		}
		choice, err := w.Choose(title, "Peer policy   "+mode+". Account recovery by email requires a configured provider.", "Open federation", "Allowlisted peers", "Back")
		if err != nil {
			return err
		}
		if choice == 2 {
			return back
		}
		if err = c.Set("settings.KAEDE_FEDERATION_MODE", []string{"open", "allowlist"}[choice]); err != nil {
			return err
		}
		if !features[2].enabled(c) {
			answer, err := w.Choose("Account recovery", "With email off, users cannot request password resets.", "Continue without email", "Set up email", "Back")
			if err != nil {
				return err
			}
			if answer == 2 {
				return back
			}
			if answer == 1 {
				return w.toggle(s, features[2])
			}
		}
		return nil
	case "storage":
		help := "Keep a tested encrypted recovery set off-host. Back up the database, media, configuration and signing identity."
		current := c.Settings["KAEDE_MEDIA_STORAGE_BACKEND"]
		if current == "" {
			current = "garage"
		}
		choices := []string{"Keep " + current, "Review budgets", "Back"}
		if w.fresh && current == "garage" {
			choices = []string{"Use bundled Garage", "Review budgets", "Use external S3", "Back"}
		}
		for {
			ch, err := w.Choose(title, help+"\n"+budgets(c), choices...)
			if err != nil {
				return err
			}
			if ch == len(choices)-1 {
				return back
			}
			if ch == 0 {
				return nil
			}
			if ch == 1 {
				draft, err := s.Copy()
				if err != nil {
					return err
				}
				if err = w.budgets(draft); err == nil {
					*s = *draft
					c = s.Config
				} else if !w.Back(err) {
					return err
				}
				continue
			}
			changes := map[string]string{"settings.KAEDE_MEDIA_STORAGE_BACKEND": "s3", "settings.KAEDE_MEDIA_S3_CREATE_BUCKETS": "false"}
			for _, field := range []struct{ key, label string }{{"KAEDE_MEDIA_S3_ENDPOINT", "S3 HTTPS endpoint"}, {"KAEDE_MEDIA_PUBLIC_BASE_URL", "Public media origin"}, {"KAEDE_MEDIA_S3_REGION", "S3 region"}, {"KAEDE_MEDIA_ATTACHMENTS_BUCKET", "Attachment bucket"}, {"KAEDE_MEDIA_DERIVED_BUCKET", "Derived files bucket"}, {"KAEDE_MEDIA_REMOTE_CACHE_BUCKET", "Remote cache bucket"}} {
				v, err := w.Text(field.label, "Use an existing bucket in your provider account.", "", false)
				if err != nil {
					return err
				}
				if v == "" {
					return errors.New("complete the required S3 fields")
				}
				changes["settings."+field.key] = strconv.Quote(v)
			}
			for _, key := range []string{"KAEDE_MEDIA_S3_ACCESS_KEY", "KAEDE_MEDIA_S3_SECRET_KEY"} {
				if err = w.credential(s, key, true); err != nil {
					return err
				}
			}
			if err = c.SetFields(changes); err != nil {
				return err
			}
			return s.ValidateFeatures()
		}
	case "capacity":
		return w.capacity(s)
	}
	var choices []string
	var matches []feature
	for _, f := range features {
		if f.section == sec.id {
			status := "Off"
			if f.enabled(c) {
				status = "On"
			}
			choices = append(choices, f.title+"   "+status)
			matches = append(matches, f)
		}
	}
	if sec.id == "operations" {
		choices = append(choices, "Backup encryption recipient")
	}
	choice, err := w.Choose(title, sec.help, append(choices, "Back")...)
	if err != nil {
		return err
	}
	if choice == len(choices) {
		return back
	}
	if choice == len(matches) {
		recipient, err := w.Text("Backup encryption", "Provide only your public age1 recipient. Keep the matching identity off this host. Changing recipients leaves old backups encrypted to the previous identity.", c.BackupRecipient, false)
		if err != nil {
			return err
		}
		return c.Set("backup.recipient", strconv.Quote(recipient))
	}

	return w.toggle(s, matches[choice])
}

var limits = []struct{ path, label, def string }{
	{"federation.replicas.per_guild", "Per guild", "64GiB"}, {"federation.replicas.per_origin", "Per origin", "320GiB"}, {"federation.replicas.total", "Database total", ""}, {"federation.remote_media.total", "Remote media", "100GiB"}, {"federation.remote_media.retention_days", "Retention days", "30"}, {"settings.KAEDE_MEDIA_MAX_ATTACHMENT_BYTES", "Maximum upload", "15MiB"},
}

func budgets(c *config.Config) string {
	var lines []string
	for _, f := range limits {
		v, ok := c.FieldValue(f.path)
		if !ok {
			v = f.def
		}
		if v == "" {
			v = "No aggregate cap"
		}
		lines = append(lines, f.label+"   "+v)
	}
	return strings.Join(lines, "\n")
}
func (w *wizard) budgets(s *config.Snapshot) error {
	changes := map[string]string{}
	for _, f := range limits {
		current, ok := s.Config.FieldValue(f.path)
		if !ok {
			current = f.def
		}
		help := "Include a unit such as MiB or GiB. Lower limits can evict cached history."
		if f.path == "federation.remote_media.retention_days" {
			help = "Enter a whole number of days."
		}
		if f.def == "" {
			help += " Leave blank to keep the uncapped default."
		}
		value, err := w.Text(f.label, help, current, false)
		if err != nil {
			return err
		}
		if value != current {
			changes[f.path] = value
		}
	}
	if err := s.Config.SetFields(changes); err != nil {
		return err
	}
	// Keep the summary and long guild lists outside the choice viewport.
	w.Message(budgets(s.Config) + "\nLower limits may evict cached history\non the next write.")
	if w.PreviewReplicas != nil {
		choice, err := w.Choose("Review capacity", "Check the running installation?", "Check affected guilds", "Review offline", "Back")
		if err != nil {
			return err
		}
		if choice == 2 {
			return back
		}
		if choice == 0 {
			w.Message(w.PreviewReplicas(s.Config))
		}
	}
	choice, err := w.Choose("Review capacity", "Use these limits in the draft?", "Accept budgets", "Back")
	if err != nil {
		return err
	}
	if choice == 1 {
		return back
	}
	return nil
}

// Search includes the release's numeric limits, whether or not a feature
// has a dedicated wizard. Raw credential and provider fields never appear.
func (w *wizard) search(s *config.Snapshot) error {
	term, err := w.Text("Search settings", "Find numeric limits by name, for example history, upload or cache.", "", false)
	if err != nil {
		return err
	}
	query := strings.ToLower(strings.TrimSpace(term))
	var matches []string
	fields := config.PublicFields()
	for path, kind := range fields {
		if kind != "integer" && kind != "size" && kind != "number" {
			continue
		}
		if strings.Contains(strings.ReplaceAll(strings.ToLower(path), "_", " "), query) || strings.Contains(strings.ToLower(path), query) {
			matches = append(matches, path)
		}
	}
	if len(matches) == 0 {
		return errors.New("no matching limits")
	}
	sort.Strings(matches)
	labels := make([]string, 0, len(matches)+1)
	for _, p := range matches {
		label := strings.ToLower(strings.TrimPrefix(p, "settings.KAEDE_"))
		label = strings.NewReplacer("_", " ", ".", " ").Replace(label)
		if value, ok := s.Config.FieldValue(p); ok {
			label += "   " + value
		}
		labels = append(labels, label)
	}
	choice, err := w.Choose("Numeric limits", "Use a unit such as GiB when setting a size.", append(labels, "Back")...)
	if err != nil {
		return err
	}
	if choice == len(matches) {
		return back
	}
	path := matches[choice]
	if strings.HasPrefix(path, "federation.replicas.") {
		return w.budgets(s)
	}
	current, _ := s.Config.FieldValue(path)
	raw, err := w.Text(labels[choice], "Changes take effect after deployment.", current, false)
	if err != nil {
		return err
	}
	if raw == current {
		return nil
	}

	return s.Config.Set(path, raw)
}
