package infra

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"slices"
	"strconv"
	"strings"
	"time"
)

// AssignVMIDs prepares a new plan input. Never allocate during preview or apply:
// the same IDs must survive retries, including an interrupted full clone.
func (i Input) AssignVMIDs(ctx context.Context) (Input, error) {
	if i.Request.Stage != "provision" || i.Request.Provider != "proxmoxve" || len(i.Request.Resources) == 0 || len(i.Request.Resources) > 128 {
		return Input{}, errors.New("provide a Proxmox provisioning request")
	}
	i.Request.Resources = slices.Clone(i.Request.Resources)
	used := map[int]bool{}
	template, _ := strconv.Atoi(i.Request.Image)
	used[template] = true
	for _, n := range i.Request.Resources {
		if n.VMID != 0 {
			used[n.VMID] = true
		}
	}
	endpoint, err := url.Parse(os.Getenv("PROXMOX_VE_ENDPOINT"))
	token := os.Getenv("PROXMOX_VE_API_TOKEN")
	if err != nil || endpoint.Scheme != "https" || endpoint.Hostname() == "" || endpoint.User != nil || endpoint.RawQuery != "" || endpoint.Fragment != "" || !strings.Contains(token, "!") || !strings.Contains(token, "=") || strings.ContainsAny(token, "\r\n") {
		return Input{}, errors.New("set PROXMOX_VE_ENDPOINT (HTTPS) and PROXMOX_VE_API_TOKEN")
	}
	transport := &http.Transport{TLSClientConfig: &tls.Config{MinVersion: tls.VersionTLS12}}
	if path := os.Getenv("SSL_CERT_FILE"); path != "" {
		data, err := os.ReadFile(path)
		roots := x509.NewCertPool()
		if err != nil || !roots.AppendCertsFromPEM(data) {
			return Input{}, errors.New("cannot load SSL_CERT_FILE")
		}
		transport.TLSClientConfig.RootCAs = roots
	}
	defer transport.CloseIdleConnections()
	client := http.Client{Transport: transport, Timeout: 10 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	ctx, cancel := context.WithTimeout(ctx, time.Minute)
	defer cancel()
	endpoint.Path = strings.TrimRight(endpoint.Path, "/") + "/api2/json/cluster/nextid"
	candidate := 0
	attempts := 0
	for j, n := range i.Request.Resources {
		if n.VMID != 0 {
			continue
		}
		for {
			attempts++
			if attempts > 512 || candidate > 999999999 {
				return Input{}, errors.New("cannot find sufficient available Proxmox IDs, set vm_id explicitly")
			}
			if candidate != 0 {
				if used[candidate] {
					candidate++
					continue
				}
				endpoint.RawQuery = "vmid=" + strconv.Itoa(candidate)
			}
			req, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint.String(), nil)
			if err != nil {
				return Input{}, errors.New("invalid Proxmox endpoint")
			}
			req.Header.Set("Authorization", "PVEAPIToken="+token)
			res, err := client.Do(req)
			if err != nil {
				return Input{}, errors.New("cannot reach Proxmox, check endpoint and TLS trust")
			}
			body, err := io.ReadAll(io.LimitReader(res.Body, 8193))
			res.Body.Close()
			var reply struct {
				Data   json.Number       `json:"data"`
				Errors map[string]string `json:"errors"`
			}
			if err != nil || len(body) > 8192 || json.Unmarshal(body, &reply) != nil {
				return Input{}, errors.New("invalid Proxmox nextid response")
			}
			if candidate > 0 && res.StatusCode == 400 && reply.Errors["vmid"] == fmt.Sprintf("guest ID %d is already in use", candidate) {
				candidate++
				continue
			}
			if res.StatusCode != 200 {
				return Input{}, fmt.Errorf("Proxmox nextid returned HTTP %d", res.StatusCode)
			}
			id, err := strconv.Atoi(reply.Data.String())
			if err != nil || id < 100 || id > 999999999 || candidate != 0 && candidate != id {
				return Input{}, errors.New("unexpected Proxmox guest ID")
			}
			candidate = id + 1
			if used[id] {
				continue
			}
			i.Request.Resources[j].VMID = id
			used[id] = true
			break
		}
	}
	if _, err := i.Review(); err != nil {
		return Input{}, err
	}
	return i, nil
}
