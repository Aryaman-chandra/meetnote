package detector

import (
	"fmt"
	"net/url"
	"runtime"
	"strings"
	"sync"
	"time"
)

type NetworkCIDRDetector struct {
	Rules        []NetworkRule
	SocketReader func() []UDPSocketEntry
}

func (d *NetworkCIDRDetector) Name() string     { return "network_cidr" }
func (d *NetworkCIDRDetector) Tier() SignalTier { return TierNetworkCIDR }

func (d *NetworkCIDRDetector) Detect(excludedPIDs map[int]struct{}) []MeetingSignal {
	reader := d.SocketReader
	if reader == nil {
		reader = ReadActiveUDPSockets
	}
	sockets := reader()
	if len(sockets) == 0 {
		return nil
	}
	rules := d.Rules
	if len(rules) == 0 {
		rules = BuiltinNetworkRules
	}

	var cidrRules, procRules []NetworkRule
	for _, r := range rules {
		if len(r.ProcessHints) == 0 {
			cidrRules = append(cidrRules, r)
		} else {
			procRules = append(procRules, r)
		}
	}

	var signals []MeetingSignal
	seen := make(map[string]struct{})

	// Pass 1: Pure CIDR + Port rules (zero PID lookup needed)
	for _, sock := range sockets {
		if sock.RemotePort <= 0 {
			continue
		}
		for _, rule := range cidrRules {
			if _, ok := seen[rule.Provider]; ok {
				continue
			}
			if rule.Matches(sock.RemoteIP, sock.RemotePort, "") {
				if sock.PID != nil && excludedPIDs != nil {
					if _, skip := excludedPIDs[*sock.PID]; skip {
						continue
					}
				}
				seen[rule.Provider] = struct{}{}
				ep := formatEndpoint(sock.RemoteIP, sock.RemotePort)
				sig := NewSignal(rule.Provider, TierNetworkCIDR, "network_relay", 0.95,
					fmt.Sprintf("Active UDP media relay %s", ep))
				sig.PID = sock.PID
				sig.RemoteEndpoint = &ep
				if sock.ProcessName != "" {
					pn := sock.ProcessName
					sig.ProcessName = &pn
				}
				signals = append(signals, sig)
			}
		}
	}

	// Pass 2: Process-scoped rules (e.g. Discord UDP 50000-65535)
	if len(procRules) > 0 {
		var cands []UDPSocketEntry
		unresolved := make(map[int64]struct{})
		for _, s := range sockets {
			if s.RemotePort <= 0 {
				continue
			}
			matchedPort := false
			for _, r := range procRules {
				for _, pr := range r.Ports {
					if pr.Contains(s.RemotePort) {
						matchedPort = true
						break
					}
				}
			}
			if matchedPort {
				if s.PID == nil && s.Inode > 0 {
					unresolved[s.Inode] = struct{}{}
				}
				cands = append(cands, s)
			}
		}
		if len(unresolved) > 0 && runtime.GOOS == "linux" {
			imap := ResolveLinuxInodesToPIDs(unresolved)
			for i := range cands {
				if cands[i].PID == nil {
					if info, ok := imap[cands[i].Inode]; ok {
						pidCopy := info.PID
						cands[i].PID = &pidCopy
						cands[i].ProcessName = info.Name
					}
				}
			}
		}
		for _, sock := range cands {
			if sock.PID != nil && excludedPIDs != nil {
				if _, skip := excludedPIDs[*sock.PID]; skip {
					continue
				}
			}
			for _, rule := range procRules {
				if _, ok := seen[rule.Provider]; ok {
					continue
				}
				if rule.Matches(sock.RemoteIP, sock.RemotePort, sock.ProcessName) {
					seen[rule.Provider] = struct{}{}
					ep := formatEndpoint(sock.RemoteIP, sock.RemotePort)
					pn := sock.ProcessName
					if pn == "" {
						pn = "client"
					}
					sig := NewSignal(rule.Provider, TierNetworkCIDR, "network_relay", 0.95,
						fmt.Sprintf("%s active voice UDP %s", pn, ep))
					sig.PID = sock.PID
					sig.ProcessName = &pn
					sig.RemoteEndpoint = &ep
					signals = append(signals, sig)
				}
			}
		}
	}
	return signals
}

type ZoomProcessDetector struct {
	ProcReader func() map[int]string
}

func (d *ZoomProcessDetector) Name() string     { return "zoom_process" }
func (d *ZoomProcessDetector) Tier() SignalTier { return TierNativeInvariant }

