package detector

import (
	"bufio"
	"context"
	"os/exec"
	"runtime"
	"strings"
	"time"
)

// startOSEventWatcher runs an unbuffered OS audio push watcher in a goroutine
// (`stdbuf -oL pactl subscribe` on Linux) that wakes the detector immediately.
func startOSEventWatcher(ctx context.Context, onWakeup func(reason string)) {
	if runtime.GOOS != "linux" {
		return
	}
	if _, err := exec.LookPath("pactl"); err != nil {
		return
	}
	go func() {
		for ctx.Err() == nil {
			var cmd *exec.Cmd
			if _, err := exec.LookPath("stdbuf"); err == nil {
				cmd = exec.CommandContext(ctx, "stdbuf", "-oL", "pactl", "subscribe")
			} else {
				cmd = exec.CommandContext(ctx, "pactl", "subscribe")
			}
			stdout, err := cmd.StdoutPipe()
			if err != nil {
				select {
				case <-ctx.Done():
					return
				case <-time.After(3 * time.Second):
					continue
				}
			}
			if err := cmd.Start(); err != nil {
				select {
				case <-ctx.Done():
					return
				case <-time.After(3 * time.Second):
					continue
				}
			}
			sc := bufio.NewScanner(stdout)
			for sc.Scan() {
				line := sc.Text()
				if (strings.Contains(line, "source-output") ||
					strings.Contains(line, "sink-input") ||
					strings.Contains(line, " on source ") ||
					strings.Contains(line, " on card ")) &&
					(strings.Contains(line, "'new'") || strings.Contains(line, "'remove'") || strings.Contains(line, "'change'")) {
					onWakeup(strings.TrimSpace(line))
				}
			}
			_ = cmd.Wait()
			if ctx.Err() != nil {
				return
			}
			select {
			case <-ctx.Done():
				return
			case <-time.After(3 * time.Second):
			}
		}
	}()
}
