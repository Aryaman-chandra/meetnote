//go:build windows

// Package desktop provides native OS system tray and global hotkeys in pure Go (zero CGO).
package desktop

import (
	"fmt"
	"log"
	"runtime"
	"strings"
	"syscall"
	"unsafe"

	"golang.org/x/sys/windows"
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

var (
	modUser32              = windows.NewLazySystemDLL("user32.dll")
	modShell32             = windows.NewLazySystemDLL("shell32.dll")
	modKernel32            = windows.NewLazySystemDLL("kernel32.dll")
	procGetModuleHandleW   = modKernel32.NewProc("GetModuleHandleW")
	procRegisterClassExW   = modUser32.NewProc("RegisterClassExW")
	procCreateWindowExW    = modUser32.NewProc("CreateWindowExW")
	procDestroyWindow      = modUser32.NewProc("DestroyWindow")
	procDefWindowProcW     = modUser32.NewProc("DefWindowProcW")
	procGetMessageW        = modUser32.NewProc("GetMessageW")
	procTranslateMessage   = modUser32.NewProc("TranslateMessage")
	procDispatchMessageW   = modUser32.NewProc("DispatchMessageW")
	procPostQuitMessage    = modUser32.NewProc("PostQuitMessage")
	procLoadIconW          = modUser32.NewProc("LoadIconW")
	procCreatePopupMenu    = modUser32.NewProc("CreatePopupMenu")
	procAppendMenuW        = modUser32.NewProc("AppendMenuW")
	procDestroyMenu        = modUser32.NewProc("DestroyMenu")
	procTrackPopupMenu     = modUser32.NewProc("TrackPopupMenu")
	procGetCursorPos       = modUser32.NewProc("GetCursorPos")
	procSetForegroundWnd   = modUser32.NewProc("SetForegroundWindow")
	procRegisterHotKey     = modUser32.NewProc("RegisterHotKey")
	procUnregisterHotKey   = modUser32.NewProc("UnregisterHotKey")
	procShellNotifyIconW   = modShell32.NewProc("Shell_NotifyIconW")
)

const (
	wmDestroy     = 0x0002
	wmCommand     = 0x0111
	wmHotkey      = 0x0312
	wmUser        = 0x0400
	wmTrayIcon    = wmUser + 1
	wmLButtonUp   = 0x0202
	wmRButtonUp   = 0x0205
	idiApp        = 32512
	nimAdd        = 0x00000000
	nimDelete     = 0x00000002
	nifMessage    = 0x00000001
	nifIcon       = 0x00000002
	nifTip        = 0x00000004
	mfString      = 0x00000000
	mfSeparator   = 0x00000800
	tpmBottomAlign = 0x0020
	tpmLeftAlign  = 0x0000
	modAlt        = 0x0001
	modControl    = 0x0002
	modShift      = 0x0004
	modWin        = 0x0008
	modNoRepeat   = 0x4000

	cmdOpenUI       = 1001
	cmdToggleRec    = 1002
	cmdToggleNoMic  = 1003
	cmdTogglePause  = 1004
	cmdBookmark     = 1005
	cmdQuit         = 1006

	hkToggleRec   = 1
	hkOpenUI      = 2
	hkBookmark    = 3
	hkTogglePause = 4
)

type wndClassExW struct {
	Size       uint32
	Style      uint32
	WndProc    uintptr
	ClsExtra   int32
	WndExtra   int32
	Instance   uintptr
	Icon       uintptr
	Cursor     uintptr
	Background uintptr
	MenuName   *uint16
	ClassName  *uint16
	IconSm     uintptr
}

type point struct {
	X, Y int32
}

type msgStruct struct {
	Hwnd    uintptr
	Message uint32
	WParam  uintptr
	LParam  uintptr
	Time    uint32
	Pt      point
}

type notifyIconDataW struct {
	Size             uint32
	Hwnd             uintptr
	ID               uint32
	Flags            uint32
	CallbackMessage  uint32
	Icon             uintptr
	Tip              [128]uint16
	State            uint32
	StateMask        uint32
	Info             [256]uint16
	Version          uint32
	InfoTitle        [64]uint16
	InfoFlags        uint32
	GuidItem         windows.GUID
	BalloonIcon      uintptr
}

func parseWinHotkey(spec string) (uint32, uint32, bool) {
	s := strings.ToLower(strings.TrimSpace(spec))
	if s == "" {
		return 0, 0, false
	}
	var mods uint32 = modNoRepeat
	var vk uint32
	for _, tok := range strings.Split(s, "+") {
		tok = strings.Trim(strings.TrimSpace(tok), "<>")
		switch tok {
		case "ctrl", "control":
			mods |= modControl
		case "alt":
			mods |= modAlt
		case "shift":
			mods |= modShift
		case "win", "super", "cmd", "meta":
			mods |= modWin
		default:
			if len(tok) == 1 && tok[0] >= 'a' && tok[0] <= 'z' {
				vk = uint32(tok[0] - 'a' + 'A')
			} else if len(tok) == 1 && tok[0] >= '0' && tok[0] <= '9' {
				vk = uint32(tok[0])
			}
		}
	}
	return mods, vk, vk != 0
}

func registerConfiguredHotkeys(hwnd uintptr, cb TrayCallbacks) {
	items := []struct {
		id   uintptr
		spec string
		def  string
	}{
		{hkToggleRec, cb.HotkeyToggle, "<ctrl>+<alt>+r"},
		{hkOpenUI, cb.HotkeyOpenUI, "<ctrl>+<alt>+m"},
		{hkBookmark, cb.HotkeyBookmark, "<ctrl>+<alt>+b"},
		{hkTogglePause, cb.HotkeyTogglePause, "<ctrl>+<alt>+p"},
	}
	for _, it := range items {
		spec := it.spec
		if spec == "" {
			spec = it.def
		}
		if mods, vk, ok := parseWinHotkey(spec); ok {
			r, _, _ := procRegisterHotKey.Call(hwnd, it.id, uintptr(mods), uintptr(vk))
			if r != 0 {
				log.Printf("Registered Windows global hotkey %s", spec)
			}
		}
	}
}

// RunTray runs MeetNote's native Windows taskbar tray icon and global hotkeys (zero CGO).
func RunTray(cb TrayCallbacks, showIcon bool) error {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()

	hInst, _, _ := procGetModuleHandleW.Call(0)
	className, _ := windows.UTF16PtrFromString("MeetNoteTrayWindowClass")
	winTitle, _ := windows.UTF16PtrFromString("MeetNote")

	wndProc := syscall.NewCallback(func(hwnd, msg, wParam, lParam uintptr) uintptr {
		switch uint32(msg) {
		case wmTrayIcon:
			switch uint32(lParam) {
			case wmLButtonUp:
				if cb.OnOpenUI != nil {
					go cb.OnOpenUI()
				}
			case wmRButtonUp:
				showTrayMenu(hwnd)
			}
			return 0
		case wmCommand:
			switch uint16(wParam & 0xFFFF) {
			case cmdOpenUI:
				if cb.OnOpenUI != nil {
					go cb.OnOpenUI()
				}
			case cmdToggleRec:
				if cb.OnToggleRecording != nil {
					go cb.OnToggleRecording(false)
				}
			case cmdToggleNoMic:
				if cb.OnToggleRecording != nil {
					go cb.OnToggleRecording(true)
				}
			case cmdTogglePause:
				if cb.OnTogglePause != nil {
					go cb.OnTogglePause()
				}
			case cmdBookmark:
				if cb.OnBookmark != nil {
					go cb.OnBookmark()
				}
			case cmdQuit:
				_, _, _ = procDestroyWindow.Call(hwnd)
			}
			return 0
		case wmHotkey:
			switch wParam {
			case hkToggleRec:
				if cb.OnToggleRecording != nil {
					go cb.OnToggleRecording(false)
				}
			case hkOpenUI:
				if cb.OnOpenUI != nil {
					go cb.OnOpenUI()
				}
			case hkBookmark:
				if cb.OnBookmark != nil {
					go cb.OnBookmark()
				}
			case hkTogglePause:
				if cb.OnTogglePause != nil {
					go cb.OnTogglePause()
				}
			}
			return 0
		case wmDestroy:
			_, _, _ = procPostQuitMessage.Call(0)
			return 0
		}
		ret, _, _ := procDefWindowProcW.Call(hwnd, msg, wParam, lParam)
		return ret
	})

	wc := wndClassExW{
		Size:      uint32(unsafe.Sizeof(wndClassExW{})),
		WndProc:   wndProc,
		Instance:  hInst,
		ClassName: className,
	}
	_, _, _ = procRegisterClassExW.Call(uintptr(unsafe.Pointer(&wc)))

	hwnd, _, err := procCreateWindowExW.Call(
		0,
		uintptr(unsafe.Pointer(className)),
		uintptr(unsafe.Pointer(winTitle)),
		0, 0, 0, 0, 0, 0, 0, hInst, 0,
	)
	if hwnd == 0 {
		return fmt.Errorf("CreateWindowExW failed: %w", err)
	}

	registerConfiguredHotkeys(hwnd, cb)
	defer func() {
		for _, id := range []uintptr{hkToggleRec, hkOpenUI, hkBookmark, hkTogglePause} {
			_, _, _ = procUnregisterHotKey.Call(hwnd, id)
		}
	}()

	var nid notifyIconDataW
	if showIcon {
		icon, _, _ := procLoadIconW.Call(0, idiApp)
		nid = notifyIconDataW{
			Size:            uint32(unsafe.Sizeof(nid)),
			Hwnd:            hwnd,
			ID:              1,
			Flags:           nifMessage | nifIcon | nifTip,
			CallbackMessage: wmTrayIcon,
			Icon:            icon,
		}
		tipUTF16, _ := windows.UTF16FromString("MeetNote — Local Meeting Recorder & Notes")
		copy(nid.Tip[:], tipUTF16)
		_, _, _ = procShellNotifyIconW.Call(nimAdd, uintptr(unsafe.Pointer(&nid)))
		defer procShellNotifyIconW.Call(nimDelete, uintptr(unsafe.Pointer(&nid)))
	}

	var m msgStruct
	for {
		r, _, _ := procGetMessageW.Call(uintptr(unsafe.Pointer(&m)), 0, 0, 0)
		if int32(r) <= 0 {
			break
		}
		_, _, _ = procTranslateMessage.Call(uintptr(unsafe.Pointer(&m)))
		_, _, _ = procDispatchMessageW.Call(uintptr(unsafe.Pointer(&m)))
	}
	return nil
}

func showTrayMenu(hwnd uintptr) {
	menu, _, _ := procCreatePopupMenu.Call()
	if menu == 0 {
		return
	}
	defer procDestroyMenu.Call(menu)

	addItem := func(id uintptr, label string) {
		p, _ := windows.UTF16PtrFromString(label)
		_, _, _ = procAppendMenuW.Call(menu, mfString, id, uintptr(unsafe.Pointer(p)))
	}
	addItem(cmdOpenUI, "Open MeetNote Web UI")
	_, _, _ = procAppendMenuW.Call(menu, mfSeparator, 0, 0)
	addItem(cmdToggleRec, "Start / Stop Recording (Mic + Speaker)")
	addItem(cmdToggleNoMic, "Start / Stop Media Only (Mic OFF)")
	addItem(cmdTogglePause, "Pause / Resume Recording")
	addItem(cmdBookmark, "Add Quick Bookmark")
	_, _, _ = procAppendMenuW.Call(menu, mfSeparator, 0, 0)
	addItem(cmdQuit, "Quit MeetNote Tray")

	var pt point
	_, _, _ = procGetCursorPos.Call(uintptr(unsafe.Pointer(&pt)))
	_, _, _ = procSetForegroundWnd.Call(hwnd)
	_, _, _ = procTrackPopupMenu.Call(menu, tpmLeftAlign|tpmBottomAlign, uintptr(pt.X), uintptr(pt.Y), 0, hwnd, 0)
}
