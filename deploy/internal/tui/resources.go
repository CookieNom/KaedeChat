package tui

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"sort"
	"strconv"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
)

func (w *wizard) cluster(s *config.Snapshot) error {
	choice, err := w.Choose("Kubernetes target", "Setup is offline. The deployment plan will verify access and identity.", "Existing cluster", "Provision separately", "Back")
	if err != nil {
		return err
	}
	if choice == 2 {
		return back
	}
	if choice == 1 {
		ns, err := w.Text("Kubernetes namespace", "The cluster must exist before deployment.", "kaede", false)
		if err != nil {
			return err
		}
		if ns == "" {
			return errors.New("a namespace is required")
		}
		return s.Config.Set("settings.KAEDE_NAMESPACE", strconv.Quote(ns))
	}
	path, err := w.Text("Pinned target file", "Select your existing .kaede-kubernetes.json target. Keep this file for kaedectl plan --cluster.", "", false)
	if err != nil {
		return err
	}
	data, err := os.ReadFile(path)
	var target kubernetes.Target
	if err != nil || json.Unmarshal(data, &target) != nil || target.Context == "" || target.Kubeconfig == "" {
		return errors.New("expected a pinned Kubernetes target file")
	}
	if err = s.PinCluster(target.ClusterUID, target.Namespace); err != nil {
		return err
	}
	choice, err = w.Choose("Verify cluster", fmt.Sprintf("Context   %s\nNamespace   %s\nCluster UID   %s", clean(target.Context), target.Namespace, target.ClusterUID), "Use this cluster", "Back")
	if err != nil {
		return err
	}
	if choice != 0 {
		return back
	}
	return nil
}

func (w *wizard) count(label string, defaultValue int) (int, error) {
	raw, err := w.Text(label, "Enter a positive whole number.", strconv.Itoa(max(1, defaultValue)), false)
	if err != nil {
		return 0, err
	}
	n, err := strconv.Atoi(raw)
	if err != nil || n < 1 {
		return 0, errors.New("enter a positive whole number")
	}
	return n, nil
}

func (w *wizard) capacity(s *config.Snapshot) error {
	choice, err := w.Choose("Capacity", "Additional processes and replicas require more memory.", "Storage budgets and uploads", "Worker pools", "Malware scanner replicas", "Back")
	if err != nil {
		return err
	}
	switch choice {
	case 0:
		return w.budgets(s)
	case 1:
		return w.workers(s)
	case 2:
		n, err := w.count("ClamAV replicas", s.Config.Scanners["clamav"].Replicas)
		if err != nil {
			return err
		}
		return s.SetScanner("clamav", "", n)
	default:
		return back
	}
}

func (w *wizard) workers(s *config.Snapshot) error {
	var names []string
	for name := range s.Config.Workers {
		names = append(names, name)
	}
	sort.Strings(names)
	if len(names) == 0 {
		if !w.fresh {
			p := s.Config.CombinedWorker
			replicas, err := w.count("Combined worker replicas", p.Replicas)
			if err != nil {
				return err
			}
			concurrency, err := w.count("Processes per replica", p.Concurrency)
			if err != nil {
				return err
			}
			return s.Config.SetFields(map[string]string{"combined_worker.replicas": strconv.Itoa(replicas), "combined_worker.concurrency": strconv.Itoa(concurrency)})
		}
		names = []string{"combined"}
	}
	var labels []string
	for _, name := range names {
		pool := s.Config.Workers[name]
		label := name + "   All roles"
		if len(pool.Roles) > 0 {
			label = name + "   " + strings.Join(pool.Roles, ", ")
		}
		labels = append(labels, label)
	}
	choice, err := w.Choose("Worker pools", "Each role has its own queue. Configure replicas and processes for one pool.", append(labels, "Back")...)
	if err != nil {
		return err
	}
	if choice == len(names) {
		return back
	}
	name := names[choice]
	p := s.Config.Workers[name]
	replicas, err := w.count("Worker replicas", p.Replicas)
	if err != nil {
		return err
	}
	concurrency, err := w.count("Processes per replica", p.Concurrency)
	if err != nil {
		return err
	}
	return s.Config.SetPool(name, replicas, concurrency)
}

func (w *wizard) scanner(s *config.Snapshot) error {
	choice, err := w.Choose("PhotoDNA placement", "A dedicated scanner keeps the licensed SDK and subscription separate from the application.", "Embedded in application services", "Dedicated scanner", "Back")
	if err != nil {
		return err
	}
	if choice == 2 {
		return back
	}
	if choice == 0 {
		return s.SetScanner("photodna", "embedded", 1)
	}
	replicas, err := w.count("PhotoDNA scanner replicas", s.Config.Scanners["photodna"].Replicas)
	if err != nil {
		return err
	}
	return s.SetScanner("photodna", "dedicated", replicas)
}
