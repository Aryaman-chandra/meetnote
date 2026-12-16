package audio

import (
	"bytes"
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"time"

	"github.com/Aryaman-chandra/meetnote/internal/config"
	"github.com/Aryaman-chandra/meetnote/internal/models"
)

// RepairWAVHeader fixes the RIFF and data chunk sizes of a 16-bit PCM WAV file
// if ffmpeg/capture was interrupted mid-stream.
func RepairWAVHeader(path string) {
	info, err := os.Stat(path)
	if err != nil || info.Size() < 44 {
		return
	}
	f, err := os.OpenFile(path, os.O_RDWR, 0)
	if err != nil {
		return
	}
	defer f.Close()

	header := make([]byte, 44)
	if _, err := io.ReadFull(f, header); err != nil {
		return
	}
	if string(header[0:4]) != "RIFF" || string(header[8:12]) != "WAVE" {
		return
	}
	fileSize := info.Size()
	riffSize := uint32(min(fileSize-8, 0xFFFFFFFF))
	var buf4 [4]byte
	binary.LittleEndian.PutUint32(buf4[:], riffSize)
	_, _ = f.WriteAt(buf4[:], 4)

	// Locate "data" subchunk (usually at offset 36, occasionally after LIST/INFO)
	scanLen := min(fileSize, 4096)
	headBuf := make([]byte, scanLen)
	_, _ = f.ReadAt(headBuf, 0)
	idx := bytes.Index(headBuf[12:], []byte("data"))
	if idx >= 0 {
		dataOff := int64(12 + idx)
		dataSize := uint32(min(fileSize-(dataOff+8), 0xFFFFFFFF))
		binary.LittleEndian.PutUint32(buf4[:], dataSize)
		_, _ = f.WriteAt(buf4[:], dataOff+4)
	}
}

// GetWAVDuration returns duration in seconds for a standard PCM WAV file.
func GetWAVDuration(path string) float64 {
	info, err := os.Stat(path)
	if err != nil || info.Size() < 44 {
		return 0
	}
	RepairWAVHeader(path)
	f, err := os.Open(path)
	if err != nil {
		return 0
	}
	defer f.Close()
	buf := make([]byte, min(info.Size(), 4096))
	n, _ := f.Read(buf)
	if n < 44 || string(buf[0:4]) != "RIFF" || string(buf[8:12]) != "WAVE" {
		return 0
	}
	fmtIdx := bytes.Index(buf[12:n], []byte("fmt "))
	dataIdx := bytes.Index(buf[12:n], []byte("data"))
	if fmtIdx < 0 || dataIdx < 0 {
		return 0
	}
	fmtOff := 12 + fmtIdx
	if fmtOff+20 > n {
		return 0
	}
	byteRate := binary.LittleEndian.Uint32(buf[fmtOff+16 : fmtOff+20])
	if byteRate == 0 {
		return 0
	}
	dataOff := 12 + dataIdx
	if dataOff+8 > n {
		return 0
	}
	dataBytes := binary.LittleEndian.Uint32(buf[dataOff+4 : dataOff+8])
	if int64(dataBytes) == 0 || int64(dataBytes) > info.Size() {
		dataBytes = uint32(max(0, info.Size()-int64(dataOff+8)))
	}
	return float64(dataBytes) / float64(byteRate)
}

// ConcatenateWAVFiles losslessly merges 1+ 16-bit PCM WAV parts into outputPath
// and deletes temporary part files.
func ConcatenateWAVFiles(partPaths []string, outputPath string) string {
	var valid []string
	for _, p := range partPaths {
		info, err := os.Stat(p)
		if err != nil || info.Size() < 44 {
			continue
		}
		RepairWAVHeader(p)
		valid = append(valid, p)
	}

	var result string
	if len(valid) == 1 {
		only := valid[0]
		if only != outputPath {
			_ = os.Rename(only, outputPath)
		}
		result = outputPath
	} else if len(valid) > 1 {
		tmpOut := outputPath + ".concat.wav"
		if err := concatPCMParts(valid, tmpOut); err == nil {
			_ = os.Rename(tmpOut, outputPath)
			result = outputPath
		} else {
			_ = os.Remove(tmpOut)
			log.Printf("WAV concatenation error: %v", err)
		}
	}

	for _, p := range partPaths {
		if p != outputPath {
			_ = os.Remove(p)
		}
	}
	return result
}

