//go:build !windows

package desktop

import (
	"fmt"
	"runtime"
)

type TrayCallbacks struct {
	OnOpenUI          func()
	OnToggleRecording func(skipMic bool)
	OnTogglePause     func()
	OnBookmark        func()
	HotkeyToggle      string
	HotkeyOpenUI      string
	HotkeyBookmark    string
	HotkeyTogglePause string
}

func RunTray(_ TrayCallbacks, _ bool) error {
	if runtime.GOOS == "darwin" {
		return fmt.Errorf("native Go tray icon is currently built for Windows; on macOS run `meetnote daemon` + `meetnote ui` (and bind Shortcuts / Raycast to `meetnote toggle`)")
	}
	return fmt.Errorf("native Go tray icon is built for Windows; on Linux use Waybar (`meetnote status --waybar`) and WM keybindings (`meetnote toggle`)")
}
