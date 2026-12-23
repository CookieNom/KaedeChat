package compose

import "testing"

func TestDedicatedNetworks(t *testing.T) {
	networks := object{"db": object{}, "broker": object{}}
	for _, bad := range []string{"8.8.8.0/24", "10.0.0.1/24", "10.0.0.0/26"} {
		if assignNetworks(networks, bad) == nil {
			t.Fatalf("invalid subnet %s accepted", bad)
		}
	}
	if err := assignNetworks(networks, "10.0.0.0/24"); err != nil {
		t.Fatal(err)
	}
	get := func(key string) any { return networks[key].(object)["ipam"].(object)["config"].([]object)[0]["subnet"] }
	if get("db") != "10.0.0.64/26" || get("broker") != "10.0.0.0/26" {
		t.Fatal("unstable or overlapping subnets")
	}
}