func concatPCMParts(parts []string, outPath string) error {
	// Read standard fmt chunk from first valid WAV
	firstData, err := os.ReadFile(parts[0])
	if err != nil || len(firstData) < 44 {
		return fmt.Errorf("invalid first wav part")
	}
	fmtIdx := bytes.Index(firstData[12:], []byte("fmt "))
	if fmtIdx < 0 {
		return fmt.Errorf("missing fmt chunk")
	}
	fmtOff := 12 + fmtIdx
	channels := binary.LittleEndian.Uint16(firstData[fmtOff+10 : fmtOff+12])
	sampleRate := binary.LittleEndian.Uint32(firstData[fmtOff+12 : fmtOff+16])
	bitsPerSample := binary.LittleEndian.Uint16(firstData[fmtOff+22 : fmtOff+24])
	if channels == 0 {
		channels = 1
	}
	if sampleRate == 0 {
		sampleRate = 16000
	}
	if bitsPerSample == 0 {
		bitsPerSample = 16
	}

	out, err := os.Create(outPath)
	if err != nil {
		return err
	}
	defer out.Close()

	// Write 44-byte placeholder canonical PCM WAV header
	header := make([]byte, 44)
	copy(header[0:4], "RIFF")
	copy(header[8:12], "WAVE")
	copy(header[12:16], "fmt ")
	binary.LittleEndian.PutUint32(header[16:20], 16)
	binary.LittleEndian.PutUint16(header[20:22], 1) // PCM
	binary.LittleEndian.PutUint16(header[22:24], channels)
	binary.LittleEndian.PutUint32(header[24:28], sampleRate)
	byteRate := sampleRate * uint32(channels) * uint32(bitsPerSample/8)
	blockAlign := channels * (bitsPerSample / 8)
	binary.LittleEndian.PutUint32(header[28:32], byteRate)
	binary.LittleEndian.PutUint16(header[32:34], blockAlign)
	binary.LittleEndian.PutUint16(header[34:36], bitsPerSample)
	copy(header[36:40], "data")
	if _, err := out.Write(header); err != nil {
		return err
	}

	var totalData uint32
	for _, p := range parts {
		f, err := os.Open(p)
		if err != nil {
			continue
		}
		probe := make([]byte, 4096)
		n, _ := f.Read(probe)
		dIdx := bytes.Index(probe[:n], []byte("data"))
		if dIdx >= 0 && dIdx+8 <= n {
			_, _ = f.Seek(int64(dIdx+8), io.SeekStart)
			written, _ := io.Copy(out, f)
			totalData += uint32(written)
		}
		_ = f.Close()
	}

	var b4 [4]byte
	binary.LittleEndian.PutUint32(b4[:], 36+totalData)
	_, _ = out.WriteAt(b4[:], 4)
	binary.LittleEndian.PutUint32(b4[:], totalData)
	_, _ = out.WriteAt(b4[:], 40)
	return nil
}

