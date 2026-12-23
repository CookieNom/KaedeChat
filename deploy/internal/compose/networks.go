package compose

import (
	"errors"
	"net/netip"
)

// Reserve one /26 per network from an operator-selected private range on
// Docker hosts that have exhausted their default address pools.
func assignNetworks(networks object, raw string) error {
	pool, err := netip.ParsePrefix(raw)
	if err != nil || !pool.Addr().Is4() || !pool.Addr().IsPrivate() || pool.Masked() != pool || pool.Bits() < 16 || pool.Bits() > 26 {
		return errors.New("use a private IPv4 network between /16 and /26")
	}
	addr := pool.Addr()
	for _, name := range keys(networks) {
		if !pool.Contains(addr) {
			return errors.New("not enough /26 networks in the selected Docker subnet range")
		}
		networks[name].(object)["ipam"] = object{"config": []object{{"subnet": netip.PrefixFrom(addr, 26).String()}}}
		for range 64 {
			addr = addr.Next()
		}
	}
	return nil
}
