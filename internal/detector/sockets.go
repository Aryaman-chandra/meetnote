package detector

import (
	"bufio"
	"context"
	"encoding/hex"
	"fmt"
	"net/netip"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"time"
)

func parseLinuxIPv4Hex(hexStr string) (string, bool) {
	if len(hexStr) != 8 {
		return "", false
	}
	b, err := hex.DecodeString(hexStr)
	if err != nil || len(b) != 4 {
		return "", false
	}
	// /proc/net/udp stores IPv4 in little-endian byte order on x86_64/arm64
	ip := netip.AddrFrom4([4]byte{b[3], b[2], b[1], b[0]})
	return ip.String(), true
}

func parseLinuxIPv6Hex(hexStr string) (string, bool) {
	if len(hexStr) != 32 {
		return "", false
	}
	b, err := hex.DecodeString(hexStr)
	if err != nil || len(b) != 16 {
		return "", false
	}
	// /proc/net/udp6 stores four 32-bit words in host little-endian order
	var out [16]byte
	for w := 0; w < 4; w++ {
		off := w * 4
		out[off+0] = b[off+3]
		out[off+1] = b[off+2]
		out[off+2] = b[off+1]
		out[off+3] = b[off+0]
	}
	addr := netip.AddrFrom16(out).Unmap()
	return addr.String(), true
}

func ParseProcNetUDP(raw string, ipv6 bool) []UDPSocketEntry {
	var out []UDPSocketEntry
	sc := bufio.NewScanner(strings.NewReader(raw))
	first := true
	for sc.Scan() {
		if first {
			first = false
			continue
		}
		fields := strings.Fields(sc.Text())
		if len(fields) < 10 {
			continue
		}
		locParts := strings.Split(fields[1], ":")
		remParts := strings.Split(fields[2], ":")
		if len(locParts) != 2 || len(remParts) != 2 {
			continue
		}
		remPort64, err := strconv.ParseInt(remParts[1], 16, 32)
		if err != nil || remPort64 <= 0 {
			continue
		}
		locPort64, _ := strconv.ParseInt(locParts[1], 16, 32)

		var ipStr string
		var ok bool
		if ipv6 {
			ipStr, ok = parseLinuxIPv6Hex(remParts[0])
		} else {
			ipStr, ok = parseLinuxIPv4Hex(remParts[0])
		}
		if !ok || ipStr == "0.0.0.0" || ipStr == "::" {
			continue
		}
		inode, _ := strconv.ParseInt(fields[9], 10, 64)
		out = append(out, UDPSocketEntry{
			RemoteIP:   ipStr,
			RemotePort: int(remPort64),
			LocalPort:  int(locPort64),
			Inode:      inode,
		})
	}
	return out
}

func ResolveLinuxInodesToPIDs(inodes map[int64]struct{}) map[int64]struct {
	PID  int
	Name string
} {
	res := make(map[int64]struct {
		PID  int
		Name string
	})
	if runtime.GOOS != "linux" || len(inodes) == 0 {
		return res
	}
	entries, err := os.ReadDir("/proc")
	if err != nil {
		return res
	}
	for _, e := range entries {
		if !e.IsDir() {
			continue
		}
		pid, err := strconv.Atoi(e.Name())
		if err != nil {
			continue
		}
		fdDir := filepath.Join("/proc", e.Name(), "fd")
		fds, err := os.ReadDir(fdDir)
		if err != nil {
			continue
		}
		var procName string
		for _, fd := range fds {
			target, err := os.Readlink(filepath.Join(fdDir, fd.Name()))
			if err != nil || !strings.HasPrefix(target, "socket:[") || !strings.HasSuffix(target, "]") {
				continue
			}
			inode, err := strconv.ParseInt(target[8:len(target)-1], 10, 64)
			if err != nil {
				continue
			}
			if _, wanted := inodes[inode]; !wanted {
				continue
			}
			if procName == "" {
				if comm, err := os.ReadFile(filepath.Join("/proc", e.Name(), "comm")); err == nil {
					procName = strings.TrimSpace(string(comm))
				}
			}
			res[inode] = struct {
				PID  int
				Name string
			}{PID: pid, Name: procName}
			if len(res) == len(inodes) {
				return res
			}
		}
	}
	return res
}

func ReadActiveUDPSockets() []UDPSocketEntry {
	switch runtime.GOOS {
	case "linux":
		var out []UDPSocketEntry
		if b, err := os.ReadFile("/proc/net/udp"); err == nil {
			out = append(out, ParseProcNetUDP(string(b), false)...)
		}
		if b, err := os.ReadFile("/proc/net/udp6"); err == nil {
			out = append(out, ParseProcNetUDP(string(b), true)...)
		}
		return out
	case "darwin":
		return readMacOSUDPSockets()
	case "windows":
		return readWindowsUDPSockets()
	default:
		return nil
	}
}