func BuildMixedAudio(micPath, sysPath, outputPath string) string {
	if !HasFFmpeg() {
		return ""
	}
	var inputs []string
	for _, p := range []string{micPath, sysPath} {
		if p != "" {
			if st, err := os.Stat(p); err == nil && st.Size() > 100 {
				inputs = append(inputs, p)
			}
		}
	}
	if len(inputs) == 0 {
		return ""
	}

	var args []string
	if len(inputs) == 1 {
		args = []string{"-hide_banner", "-loglevel", "error", "-y", "-i", inputs[0], "-c:a", "libopus", "-b:a", "48k", outputPath}
	} else {
		args = []string{
			"-hide_banner", "-loglevel", "error", "-y",
			"-i", inputs[0], "-i", inputs[1],
			"-filter_complex", "amix=inputs=2:duration=longest:dropout_transition=0:normalize=0",
			"-c:a", "libopus", "-b:a", "48k", outputPath,
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()
	if err := exec.CommandContext(ctx, "ffmpeg", args...).Run(); err == nil {
		if st, err := os.Stat(outputPath); err == nil && st.Size() > 100 {
			return outputPath
		}
	}
	return ""
}

func TranscodeToWAV(srcPath, destWAV string, sampleRate, channels int) error {
	if !HasFFmpeg() {
		return errors.New("ffmpeg is required to import audio/video files")
	}
	if err := os.MkdirAll(filepath.Dir(destWAV), 0o755); err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Minute)
	defer cancel()
	cmd := exec.CommandContext(ctx, "ffmpeg",
		"-hide_banner", "-loglevel", "error", "-y",
		"-i", srcPath, "-vn",
		"-ac", fmt.Sprintf("%d", channels),
		"-ar", fmt.Sprintf("%d", sampleRate),
		"-c:a", "pcm_s16le", destWAV,
	)
	if out, err := cmd.CombinedOutput(); err != nil {
		return fmt.Errorf("ffmpeg transcode failed: %s (%w)", strings.TrimSpace(string(out)), err)
	}
	return nil
}

func ArchiveWAVToOpus(wavPath string) string {
	if !HasFFmpeg() || !strings.HasSuffix(strings.ToLower(wavPath), ".wav") {
		return ""
	}
	opusPath := strings.TrimSuffix(wavPath, filepath.Ext(wavPath)) + ".opus"
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()
	if err := exec.CommandContext(ctx, "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", wavPath, "-c:a", "libopus", "-b:a", "48k", opusPath).Run(); err == nil {
		if st, err := os.Stat(opusPath); err == nil && st.Size() > 200 {
			_ = os.Remove(wavPath)
			return opusPath
		}
	}
	return ""
}

type trackCapturer interface {
	alive() bool
	pid() int
	stop(timeout time.Duration)
	errText() string
}

type captureHandle struct {
	cmd    *exec.Cmd
	stdin  io.WriteCloser
	stderr *bytes.Buffer
	done   chan struct{}
}

func (h *captureHandle) errText() string {
	if h.stderr == nil {
		return ""
	}
	return strings.TrimSpace(h.stderr.String())
}

func startTrackCapture(device, outPath string, sampleRate, channels int) (trackCapturer, error) {
	if runtime.GOOS == "windows" {
		switch strings.ToLower(strings.TrimSpace(device)) {
		case "wasapi:loopback":
			return startWindowsWASAPICapture(true, outPath, sampleRate, channels)
		case "wasapi:mic":
			return startWindowsWASAPICapture(false, outPath, sampleRate, channels)
		}
	}
	return startFFmpegCapture(device, outPath, sampleRate, channels)
}

func startFFmpegCapture(device string, outPath string, sampleRate, channels int) (*captureHandle, error) {
	if !HasFFmpeg() {
		return nil, errors.New("ffmpeg not found in PATH")
	}
	var inArgs []string
	switch runtime.GOOS {
	case "linux":
		inArgs = []string{"-f", "pulse", "-i", device}
	case "darwin":
		inArgs = []string{"-f", "avfoundation", "-i", device}
	case "windows":
		inArgs = []string{"-f", "dshow", "-i", device}
	default:
		inArgs = []string{"-f", "pulse", "-i", device}
	}
	args := append([]string{"-hide_banner", "-loglevel", "error", "-y"}, inArgs...)
	args = append(args,
		"-ac", fmt.Sprintf("%d", channels),
		"-ar", fmt.Sprintf("%d", sampleRate),
		"-c:a", "pcm_s16le",
		outPath,
	)

	cmd := exec.Command("ffmpeg", args...)
	stdin, err := cmd.StdinPipe()
	if err != nil {
		return nil, err
	}
	var errBuf bytes.Buffer
	cmd.Stderr = &errBuf
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	h := &captureHandle{
		cmd:    cmd,
		stdin:  stdin,
		stderr: &errBuf,
		done:   make(chan struct{}),
	}
	go func() {
		_ = cmd.Wait()
		close(h.done)
	}()
	return h, nil
}

func (h *captureHandle) alive() bool {
	select {
	case <-h.done:
		return false
	default:
		return true
	}
}

func (h *captureHandle) pid() int {
	if h.cmd != nil && h.cmd.Process != nil {
		return h.cmd.Process.Pid
	}
	return 0
}

func (h *captureHandle) stop(timeout time.Duration) {
	if h.stdin != nil {
		_, _ = io.WriteString(h.stdin, "q\n")
		_ = h.stdin.Close()
	}
	select {
	case <-h.done:
		return
	case <-time.After(timeout):
	}
	if h.cmd != nil && h.cmd.Process != nil {
		_ = h.cmd.Process.Kill()
	}
	select {
	case <-h.done:
	case <-time.After(1 * time.Second):
	}
}

type activeRecording struct {
	meetingID         string
	title             string
	meetingDir        string
	startedAt         time.Time
	segmentStart      time.Time
	accumulatedSec    float64
	isPaused          bool
	segmentIndex      int
	micDevice         string
	sysDevice         string
	handles           map[string]trackCapturer
	micParts          []string
	sysParts          []string
}

type StopResult struct {
	MeetingID       string
	EndedAt         time.Time
	DurationSeconds float64
	MicPath         *string
	SystemPath      *string
	MixedPath       *string
}

type Recorder struct {
	mu     sync.Mutex
	cfg    config.AudioConfig
	active *activeRecording
}

func NewRecorder(cfg config.AudioConfig) *Recorder {
	return &Recorder{cfg: cfg}
}

func (r *Recorder) UpdateConfig(cfg config.AudioConfig) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.cfg = cfg
}

