package detector

import (
	"net/netip"
	"strings"
)

type PortRange struct {
	Start int
	End   int
}

func (p PortRange) Contains(port int) bool {
	return port >= p.Start && port <= p.End
}

type NetworkRule struct {
	Provider     string
	CIDRs        []netip.Prefix
	Ports        []PortRange
	ProcessHints []string
}

func (r NetworkRule) Matches(ipStr string, port int, processName string) bool {
	if len(r.Ports) > 0 {
		ok := false
		for _, pr := range r.Ports {
			if pr.Contains(port) {
				ok = true
				break
			}
		}
		if !ok {
			return false
		}
	}
	if len(r.ProcessHints) > 0 {
		low := strings.ToLower(processName)
		ok := false
		for _, h := range r.ProcessHints {
			if strings.Contains(low, h) {
				ok = true
				break
			}
		}
		if !ok {
			return false
		}
	}
	if len(r.CIDRs) > 0 {
		addr, err := netip.ParseAddr(ipStr)
		if err != nil {
			return false
		}
		addr = addr.Unmap()
		ok := false
		for _, pfx := range r.CIDRs {
			if pfx.Contains(addr) {
				ok = true
				break
			}
		}
		if !ok {
			return false
		}
	}
	return true
}

func mustPrefixes(cidrs ...string) []netip.Prefix {
	out := make([]netip.Prefix, 0, len(cidrs))
	for _, c := range cidrs {
		if p, err := netip.ParsePrefix(c); err == nil {
			out = append(out, p)
		}
	}
	return out
}

// BuiltinNetworkRules covers dedicated conferencing media-relay CIDRs & UDP ports
// while strictly excluding generic web/QUIC port 443.
var BuiltinNetworkRules = []NetworkRule{
	{
		Provider: "Google Meet",
		CIDRs: mustPrefixes(
			"74.125.250.0/24",
			"142.250.82.0/24",
			"2001:4860:4864:5::/64",
			"2001:4860:4864:6::/64",
		),
		Ports: []PortRange{{19302, 19309}},
	},
	{
		Provider: "Microsoft Teams",
		CIDRs: mustPrefixes(
			"52.112.0.0/14",
			"52.120.0.0/14",
			"2603:1063::/38",
		),
		Ports: []PortRange{{3478, 3481}},
	},
	{
		Provider: "Zoom",
		CIDRs: mustPrefixes(
			"3.7.35.0/25", "3.21.137.128/25", "3.22.11.0/24", "3.23.93.0/24",
			"3.25.41.128/25", "3.25.42.0/25", "3.25.49.0/24", "3.80.20.128/25",
			"3.96.19.0/24", "3.101.32.128/25", "3.101.52.0/25", "3.104.34.128/25",
			"3.120.121.0/25", "3.127.194.128/25", "3.208.72.0/25", "3.211.241.0/25",
			"3.235.69.0/25", "3.235.71.128/25", "3.235.72.0/25", "3.235.73.0/25",
			"3.235.82.0/23", "3.235.96.0/23", "18.205.93.128/25", "52.202.62.192/26",
			"64.125.62.0/24", "64.211.144.0/24", "69.174.57.0/24", "69.174.108.0/22",
			"115.110.154.192/26", "115.114.56.192/26", "115.114.115.0/26", "115.114.131.0/26",
			"120.29.148.0/24", "134.224.0.0/16", "144.195.0.0/16", "147.124.96.0/19",
			"156.45.0.0/17", "162.12.232.0/22", "162.255.36.0/22", "170.114.0.0/16",
			"173.231.80.0/20", "192.204.12.0/22", "198.251.128.0/17", "204.80.104.0/21",
			"204.141.28.0/22", "206.247.0.0/16", "207.226.132.0/24", "209.9.211.0/24",
			"209.9.215.0/24", "213.19.144.0/24", "213.19.153.0/24", "213.244.140.0/24",
			"221.122.88.64/27", "221.122.88.128/25", "221.122.89.128/25",
		),
		Ports: []PortRange{{8801, 8810}},
	},
	{
		Provider: "Slack Huddle",
		CIDRs:    mustPrefixes("99.77.128.0/18", "52.55.192.0/19"),
		Ports:    []PortRange{{3478, 3478}, {22466, 22466}},
	},
	{
		Provider: "Webex",
		CIDRs:    mustPrefixes("170.72.0.0/16", "64.68.96.0/19", "173.243.0.0/20", "207.182.160.0/19"),
		Ports:    []PortRange{{9000, 9000}, {5004, 5004}},
	},
	{
		Provider:     "Discord",
		Ports:        []PortRange{{50000, 65535}},
		ProcessHints: []string{"discord", "vesktop", "webcord", "armcord", "dorion"},
	},
}