func (d *ZoomProcessDetector) Detect(excludedPIDs map[int]struct{}) []MeetingSignal {
	reader := d.ProcReader
	if reader == nil {
		reader = ListRunningProcesses
	}
	for pid, name := range reader() {
		if excludedPIDs != nil {
			if _, skip := excludedPIDs[pid]; skip {
				continue
			}
		}
		low := strings.ToLower(name)
		if low == "cpthost" || low == "cpthost.exe" {
			p := pid
			n := name
			sig := NewSignal("Zoom", TierNativeInvariant, "zoom_process", 0.95,
				fmt.Sprintf("Active Zoom meeting process invariant (%s, pid=%d)", name, pid))
			sig.PID = &p
			sig.ProcessName = &n
			return []MeetingSignal{sig}
		}
	}
	return nil
}

var browserOriginProviders = [][2]string{
	{"meet.google.com", "Google Meet"},
	{"teams.microsoft.com", "Microsoft Teams"},
	{"teams.live.com", "Microsoft Teams"},
	{"zoom.us", "Zoom"},
	{"app.slack.com", "Slack Huddle"},
	{"discord.com", "Discord"},
	{"webex.com", "Webex"},
	{"meet.jit.si", "Jitsi Meet"},
	{"whereby.com", "Whereby"},
	{"gather.town", "Gather"},
	{"web.whatsapp.com", "WhatsApp Call"},
	{"app.chime.aws", "Amazon Chime"},
	{"riverside.fm", "Riverside"},
}

func InferProviderFromOrigin(origin, explicit string) string {
	if s := strings.TrimSpace(explicit); s != "" {
		return s
	}
	raw := strings.ToLower(strings.TrimSpace(origin))
	if raw == "" {
		return "Web Call"
	}
	host := raw
	if strings.Contains(raw, "://") {
		if u, err := url.Parse(raw); err == nil && u.Hostname() != "" {
			host = strings.ToLower(u.Hostname())
		}
	} else {
		host = strings.SplitN(strings.SplitN(raw, "/", 2)[0], ":", 2)[0]
	}
	for _, kv := range browserOriginProviders {
		if host == kv[0] || strings.HasSuffix(host, "."+kv[0]) {
			return kv[1]
		}
	}
	return fmt.Sprintf("Web Call (%s)", host)
}

type browserSession struct {
	expiresAt time.Time
	signal    MeetingSignal
}

type BrowserRTCSignalDetector struct {
	mu       sync.Mutex
	TTL      time.Duration
	sessions map[string]browserSession
}

func NewBrowserRTCSignalDetector(ttl time.Duration) *BrowserRTCSignalDetector {
	if ttl < 3*time.Second {
		ttl = 20 * time.Second
	}
	return &BrowserRTCSignalDetector{
		TTL:      ttl,
		sessions: make(map[string]browserSession),
	}
}

func (d *BrowserRTCSignalDetector) Name() string     { return "browser_rtc" }
func (d *BrowserRTCSignalDetector) Tier() SignalTier { return TierBrowserRTC }

func (d *BrowserRTCSignalDetector) Ingest(active bool, origin, explicitProvider string, hasAudio, hasVideo bool, iceState string, now time.Time) {
	if now.IsZero() {
		now = time.Now()
	}
	key := strings.ToLower(strings.TrimSpace(origin))
	if key == "" {
		key = strings.ToLower(strings.TrimSpace(explicitProvider))
	}
	if key == "" {
		key = "default"
	}

	d.mu.Lock()
	defer d.mu.Unlock()
	lowICE := strings.ToLower(iceState)
	if !active || lowICE == "closed" || lowICE == "failed" || lowICE == "disconnected" {
		delete(d.sessions, key)
		return
	}
	label := InferProviderFromOrigin(origin, explicitProvider)
	var bits []string
	if hasAudio {
		bits = append(bits, "audio")
	}
	if hasVideo {
		bits = append(bits, "video")
	}
	media := "media"
	if len(bits) > 0 {
		media = strings.Join(bits, "+")
	}
	if iceState == "" {
		iceState = "connected"
	}
	sig := NewSignal(label, TierBrowserRTC, "browser_rtc", 1.0,
		fmt.Sprintf("Active browser RTCPeerConnection (%s, %s) on %s", iceState, media, origin))
	d.sessions[key] = browserSession{
		expiresAt: now.Add(d.TTL),
		signal:    sig,
	}
}

func (d *BrowserRTCSignalDetector) Detect(_ map[int]struct{}) []MeetingSignal {
	return d.DetectAt(time.Now())
}

func (d *BrowserRTCSignalDetector) DetectAt(now time.Time) []MeetingSignal {
	d.mu.Lock()
	defer d.mu.Unlock()
	var out []MeetingSignal
	for k, sess := range d.sessions {
		if !sess.expiresAt.After(now) {
			delete(d.sessions, k)
			continue
		}
		out = append(out, sess.signal)
	}
	return out
}
