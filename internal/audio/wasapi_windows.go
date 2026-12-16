//go:build windows

package audio

import (
	"fmt"
	"runtime"
	"sync"
	"syscall"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
)

// Pure-Go zero-CGO Windows WASAPI (Core Audio COM) loopback & microphone recorder.
// Uses ole32.dll + immutable Win32 COM vtables (mmdeviceapi.h / audioclient.h) so
// MeetNote records Windows desktop/meeting audio out-of-the-box with ZERO Stereo Mix or VB-Cable!

var (
	modOle32             = windows.NewLazySystemDLL("ole32.dll")
	procCoInitializeEx   = modOle32.NewProc("CoInitializeEx")
	procCoUninitialize   = modOle32.NewProc("CoUninitialize")
	procCoCreateInstance = modOle32.NewProc("CoCreateInstance")
	procCoTaskMemFree    = modOle32.NewProc("CoTaskMemFree")
)

var (
	clsidMMDeviceEnumerator = windows.GUID{Data1: 0xBCDE0395, Data2: 0xE52F, Data3: 0x467C, Data4: [8]byte{0x8E, 0x3D, 0xC4, 0x57, 0x92, 0x91, 0x69, 0x2E}}
	iidIMMDeviceEnumerator  = windows.GUID{Data1: 0xA95664D2, Data2: 0x9614, Data3: 0x4F35, Data4: [8]byte{0xA7, 0x46, 0xDE, 0x8D, 0xB6, 0x36, 0x17, 0xE6}}
	iidIAudioClient         = windows.GUID{Data1: 0x1CB9AD4C, Data2: 0xDBFA, Data3: 0x4C32, Data4: [8]byte{0xB1, 0x78, 0xC2, 0xF5, 0x68, 0xA7, 0x03, 0xB2}}
	iidIAudioCaptureClient  = windows.GUID{Data1: 0xC8ADBD64, Data2: 0xE71E, Data3: 0x48A0, Data4: [8]byte{0xA4, 0xDE, 0x18, 0x5C, 0x39, 0x5C, 0xD3, 0x17}}
	ksSubtypeIEEEFloat      = windows.GUID{Data1: 0x00000003, Data2: 0x0000, Data3: 0x0010, Data4: [8]byte{0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71}}
)

const (
	clsctxAll                  = 23
	coinitMultithreaded        = 0x0
	eRender                    = 0
	eCapture                   = 1
	eConsole                   = 0
	audclntShareModeShared     = 0
	audclntStreamFlagsLoopback = 0x00020000
	audclntBufferFlagsSilent   = 0x2
	waveFormatPCM              = 1
	waveFormatIEEEFloat        = 3
	waveFormatExtensible       = 0xFFFE
)

type comObj struct {
	vtbl *[32]uintptr
}

func (o *comObj) ptr() uintptr {
	return uintptr(unsafe.Pointer(o))
}

func (o *comObj) release() {
	if o == nil || o.vtbl == nil {
		return
	}
	_, _, _ = syscall.SyscallN(o.vtbl[2], o.ptr())
}

type waveFormatEx struct {
	WFormatTag      uint16
	NChannels       uint16
	NSamplesPerSec  uint32
	NAvgBytesPerSec uint32
	NBlockAlign     uint16
	WBitsPerSample  uint16
	CbSize          uint16
}

type waveFormatExtensibleStruct struct {
	Format      waveFormatEx
	Samples     uint16
	ChannelMask uint32
	SubFormat   windows.GUID
}

type wasapiCaptureHandle struct {
	stopCh chan struct{}
	doneCh chan struct{}
	mu     sync.Mutex
	errStr string
}

func (h *wasapiCaptureHandle) alive() bool {
	select {
	case <-h.doneCh:
		return false
	default:
		return true
	}
}

func (h *wasapiCaptureHandle) pid() int { return 0 }

func (h *wasapiCaptureHandle) errText() string {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.errStr
}

