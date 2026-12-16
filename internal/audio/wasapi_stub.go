//go:build !windows

package audio

import "errors"

func startWindowsWASAPICapture(_ bool, _ string, _, _ int) (trackCapturer, error) {
	return nil, errors.New("WASAPI capture is only supported on Windows")
}