// ParseMacOSLsofUDP parses `lsof -nP -iUDP -F pcn` output into connected UDPSocketEntry values.
func ParseMacOSLsofUDP(output string) []UDPSocketEntry {
	var entries []UDPSocketEntry
	var curPID *int
	var curCmd string

	sc := bufio.NewScanner(strings.NewReader(output))
	for sc.Scan() {
		line := sc.Text()
		if len(line) < 2 {
			continue
		}
		tag, val := line[0], line[1:]
		switch tag {
		case 'p':
			if pid, err := strconv.Atoi(strings.TrimSpace(val)); err == nil {
				p := pid
				curPID = &p
			}
		case 'c':
			curCmd = strings.TrimSpace(val)
		case 'n':
			arrow := strings.Index(val, "->")
			if arrow < 0 {
				continue
			}
			localPart := val[:arrow]
			remPart := val[arrow+2:]
			var ipStr, portStr string
			if strings.HasPrefix(remPart, "[") {
				closeIdx := strings.Index(remPart, "]:")
				if closeIdx < 0 {
					continue
				}
				ipStr = remPart[1:closeIdx]
				portStr = remPart[closeIdx+2:]
			} else {
				colonIdx := strings.LastIndex(remPart, ":")
				if colonIdx < 0 {
					continue
				}
				ipStr = remPart[:colonIdx]
				portStr = remPart[colonIdx+1:]
			}
			remPort, err := strconv.Atoi(portStr)
			if err != nil || remPort <= 0 {
				continue
			}
			addr, err := netip.ParseAddr(ipStr)
			if err != nil {
				continue
			}
			addr = addr.Unmap()
			if addr.IsUnspecified() || addr.IsLoopback() || addr.IsLinkLocalUnicast() || addr.IsLinkLocalMulticast() || addr.IsMulticast() {
				continue
			}
			localPort := 0
			if c := strings.LastIndex(localPart, ":"); c >= 0 {
				localPort, _ = strconv.Atoi(localPart[c+1:])
			}
			var pidCopy *int
			if curPID != nil {
				v := *curPID
				pidCopy = &v
			}
			entries = append(entries, UDPSocketEntry{
				RemoteIP:    addr.String(),
				RemotePort:  remPort,
				LocalPort:   localPort,
				PID:         pidCopy,
				ProcessName: curCmd,
			})
		}
	}
	return entries
}

func readMacOSUDPSockets() []UDPSocketEntry {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	out, err := exec.CommandContext(ctx, "lsof", "-nP", "-iUDP", "-F", "pcn").Output()
	if err != nil {
		return nil
	}
	return ParseMacOSLsofUDP(string(out))
}

func ListRunningProcesses() map[int]string {
	out := make(map[int]string)
	switch runtime.GOOS {
	case "linux":
		entries, err := os.ReadDir("/proc")
		if err != nil {
			return out
		}
		for _, e := range entries {
			if !e.IsDir() {
				continue
			}
			pid, err := strconv.Atoi(e.Name())
			if err != nil {
				continue
			}
			if comm, err := os.ReadFile(filepath.Join("/proc", e.Name(), "comm")); err == nil {
				out[pid] = strings.TrimSpace(string(comm))
			}
		}
	case "darwin":
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		if raw, err := exec.CommandContext(ctx, "ps", "-axo", "pid=,comm=").Output(); err == nil {
			sc := bufio.NewScanner(strings.NewReader(string(raw)))
			for sc.Scan() {
				f := strings.Fields(sc.Text())
				if len(f) >= 2 {
					if pid, err := strconv.Atoi(f[0]); err == nil {
						out[pid] = filepath.Base(f[1])
					}
				}
			}
		}
	case "windows":
		if procs := listWindowsProcesses(); len(procs) > 0 {
			return procs
		}
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		if raw, err := exec.CommandContext(ctx, "tasklist", "/FO", "CSV", "/NH").Output(); err == nil {
			sc := bufio.NewScanner(strings.NewReader(string(raw)))
			for sc.Scan() {
				parts := strings.Split(sc.Text(), `","`)
				if len(parts) >= 2 {
					name := strings.Trim(parts[0], `"`)
					pidStr := strings.Trim(parts[1], `"`)
					if pid, err := strconv.Atoi(pidStr); err == nil {
						out[pid] = name
					}
				}
			}
		}
	}
	return out
}

func isWebRTCMediaUDPPort(port int) bool {
	if port < 1024 {
		return false
	}
	switch port {
	case 1900, 5353:
		return false
	}
	return true
}

func formatEndpoint(ip string, port int) string {
	return fmt.Sprintf("%s:%d", ip, port)
}