func (h *wasapiCaptureHandle) setErr(err error) {
	if err == nil {
		return
	}
	h.mu.Lock()
	h.errStr = err.Error()
	h.mu.Unlock()
}

func (h *wasapiCaptureHandle) stop(timeout time.Duration) {
	select {
	case <-h.stopCh:
	default:
		close(h.stopCh)
	}
	select {
	case <-h.doneCh:
	case <-time.After(timeout):
	}
}

func startWindowsWASAPICapture(loopback bool, outPath string, sampleRate, channels int) (trackCapturer, error) {
	writer, err := NewStreamingWAVWriter(outPath, sampleRate, channels)
	if err != nil {
		return nil, err
	}

	h := &wasapiCaptureHandle{
		stopCh: make(chan struct{}),
		doneCh: make(chan struct{}),
	}
	initDone := make(chan error, 1)

	go func() {
		runtime.LockOSThread()
		defer runtime.UnlockOSThread()
		defer close(h.doneCh)
		defer func() { _ = writer.Close() }()

		hr, _, _ := procCoInitializeEx.Call(0, coinitMultithreaded)
		if hr == 0 || hr == 1 {
			defer procCoUninitialize.Call()
		}

		var enumObj *comObj
		hr, _, _ = procCoCreateInstance.Call(
			uintptr(unsafe.Pointer(&clsidMMDeviceEnumerator)),
			0,
			clsctxAll,
			uintptr(unsafe.Pointer(&iidIMMDeviceEnumerator)),
			uintptr(unsafe.Pointer(&enumObj)),
		)
		if int32(hr) < 0 || enumObj == nil {
			err := fmt.Errorf("WASAPI CoCreateInstance failed (hr=0x%08x)", uint32(hr))
			h.setErr(err)
			initDone <- err
			return
		}
		defer enumObj.release()

		flow := uintptr(eCapture)
		if loopback {
			flow = uintptr(eRender)
		}
		var devObj *comObj
		// IMMDeviceEnumerator::GetDefaultAudioEndpoint (vtable index 4)
		hr, _, _ = syscall.SyscallN(enumObj.vtbl[4], enumObj.ptr(), flow, eConsole, uintptr(unsafe.Pointer(&devObj)))
		if int32(hr) < 0 || devObj == nil {
			err := fmt.Errorf("WASAPI GetDefaultAudioEndpoint failed (hr=0x%08x)", uint32(hr))
			h.setErr(err)
			initDone <- err
			return
		}
		defer devObj.release()

		var clientObj *comObj
		// IMMDevice::Activate (vtable index 3)
		hr, _, _ = syscall.SyscallN(devObj.vtbl[3], devObj.ptr(),
			uintptr(unsafe.Pointer(&iidIAudioClient)), clsctxAll, 0, uintptr(unsafe.Pointer(&clientObj)))
		if int32(hr) < 0 || clientObj == nil {
			err := fmt.Errorf("WASAPI Activate IAudioClient failed (hr=0x%08x)", uint32(hr))
			h.setErr(err)
			initDone <- err
			return
		}
		defer clientObj.release()

		var wfxPtr *waveFormatEx
		// IAudioClient::GetMixFormat (vtable index 8)
		hr, _, _ = syscall.SyscallN(clientObj.vtbl[8], clientObj.ptr(), uintptr(unsafe.Pointer(&wfxPtr)))
		if int32(hr) < 0 || wfxPtr == nil {
			err := fmt.Errorf("WASAPI GetMixFormat failed (hr=0x%08x)", uint32(hr))
			h.setErr(err)
			initDone <- err
			return
		}
		defer procCoTaskMemFree.Call(uintptr(unsafe.Pointer(wfxPtr)))

		wfx := *wfxPtr
		srcRate := int(wfx.NSamplesPerSec)
		srcCh := int(wfx.NChannels)
		bits := int(wfx.WBitsPerSample)
		isFloat := wfx.WFormatTag == waveFormatIEEEFloat
		if wfx.WFormatTag == waveFormatExtensible && wfx.CbSize >= 22 {
			ext := *(*waveFormatExtensibleStruct)(unsafe.Pointer(wfxPtr))
			isFloat = ext.SubFormat == ksSubtypeIEEEFloat
		}
		bytesPerFrame := int(wfx.NBlockAlign)
		if bytesPerFrame <= 0 {
			bytesPerFrame = srcCh * (bits / 8)
		}

		flags := uintptr(0)
		if loopback {
			flags = audclntStreamFlagsLoopback
		}
		// 1 second buffer duration in 100-ns ReferenceTime units
		const bufDur100ns = int64(10_000_000)
		// IAudioClient::Initialize (vtable index 3)
		hr, _, _ = syscall.SyscallN(clientObj.vtbl[3], clientObj.ptr(),
			audclntShareModeShared, flags, uintptr(bufDur100ns), 0, uintptr(unsafe.Pointer(wfxPtr)), 0)
		if int32(hr) < 0 {
			err := fmt.Errorf("WASAPI Initialize failed (hr=0x%08x)", uint32(hr))
			h.setErr(err)
			initDone <- err
			return
		}

		var capObj *comObj
		// IAudioClient::GetService (vtable index 14)
		hr, _, _ = syscall.SyscallN(clientObj.vtbl[14], clientObj.ptr(),
			uintptr(unsafe.Pointer(&iidIAudioCaptureClient)), uintptr(unsafe.Pointer(&capObj)))
		if int32(hr) < 0 || capObj == nil {
			err := fmt.Errorf("WASAPI GetService IAudioCaptureClient failed (hr=0x%08x)", uint32(hr))
			h.setErr(err)
			initDone <- err
			return
		}
		defer capObj.release()

		// IAudioClient::Start (vtable index 10)
		hr, _, _ = syscall.SyscallN(clientObj.vtbl[10], clientObj.ptr())
		if int32(hr) < 0 {
			err := fmt.Errorf("WASAPI Start failed (hr=0x%08x)", uint32(hr))
			h.setErr(err)
			initDone <- err
			return
		}
		// IAudioClient::Stop (vtable index 11) on exit
		defer syscall.SyscallN(clientObj.vtbl[11], clientObj.ptr())

		initDone <- nil

		ticker := time.NewTicker(15 * time.Millisecond)
		defer ticker.Stop()

		for {
			select {
			case <-h.stopCh:
				return
			case <-ticker.C:
				for {
					var pktFrames uint32
					// IAudioCaptureClient::GetNextPacketSize (vtable index 5)
					hr, _, _ = syscall.SyscallN(capObj.vtbl[5], capObj.ptr(), uintptr(unsafe.Pointer(&pktFrames)))
					if int32(hr) < 0 || pktFrames == 0 {
						break
					}
					var dataPtr *byte
					var numFrames uint32
					var bufFlags uint32
					// IAudioCaptureClient::GetBuffer (vtable index 3)
					hr, _, _ = syscall.SyscallN(capObj.vtbl[3], capObj.ptr(),
						uintptr(unsafe.Pointer(&dataPtr)),
						uintptr(unsafe.Pointer(&numFrames)),
						uintptr(unsafe.Pointer(&bufFlags)),
						0, 0)
					if int32(hr) < 0 {
						break
					}
					silent := (bufFlags&audclntBufferFlagsSilent) != 0 || dataPtr == nil
					var raw []byte
					if !silent && numFrames > 0 {
						nBytes := int(numFrames) * bytesPerFrame
						raw = unsafe.Slice(dataPtr, nBytes)
					}
					_ = writer.WriteInterleaved(raw, int(numFrames), srcRate, srcCh, bits, isFloat, silent)
					// IAudioCaptureClient::ReleaseBuffer (vtable index 4)
					_, _, _ = syscall.SyscallN(capObj.vtbl[4], capObj.ptr(), uintptr(numFrames))
				}
			}
		}
	}()

	if err := <-initDone; err != nil {
		return nil, err
	}
	return h, nil
}
