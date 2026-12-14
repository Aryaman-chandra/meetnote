package detector

import (
	"context"
	"fmt"
	"os/exec"
	"runtime"
	"strings"
	"time"
)

type PromptCancelFunc = func()

var runOSPromptFn = runOSPrompt

func showConfirmationPopup(provider string, timeoutSec int, onConfirm, onDismiss func()) PromptCancelFunc {
	ctx, cancel := context.WithTimeout(context.Background(), time.Duration(timeoutSec+4)*time.Second)
	fn := runOSPromptFn
	go func() {
		defer cancel()
		choice := fn(ctx, provider, timeoutSec, false)
		if ctx.Err() == context.Canceled {
			return
		}
		if choice == "confirm" {
			onConfirm()
		} else if choice == "dismiss" || choice == "timeout" {
			onDismiss()
		}
	}()
	return cancel
}

func showMeetingEndPopup(provider string, timeoutSec int, onStop, onKeep func()) PromptCancelFunc {
	ctx, cancel := context.WithTimeout(context.Background(), time.Duration(timeoutSec+4)*time.Second)
	fn := runOSPromptFn
	go func() {
		defer cancel()
		choice := fn(ctx, provider, timeoutSec, true)
		if ctx.Err() == context.Canceled {
			return
		}
		if choice == "confirm" {
			onStop()
		} else if choice == "dismiss" || choice == "timeout" {
			onKeep()
		}
	}()
	return cancel
}

func runOSPrompt(ctx context.Context, provider string, timeoutSec int, isEnd bool) string {
	switch runtime.GOOS {
	case "linux":
		if _, err := exec.LookPath("notify-send"); err != nil {
			return "unsupported"
		}
		var args []string
		if !isEnd {
			args = []string{
				"-a", "MeetNote", "-u", "critical", "-t", fmt.Sprintf("%d", timeoutSec*1000),
				"--action=record=Record Notes", "--action=dismiss=Not Now",
				"Are you in a meeting?",
				fmt.Sprintf("%s detected. Click 'Record Notes' or press your MeetNote hotkey to start.", provider),
			}
		} else {
			args = []string{
				"-a", "MeetNote", "-u", "critical", "-t", fmt.Sprintf("%d", timeoutSec*1000),
				"--action=stop=Stop & Save", "--action=keep=Keep Recording",
				"Meeting ended — stop recording?",
				fmt.Sprintf("%s has ended, but MeetNote is still recording. Click 'Stop & Save' or press your hotkey.", provider),
			}
		}
		out, err := exec.CommandContext(ctx, "notify-send", args...).Output()
		if err != nil {
			return "timeout"
		}
		choice := strings.ToLower(strings.TrimSpace(string(out)))
		if (!isEnd && choice == "record") || (isEnd && choice == "stop") {
			return "confirm"
		}
		return "dismiss"

	case "darwin":
		if _, err := exec.LookPath("osascript"); err != nil {
			return "unsupported"
		}
		safe := strings.ReplaceAll(strings.ReplaceAll(provider, `\`, `\\`), `"`, `\"`)
		var script, confirmBtn string
		if !isEnd {
			confirmBtn = "Record Notes"
			script = fmt.Sprintf(`display dialog "%s detected. Are you in a meeting and want to record notes?" with title "MeetNote" buttons {"Not Now", "Record Notes"} default button "Record Notes" giving up after %d`, safe, timeoutSec)
		} else {
			confirmBtn = "Stop & Save"
			script = fmt.Sprintf(`display dialog "%s has ended, but MeetNote is still recording. Stop and save?" with title "MeetNote" buttons {"Keep Recording", "Stop & Save"} default button "Stop & Save" giving up after %d`, safe, timeoutSec)
		}
		out, err := exec.CommandContext(ctx, "osascript", "-e", script).Output()
		if err != nil {
			return "timeout"
		}
		s := string(out)
		if strings.Contains(s, confirmBtn) && !strings.Contains(s, "gave up:true") {
			return "confirm"
		}
		return "dismiss"

	case "windows":
		if _, err := exec.LookPath("powershell"); err != nil {
			return "unsupported"
		}
		safe := strings.ReplaceAll(provider, `'`, `''`)
		msg := fmt.Sprintf("%s detected. Are you in a meeting? Start recording notes?", safe)
		if isEnd {
			msg = fmt.Sprintf("%s has ended, but MeetNote is still recording. Stop and save?", safe)
		}
		ps := fmt.Sprintf(`Add-Type -AssemblyName System.Windows.Forms; $o = New-Object System.Windows.Forms.Form; $o.TopMost = $true; $o.StartPosition = 'CenterScreen'; $o.ShowInTaskbar = $false; $o.WindowState = 'Minimized'; $o.Show(); $o.Activate(); $r = [System.Windows.Forms.MessageBox]::Show($o, '%s', 'MeetNote', [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Question); $o.Dispose(); Write-Output $r`, msg)
		out, err := exec.CommandContext(ctx, "powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps).Output()
		if err != nil {
			return "timeout"
		}
		if strings.EqualFold(strings.TrimSpace(string(out)), "yes") {
			return "confirm"
		}
		return "dismiss"
	default:
		return "unsupported"
	}
}