func (r *Recorder) ActiveCapturePIDs() map[int]struct{} {
	r.mu.Lock()
	defer r.mu.Unlock()
	pids := make(map[int]struct{})
	if r.active == nil {
		return pids
	}
	for _, h := range r.active.handles {
		if h.alive() {
			if p := h.pid(); p > 0 {
				pids[p] = struct{}{}
			}
		}
	}
	return pids
}

func (r *Recorder) elapsedLocked(rec *activeRecording) float64 {
	if rec.isPaused || rec.segmentStart.IsZero() {
		return rec.accumulatedSec
	}
	return rec.accumulatedSec + time.Since(rec.segmentStart).Seconds()
}

func (r *Recorder) Status() models.RecordingStatus {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.active == nil {
		return models.RecordingStatus{IsRecording: false, IsPaused: false}
	}
	mid := r.active.meetingID
	title := r.active.title
	st := r.active.startedAt
	var micPtr, sysPtr *string
	if r.active.micDevice != "" {
		v := r.active.micDevice
		micPtr = &v
	}
	if r.active.sysDevice != "" {
		v := r.active.sysDevice
		sysPtr = &v
	}
	return models.RecordingStatus{
		IsRecording:    true,
		IsPaused:       r.active.isPaused,
		MeetingID:      &mid,
		Title:          &title,
		StartedAt:      &st,
		ElapsedSeconds: float64(int(r.elapsedLocked(r.active)*100)) / 100.0,
		MicDevice:      micPtr,
		SystemDevice:   sysPtr,
	}
}

func (r *Recorder) startSegmentHandlesLocked(meetingDir string, segIdx int, micDev, sysDev string) (map[string]trackCapturer, string, string, error) {
	handles := make(map[string]trackCapturer)
	var micPart, sysPart string
	if micDev != "" {
		micPart = filepath.Join(meetingDir, fmt.Sprintf("mic_part%d.wav", segIdx))
		h, err := startTrackCapture(micDev, micPart, r.cfg.SampleRate, r.cfg.Channels)
		if err != nil {
			return nil, "", "", err
		}
		handles["mic"] = h
	}
	if sysDev != "" {
		sysPart = filepath.Join(meetingDir, fmt.Sprintf("system_part%d.wav", segIdx))
		h, err := startTrackCapture(sysDev, sysPart, r.cfg.SampleRate, r.cfg.Channels)
		if err != nil {
			for _, prev := range handles {
				prev.stop(1 * time.Second)
			}
			return nil, "", "", err
		}
		handles["system"] = h
	}

	time.Sleep(150 * time.Millisecond)
	var errs []string
	for name, h := range handles {
		if !h.alive() {
			errs = append(errs, fmt.Sprintf("%s: %s", name, h.errText()))
			delete(handles, name)
		}
	}
	if len(handles) == 0 {
		return nil, "", "", fmt.Errorf("failed to start audio capture: %s", strings.Join(errs, "; "))
	}
	if _, ok := handles["mic"]; !ok {
		micPart = ""
	}
	if _, ok := handles["system"]; !ok {
		sysPart = ""
	}
	return handles, micPart, sysPart, nil
}

func (r *Recorder) Start(meetingID, title, meetingDir string, micReq, sysReq *string) (models.RecordingStatus, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.active != nil {
		return models.RecordingStatus{}, fmt.Errorf("already recording meeting '%s' (%s)", r.active.title, r.active.meetingID)
	}
	micDev, sysDev := ResolveCaptureDevices(micReq, sysReq, r.cfg)
	if micDev == "" && sysDev == "" {
		return models.RecordingStatus{}, fmt.Errorf("no microphone or speaker monitor found on %s; run `meetnote doctor`", runtime.GOOS)
	}
	if err := os.MkdirAll(meetingDir, 0o755); err != nil {
		return models.RecordingStatus{}, err
	}

	handles, micPart, sysPart, err := r.startSegmentHandlesLocked(meetingDir, 0, micDev, sysDev)
	if err != nil {
		return models.RecordingStatus{}, err
	}

	rec := &activeRecording{
		meetingID:    meetingID,
		title:        title,
		meetingDir:   meetingDir,
		startedAt:    models.UTCNow(),
		segmentStart: time.Now(),
		micDevice:    micDev,
		sysDevice:    sysDev,
		handles:      handles,
	}
	if micPart != "" {
		rec.micParts = append(rec.micParts, micPart)
	}
	if sysPart != "" {
		rec.sysParts = append(rec.sysParts, sysPart)
	}
	r.active = rec
	SendNotification("Recording Started", title, r.cfg.Notify, "normal")
	return r.statusUnlocked(), nil
}

