//go:build windows

package detector

import (
	"encoding/binary"
	"net/netip"
	"syscall"
	"unsafe"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"
)

const winConsentBase = `SOFTWARE\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore`

func readConsentSubkey(capability, subkeyPath string, isPackaged bool) []WindowsActiveDeviceUsage {
	k, err := registry.OpenKey(registry.CURRENT_USER, subkeyPath, registry.READ)
	if err != nil {
		return nil
	}
	defer k.Close()

	names, err := k.ReadSubKeyNames(-1)
	if err != nil {
		return nil
	}

	var active []WindowsActiveDeviceUsage
	for _, name := range names {
		if isPackaged && (name == "NonPackaged" || name == "nonpackaged") {
			continue
		}
		sub, err := registry.OpenKey(k, name, registry.QUERY_VALUE)
		if err != nil {
			continue
		}
		startVal, _, err1 := sub.GetIntegerValue("LastUsedTimeStart")
		stopVal, _, err2 := sub.GetIntegerValue("LastUsedTimeStop")
		_ = sub.Close()
		if err1 == nil && err2 == nil && startVal > 0 && stopVal == 0 {
			active = append(active, WindowsActiveDeviceUsage{
				Capability:        capability,
				RawKey:            name,
				AppStem:           NormalizeConsentKeyToStem(name, isPackaged),
				IsPackaged:        isPackaged,
				StartedAtFiletime: startVal,
			})
		}
	}
	return active
}

func readWindowsActiveDeviceUsages() []WindowsActiveDeviceUsage {
	var usages []WindowsActiveDeviceUsage
	for _, capName := range []string{"microphone", "webcam"} {
		base := winConsentBase + `\` + capName
		usages = append(usages, readConsentSubkey(capName, base+`\NonPackaged`, false)...)
		usages = append(usages, readConsentSubkey(capName, base, true)...)
	}
	return usages
}

var (
	modUser32               = windows.NewLazySystemDLL("user32.dll")
	procEnumWindows         = modUser32.NewProc("EnumWindows")
	procIsWindowVisible     = modUser32.NewProc("IsWindowVisible")
	procGetWindowTextLenW   = modUser32.NewProc("GetWindowTextLengthW")
	procGetWindowTextW      = modUser32.NewProc("GetWindowTextW")
	modIphlpapi             = windows.NewLazySystemDLL("iphlpapi.dll")
	procGetExtendedUdpTable = modIphlpapi.NewProc("GetExtendedUdpTable")
)

func listWindowsVisibleTitles() []string {
	var titles []string
	cb := syscall.NewCallback(func(hwnd uintptr, _ uintptr) uintptr {
		vis, _, _ := procIsWindowVisible.Call(hwnd)
		if vis == 0 {
			return 1
		}
		n, _, _ := procGetWindowTextLenW.Call(hwnd)
		if n == 0 || n > 512 {
			return 1
		}
		buf := make([]uint16, n+1)
		got, _, _ := procGetWindowTextW.Call(hwnd, uintptr(unsafe.Pointer(&buf[0])), uintptr(len(buf)))
		if got > 0 {
			if s := windows.UTF16ToString(buf[:got]); s != "" {
				titles = append(titles, s)
			}
		}
		return 1
	})
	_, _, _ = procEnumWindows.Call(cb, 0)
	return titles
}

// listWindowsProcesses uses CreateToolhelp32Snapshot directly (zero subprocesses, <1ms).
func listWindowsProcesses() map[int]string {
	out := make(map[int]string)
	snap, err := windows.CreateToolhelp32Snapshot(windows.TH32CS_SNAPPROCESS, 0)
	if err != nil {
		return out
	}
	defer windows.CloseHandle(snap)

	var pe windows.ProcessEntry32
	pe.Size = uint32(unsafe.Sizeof(pe))
	if err := windows.Process32First(snap, &pe); err != nil {
		return out
	}
	for {
		name := windows.UTF16ToString(pe.ExeFile[:])
		if name != "" {
			out[int(pe.ProcessID)] = name
		}
		if err := windows.Process32Next(snap, &pe); err != nil {
			break
		}
	}
	return out
}

// readWindowsUDPSockets queries iphlpapi.dll GetExtendedUdpTable for AF_INET & AF_INET6.
func readWindowsUDPSockets() []UDPSocketEntry {
	const (
		afInet          = 2
		afInet6         = 23
		udpTableOwnerID = 1
	)
	procs := listWindowsProcesses()
	var entries []UDPSocketEntry

	// IPv4 MIB_UDPROW_OWNER_PID: {dwLocalAddr uint32, dwLocalPort uint32, dwOwningPid uint32} (12 bytes)
	var size uint32
	_, _, _ = procGetExtendedUdpTable.Call(0, uintptr(unsafe.Pointer(&size)), 0, afInet, udpTableOwnerID, 0)
	if size > 4 {
		buf := make([]byte, size)
		r, _, _ := procGetExtendedUdpTable.Call(uintptr(unsafe.Pointer(&buf[0])), uintptr(unsafe.Pointer(&size)), 0, afInet, udpTableOwnerID, 0)
		if r == 0 && len(buf) >= 4 {
			count := int(binary.LittleEndian.Uint32(buf[0:4]))
			for i := 0; i < count; i++ {
				off := 4 + i*12
				if off+12 > len(buf) {
					break
				}
				portNet := binary.LittleEndian.Uint32(buf[off+4 : off+8])
				localPort := int(((portNet & 0xFF) << 8) | ((portNet >> 8) & 0xFF))
				pid := int(binary.LittleEndian.Uint32(buf[off+8 : off+12]))
				pidCopy := pid
				entries = append(entries, UDPSocketEntry{
					RemoteIP:    netip.IPv4Unspecified().String(),
					RemotePort:  0,
					LocalPort:   localPort,
					PID:         &pidCopy,
					ProcessName: procs[pid],
				})
			}
		}
	}

	// IPv6 MIB_UDP6ROW_OWNER_PID: {ucLocalAddr [16]byte, dwLocalScopeId uint32, dwLocalPort uint32, dwOwningPid uint32} (28 bytes)
	size = 0
	_, _, _ = procGetExtendedUdpTable.Call(0, uintptr(unsafe.Pointer(&size)), 0, afInet6, udpTableOwnerID, 0)
	if size > 4 {
		buf := make([]byte, size)
		r, _, _ := procGetExtendedUdpTable.Call(uintptr(unsafe.Pointer(&buf[0])), uintptr(unsafe.Pointer(&size)), 0, afInet6, udpTableOwnerID, 0)
		if r == 0 && len(buf) >= 4 {
			count := int(binary.LittleEndian.Uint32(buf[0:4]))
			for i := 0; i < count; i++ {
				off := 4 + i*28
				if off+28 > len(buf) {
					break
				}
				portNet := binary.LittleEndian.Uint32(buf[off+20 : off+24])
				localPort := int(((portNet & 0xFF) << 8) | ((portNet >> 8) & 0xFF))
				pid := int(binary.LittleEndian.Uint32(buf[off+24 : off+28]))
				pidCopy := pid
				entries = append(entries, UDPSocketEntry{
					RemoteIP:    netip.IPv6Unspecified().String(),
					RemotePort:  0,
					LocalPort:   localPort,
					PID:         &pidCopy,
					ProcessName: procs[pid],
				})
			}
		}
	}
	return entries
}
