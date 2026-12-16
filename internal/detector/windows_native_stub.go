//go:build !windows

package detector

func readWindowsActiveDeviceUsages() []WindowsActiveDeviceUsage { return nil }
func listWindowsVisibleTitles() []string                        { return nil }
func readWindowsUDPSockets() []UDPSocketEntry                   { return nil }
func listWindowsProcesses() map[int]string                      { return map[int]string{} }