func (r *Recorder) statusUnlocked() models.RecordingStatus {
	if r.active == nil {
		return models.RecordingStatus{}
	}
	mid, title, st := r.active.meetingID, r.active.title, r.active.startedAt
	var micPtr, sysPtr *string
	if r.active.micDevice != "" {
		v := r.active.micDevice
		micPtr = &v
	}
	if r.active.sysDevice != "" {
		v := r.active.sysDevice
		sysPtr = &v
	}
	return models.RecordingStatus{
		IsRecording:    true,
		IsPaused:       r.active.isPaused,
		MeetingID:      &mid,
		Title:          &title,
		StartedAt:      &st,
		ElapsedSeconds: float64(int(r.elapsedLocked(r.active)*100)) / 100.0,
		MicDevice:      micPtr,
		SystemDevice:   sysPtr,
	}
}

func (r *Recorder) Pause() (models.RecordingStatus, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.active == nil {
		return models.RecordingStatus{}, errors.New("no active recording to pause")
	}
	if r.active.isPaused {
		return r.statusUnlocked(), nil
	}
	r.active.accumulatedSec = r.elapsedLocked(r.active)
	r.active.segmentStart = time.Time{}
	r.active.isPaused = true
	for _, h := range r.active.handles {
		h.stop(4 * time.Second)
	}
	r.active.handles = map[string]trackCapturer{}
	SendNotification("Recording Paused", fmt.Sprintf("%s (%s)", r.active.title, models.FormatTimestamp(r.active.accumulatedSec)), r.cfg.Notify, "normal")
	return r.statusUnlocked(), nil
}

func (r *Recorder) Resume() (models.RecordingStatus, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.active == nil {
		return models.RecordingStatus{}, errors.New("no active recording to resume")
	}
	if !r.active.isPaused {
		return r.statusUnlocked(), nil
	}
	r.active.segmentIndex++
	handles, micPart, sysPart, err := r.startSegmentHandlesLocked(r.active.meetingDir, r.active.segmentIndex, r.active.micDevice, r.active.sysDevice)
	if err != nil {
		return models.RecordingStatus{}, err
	}
	r.active.handles = handles
	if micPart != "" {
		r.active.micParts = append(r.active.micParts, micPart)
	}
	if sysPart != "" {
		r.active.sysParts = append(r.active.sysParts, sysPart)
	}
	r.active.segmentStart = time.Now()
	r.active.isPaused = false
	SendNotification("Recording Resumed", r.active.title, r.cfg.Notify, "normal")
	return r.statusUnlocked(), nil
}

func (r *Recorder) Stop() (StopResult, error) {
	r.mu.Lock()
	rec := r.active
	if rec == nil {
		r.mu.Unlock()
		return StopResult{}, errors.New("no active recording to stop")
	}
	wallDur := r.elapsedLocked(rec)
	handles := rec.handles
	r.active = nil
	r.mu.Unlock()

	var wg sync.WaitGroup
	for _, h := range handles {
		wg.Add(1)
		go func(ch trackCapturer) {
			defer wg.Done()
			ch.stop(4 * time.Second)
		}(h)
	}
	wg.Wait()

	micFinal := ConcatenateWAVFiles(rec.micParts, filepath.Join(rec.meetingDir, "mic.wav"))
	sysFinal := ConcatenateWAVFiles(rec.sysParts, filepath.Join(rec.meetingDir, "system.wav"))

	var mixedFinal string
	if r.cfg.GenerateMixedOpus {
		mixedFinal = BuildMixedAudio(micFinal, sysFinal, filepath.Join(rec.meetingDir, "mixed.opus"))
	}

	dur := max(GetWAVDuration(micFinal), GetWAVDuration(sysFinal))
	if dur <= 0 {
		dur = wallDur
	}

	var micPtr, sysPtr, mixPtr *string
	if micFinal != "" {
		micPtr = &micFinal
	}
	if sysFinal != "" {
		sysPtr = &sysFinal
	}
	if mixedFinal != "" {
		mixPtr = &mixedFinal
	}

	SendNotification("Recording Saved", fmt.Sprintf("%s (%s)", rec.title, models.FormatTimestamp(dur)), r.cfg.Notify, "normal")
	return StopResult{
		MeetingID:       rec.meetingID,
		EndedAt:         models.UTCNow(),
		DurationSeconds: float64(int(dur*100)) / 100.0,
		MicPath:         micPtr,
		SystemPath:      sysPtr,
		MixedPath:       mixPtr,
	}, nil
}
