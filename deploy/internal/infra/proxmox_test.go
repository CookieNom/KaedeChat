package infra

import (
	"context"
	"encoding/pem"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
)

func TestProxmoxIDs(t *testing.T) {
	in := setup(t, "proxmoxve", "provision")
	in.Request.Resources[0].VMID = 0
	for i := 1; i <= 2; i++ {
		n := host(t, i)
		n.Roles = []string{"agent"}
		if i == 1 {
			n.VMID = 102
		}
		in.Request.Resources = append(in.Request.Resources, n)
	}
	mux := http.NewServeMux()
	mux.HandleFunc("GET /api2/json/cluster/nextid", func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "PVEAPIToken=example@pve!test=fixture" {
			w.WriteHeader(401)
			return
		}
		switch r.URL.Query().Get("vmid") {
		case "":
			fmt.Fprint(w, `{"data":"100"}`)
		case "103":
			w.WriteHeader(400)
			fmt.Fprint(w, `{"errors":{"vmid":"guest ID 103 is already in use"}}`)
		case "104":
			fmt.Fprint(w, `{"data":104}`)
		default:
			t.Error("unexpected lookup")
			w.WriteHeader(400)
		}
	})
	server := httptest.NewTLSServer(mux)
	defer server.Close()
	ca := filepath.Join(t.TempDir(), "root.pem")
	if err := os.WriteFile(ca, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}), 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("SSL_CERT_FILE", ca)
	t.Setenv("PROXMOX_VE_API_TOKEN", "example@pve!test=fixture")
	t.Setenv("PROXMOX_VE_ENDPOINT", server.URL+"/")
	got, err := in.AssignVMIDs(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	for j, id := range []int{100, 102, 104} {
		if got.Request.Resources[j].VMID != id {
			t.Fatal("incorrect selection")
		}
	}
	if in.Request.Resources[0].VMID != 0 {
		t.Fatal("changed source request")
	}
	server.Close()
	if _, err = got.AssignVMIDs(context.Background()); err != nil {
		t.Fatal("reselected existing IDs", err)
	}
	t.Setenv("PROXMOX_VE_ENDPOINT", "http://example.invalid")
	if _, err = in.AssignVMIDs(context.Background()); err == nil {
		t.Fatal("accepted insecure endpoint")
	}
}
