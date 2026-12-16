//go:build darwin

package detector

import (
	"context"
	"os/exec"
	"strings"
	"time"
)

// readMacOSMediaSnapshot queries macOS IOKit audio engines & camera drivers using `ioreg`
// (zero CGO, zero macOS Microphone/Camera/Screen Recording permission prompts).
func readMacOSMediaSnapshot() MacOSMediaSnapshot {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()

	var snap MacOSMediaSnapshot
	if out, err := exec.CommandContext(ctx, "ioreg", "-r", "-c", "IOAudioEngine").Output(); err == nil {
		snap.MicActive, snap.SpeakerActive, snap.OutputBufferFrames, snap.OutputSampleRate = ParseIORegAudioSnapshot(string(out))
	}

	// Check active camera power state on Apple Silicon (AppleH13CamIn/AppleH11CamIn) & Intel UVC cameras
	for _, cls := range []string{"AppleH13CamIn", "AppleH16CamIn", "IOUSBHostInterface"} {
		if out, err := exec.CommandContext(ctx, "ioreg", "-r", "-c", cls).Output(); err == nil {
			s := string(out)
			if strings.Contains(s, `"FrontCameraStreaming" = Yes`) ||
				strings.Contains(s, `"ISPStreaming" = Yes`) ||
				(strings.Contains(s, "FaceTime") && strings.Contains(s, `"DevicePowerState" = 2`)) {
				snap.CameraActive = true
				break
			}
		}
	}

	procs := ListRunningProcesses()
	snap.RunningProcesses = make([]string, 0, len(procs))
	for _, name := range procs {
		snap.RunningProcesses = append(snap.RunningProcesses, name)
	}
	return snap
}
