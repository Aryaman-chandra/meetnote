// Package service is the single source of truth for every MeetNote operation,
// shared identically by the HTTP/Web GUI daemon, fast CLI, and MCP server.
package service

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"

	"github.com/Aryaman-chandra/meetnote/internal/audio"
	"github.com/Aryaman-chandra/meetnote/internal/config"
	"github.com/Aryaman-chandra/meetnote/internal/detector"
	"github.com/Aryaman-chandra/meetnote/internal/ml"
	"github.com/Aryaman-chandra/meetnote/internal/models"
	"github.com/Aryaman-chandra/meetnote/internal/storage"
	"github.com/Aryaman-chandra/meetnote/internal/voiceprint"
)

type Event struct {
	Type string
	Data any
}

type Service struct {
	mu       sync.RWMutex
	CfgMgr   *config.Manager
	Config   config.AppConfig
	Store    *storage.Store
	Recorder *audio.Recorder
	Detector *detector.Manager

	progMu    sync.RWMutex
	progress  map[string]models.ProcessingProgress
	cancels   map[string]context.CancelFunc

	subMu       sync.Mutex
	subscribers map[chan Event]struct{}
}

func New(cfgMgr *config.Manager) (*Service, error) {
	if cfgMgr == nil {
		cfgMgr = config.NewManager("")
	}
	cfg := cfgMgr.Load()
	st, err := storage.New(cfg.DataPath())
	if err != nil {
		return nil, err
	}
	s := &Service{
		CfgMgr:      cfgMgr,
		Config:      cfg,
		Store:       st,
		Recorder:    audio.NewRecorder(cfg.Audio),
		progress:    make(map[string]models.ProcessingProgress),
		cancels:     make(map[string]context.CancelFunc),
		subscribers: make(map[chan Event]struct{}),
	}
	s.Detector = detector.NewManager(
		cfg.Detector,
		func() bool { return s.Recorder.Status().IsRecording },
		func() map[int]struct{} {
			pids := s.Recorder.ActiveCapturePIDs()
			pids[os.Getpid()] = struct{}{}
			return pids
		},
		func(title string) error {
			t := title
			_, err := s.StartRecording(models.StartRecordingRequest{Title: &t}, "detector")
			return err
		},
		func() error {
			_, err := s.StopRecording(models.StopRecordingRequest{}, "detector")
			return err
		},
		s.Emit,
	)
	return s, nil
}

func (s *Service) Close() error {
	s.Detector.StopBackground()
	return s.Store.Close()
}

// ------------------------------------------------------------------
// SSE Event Hub
// ------------------------------------------------------------------

func (s *Service) Emit(eventType string, data any) {
	ev := Event{Type: eventType, Data: data}
	s.subMu.Lock()
	for ch := range s.subscribers {
		select {
		case ch <- ev:
		default:
		}
	}
	s.subMu.Unlock()
}

func (s *Service) Subscribe() (chan Event, func()) {
	ch := make(chan Event, 64)
	s.subMu.Lock()
	s.subscribers[ch] = struct{}{}
	s.subMu.Unlock()
	// Push initial state immediately
	ch <- Event{Type: "recording_status", Data: s.Recorder.Status()}
	ch <- Event{Type: "detector_status", Data: s.Detector.Status()}
	unsub := func() {
		s.subMu.Lock()
		delete(s.subscribers, ch)
		s.subMu.Unlock()
	}
	return ch, unsub
}

// ------------------------------------------------------------------
// Config, Models & Discovery
// ------------------------------------------------------------------

func (s *Service) GetConfig() config.AppConfig {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.Config
}

func (s *Service) UpdateConfig(newCfg config.AppConfig) (config.AppConfig, error) {
	saved, err := s.CfgMgr.Save(newCfg)
	if err != nil {
		return newCfg, err
	}
	s.mu.Lock()
	oldData := s.Config.DataPath()
	s.Config = saved
	s.Recorder.UpdateConfig(saved.Audio)
	s.Detector.UpdateConfig(saved.Detector)
	if saved.DataPath() != oldData {
		if st, err := storage.New(saved.DataPath()); err == nil {
			_ = s.Store.Close()
			s.Store = st
		}
	}
	s.mu.Unlock()
	s.Emit("config_updated", saved)
	return saved, nil
}

func (s *Service) ListSTTModels() map[string]any {
	cfg := s.GetConfig()
	activeModel := cfg.STT.Model
	list := make([]map[string]any, 0, len(ml.STTModelPresets)+1)
	seen := false
	for _, p := range ml.STTModelPresets {
		if p.ID == activeModel {
			seen = true
		}
		list = append(list, map[string]any{
			"id":           p.ID,
			"label":        p.Label,
			"multilingual": p.Multilingual,
			"size":         p.Size,
			"cached":       ml.IsSTTModelCached(p.ID),
			"active":       p.ID == activeModel,
		})
	}
	if activeModel != "" && !seen {
		list = append([]map[string]any{{
			"id":           activeModel,
			"label":        activeModel + " (Custom)",
			"multilingual": !strings.HasSuffix(activeModel, ".en"),
			"size":         "custom",
			"cached":       ml.IsSTTModelCached(activeModel),
			"active":       true,
		}}, list...)
	}
	var activeLang any
	if cfg.STT.Language != "" {
		activeLang = cfg.STT.Language
	}
	return map[string]any{
		"active_provider": cfg.STT.Provider,
		"active_model":    activeModel,
		"active_language": activeLang,
		"models":          list,
	}
}

func (s *Service) SetSTTModel(req models.SetSTTModelRequest) (map[string]any, error) {
	cleanModel := strings.TrimSpace(req.Model)
	if cleanModel == "" {
		return nil, errors.New("STT model name cannot be empty")
	}
	cfg := s.GetConfig()
	prevModel := cfg.STT.Model
	if req.Provider != nil && strings.TrimSpace(*req.Provider) != "" {
		p := strings.TrimSpace(*req.Provider)
		switch p {
		case "faster-whisper", "whisper-cpp", "openai-compatible":
			cfg.STT.Provider = p
		default:
			return nil, fmt.Errorf("unknown STT provider '%s'", p)
		}
	}
	cfg.STT.Model = cleanModel
	if req.Language != nil && *req.Language != "__UNSET__" {
		norm := strings.ToLower(strings.TrimSpace(*req.Language))
		if norm == "" || norm == "auto" || norm == "none" {
			cfg.STT.Language = ""
		} else {
			cfg.STT.Language = norm
		}
	} else {
		if strings.HasSuffix(cleanModel, ".en") {
			cfg.STT.Language = "en"
		} else if strings.HasSuffix(prevModel, ".en") && cfg.STT.Language == "en" {
			cfg.STT.Language = ""
		}
	}
	if _, err := s.UpdateConfig(cfg); err != nil {
		return nil, err
	}
	return s.ListSTTModels(), nil
}

func (s *Service) Doctor() map[string]any {
	cfg := s.GetConfig()
	info := audio.Doctor(s.CfgMgr.Path, cfg.DataPath())
	info["providers"] = ml.ListProviders(cfg)
	return info
}

// ------------------------------------------------------------------
// Crash-Proof Startup Recovery & Recording
// ------------------------------------------------------------------

func (s *Service) RecoverInterruptedRecordings() []string {
	if s.Recorder.Status().IsRecording {
		return nil
	}
	recStatus := models.StatusRecording
	interrupted, err := s.Store.ListMeetings(50, &recStatus)
	if err != nil {
		return nil
	}
	var recovered []string
	cfg := s.GetConfig()

	partSort := func(paths []string) {
		sort.Slice(paths, func(i, j int) bool {
			num := func(p string) int {
				base := strings.TrimSuffix(filepath.Base(p), filepath.Ext(p))
				if idx := strings.LastIndex(base, "part"); idx >= 0 {
					if v, err := strconv.Atoi(base[idx+4:]); err == nil {
						return v
					}
				}
				return 9999
			}
			return num(paths[i]) < num(paths[j])
		})
	}

	for _, m := range interrupted {
		if _, err := os.Stat(m.Directory); err != nil {
			m.Status = models.StatusFailed
			msg := "Recording directory missing after restart"
			m.ErrorMessage = &msg
			_, _ = s.Store.SaveMeeting(m)
			continue
		}
		micParts, _ := filepath.Glob(filepath.Join(m.Directory, "mic_part*.wav"))
		sysParts, _ := filepath.Glob(filepath.Join(m.Directory, "system_part*.wav"))
		partSort(micParts)
		partSort(sysParts)

		micFinal := filepath.Join(m.Directory, "mic.wav")
		sysFinal := filepath.Join(m.Directory, "system.wav")

		var micOut, sysOut string
		if len(micParts) > 0 {
			micOut = audio.ConcatenateWAVFiles(micParts, micFinal)
		} else if st, err := os.Stat(micFinal); err == nil && st.Size() >= 44 {
			audio.RepairWAVHeader(micFinal)
			micOut = micFinal
		}
		if len(sysParts) > 0 {
			sysOut = audio.ConcatenateWAVFiles(sysParts, sysFinal)
		} else if st, err := os.Stat(sysFinal); err == nil && st.Size() >= 44 {
			audio.RepairWAVHeader(sysFinal)
			sysOut = sysFinal
		}

		if micOut == "" && sysOut == "" {
			m.Status = models.StatusFailed
			msg := "Recording was interrupted before any audio was captured"
			m.ErrorMessage = &msg
			_, _ = s.Store.SaveMeeting(m)
			continue
		}

		var mixedOut string
		if cfg.Audio.GenerateMixedOpus {
			mixedOut = audio.BuildMixedAudio(micOut, sysOut, filepath.Join(m.Directory, "mixed.opus"))
		}
		dur := max(audio.GetWAVDuration(micOut), audio.GetWAVDuration(sysOut))
		m.Audio.MicPath = strPtrNonEmpty(micOut)
		m.Audio.SystemPath = strPtrNonEmpty(sysOut)
		m.Audio.MixedPath = strPtrNonEmpty(mixedOut)
		m.DurationSeconds = math.Round(dur*100) / 100
		if m.EndedAt == nil {
			now := models.UTCNow()
			m.EndedAt = &now
		}
		m.Status = models.StatusRecorded
		m.ErrorMessage = nil
		_, _ = s.Store.SaveMeeting(m)
		recovered = append(recovered, m.ID)
		log.Printf("Recovered interrupted recording %s ('%s', %.1fs) on startup", m.ID, m.Title, dur)
	}
	return recovered
}

func (s *Service) StartRecording(req models.StartRecordingRequest, source string) (models.RecordingStatus, error) {
	micReq := req.MicDevice
	if req.SkipMic {
		none := "none"
		micReq = &none
	}
	m, err := s.Store.CreateMeeting(req.Title, micReq, req.SystemDevice, models.StatusRecording, req.Tags)
	if err != nil {
		return models.RecordingStatus{}, err
	}
	st, err := s.Recorder.Start(m.ID, m.Title, m.Directory, micReq, req.SystemDevice)
	if err != nil {
		_, _ = s.Store.DeleteMeeting(m.ID, true)
		return models.RecordingStatus{}, err
	}
	m.MicDevice = st.MicDevice
	m.SystemDevice = st.SystemDevice
	_, _ = s.Store.SaveMeeting(m)
	if source == "manual" {
		s.Detector.NotifyManualStart()
	}
	s.Emit("recording_status", st)
	s.Emit("meeting_updated", m)
	return st, nil
}

func (s *Service) StopRecording(req models.StopRecordingRequest, source string) (models.Meeting, error) {
	res, err := s.Recorder.Stop()
	if err != nil {
		return models.Meeting{}, err
	}
	m, err := s.Store.GetMeeting(res.MeetingID)
	if err != nil || m == nil {
		return models.Meeting{}, fmt.Errorf("recorded meeting vanished: %s", res.MeetingID)
	}
	ended := res.EndedAt
	m.EndedAt = &ended
	m.DurationSeconds = res.DurationSeconds
	m.Audio.MicPath = res.MicPath
	m.Audio.SystemPath = res.SystemPath
	m.Audio.MixedPath = res.MixedPath
	m.Status = models.StatusRecorded
	saved, err := s.Store.SaveMeeting(*m)
	if err != nil {
		return *m, err
	}

	if source == "manual" {
		s.Detector.NotifyManualStop()
	}
	s.Emit("recording_status", s.Recorder.Status())
	s.Emit("meeting_updated", saved)

	cfg := s.GetConfig()
	shouldProc := cfg.Processing.AutoProcessOnStop
	if req.AutoProcess != nil {
		shouldProc = *req.AutoProcess
	}
	if shouldProc {
		skipLLM := req.SkipLLM || (cfg.Processing.AutoTranscribeOnly && cfg.LLM.Provider == "none")
		_, _ = s.StartProcessingJob(saved.ID, models.ProcessRequest{SkipLLM: skipLLM})
	}
	return saved, nil
}

func (s *Service) ToggleRecording(title *string, autoProcess *bool, skipLLM, skipMic bool) (map[string]any, error) {
	if s.Recorder.Status().IsRecording {
		m, err := s.StopRecording(models.StopRecordingRequest{AutoProcess: autoProcess, SkipLLM: skipLLM}, "manual")
		if err != nil {
			return nil, err
		}
		return map[string]any{"action": "stopped", "meeting": m}, nil
	}
	st, err := s.StartRecording(models.StartRecordingRequest{Title: title, SkipMic: skipMic}, "manual")
	if err != nil {
		return nil, err
	}
	return map[string]any{"action": "started", "recording": st}, nil
}

func (s *Service) PauseRecording() (models.RecordingStatus, error) {
	st, err := s.Recorder.Pause()
	if err != nil {
		return st, err
	}
	s.Emit("recording_status", st)
	return st, nil
}

func (s *Service) ResumeRecording() (models.RecordingStatus, error) {
	st, err := s.Recorder.Resume()
	if err != nil {
		return st, err
	}
	s.Emit("recording_status", st)
	return st, nil
}

func (s *Service) TogglePause() (models.RecordingStatus, error) {
	st := s.Recorder.Status()
	if !st.IsRecording {
		return st, errors.New("no active recording to pause or resume")
	}
	if st.IsPaused {
		return s.ResumeRecording()
	}
	return s.PauseRecording()
}

// ------------------------------------------------------------------
// Bookmarks, Import, Notes, Speakers, Action Items, Decisions
// ------------------------------------------------------------------

func (s *Service) AddBookmark(meetingID *string, label string, tsSec *float64) (models.Bookmark, error) {
	rec := s.Recorder.Status()
	var mid string
	targetedActive := false
	if meetingID == nil || *meetingID == "" {
		if !rec.IsRecording || rec.MeetingID == nil {
			return models.Bookmark{}, errors.New("no active recording to bookmark")
		}
		mid = *rec.MeetingID
		targetedActive = true
		if tsSec == nil {
			v := rec.ElapsedSeconds
			tsSec = &v
		}
	} else {
		mid = *meetingID
		if rec.IsRecording && rec.MeetingID != nil && *rec.MeetingID == mid {
			targetedActive = true
			if tsSec == nil {
				v := rec.ElapsedSeconds
				tsSec = &v
			}
		}
	}

	m, err := s.Store.GetMeeting(mid)
	if err != nil {
		return models.Bookmark{}, err
	}
	if m == nil {
		return models.Bookmark{}, fmt.Errorf("%w: meeting %s", storage.ErrNotFound, mid)
	}
	ts := 0.0
	if tsSec != nil && *tsSec > 0 {
		ts = math.Round(*tsSec*100) / 100
	}
	b := make([]byte, 4)
	_, _ = rand.Read(b)
	bm := models.Bookmark{
		ID:               hex.EncodeToString(b),
		TimestampSeconds: ts,
		Label:            strings.TrimSpace(label),
		CreatedAt:        models.UTCNow(),
	}
	m.Bookmarks = append(m.Bookmarks, bm)
	sort.Slice(m.Bookmarks, func(i, j int) bool { return m.Bookmarks[i].TimestampSeconds < m.Bookmarks[j].TimestampSeconds })
	saved, err := s.Store.SaveMeeting(*m)
	if err != nil {
		return bm, err
	}
	_ = s.Store.RefreshMarkdownArtifacts(saved.ID)
	if targetedActive {
		body := bm.Label
		if body == "" {
			body = saved.Title
		}
		audio.SendNotification(fmt.Sprintf("Bookmark Added [%s]", models.FormatTimestamp(bm.TimestampSeconds)), body, s.GetConfig().Audio.Notify, "normal")
	}
	s.Emit("bookmark_added", map[string]any{"meeting_id": saved.ID, "bookmark": bm})
	s.Emit("meeting_updated", saved)
	return bm, nil
}

func (s *Service) DeleteBookmark(meetingID, bookmarkID string) (models.Meeting, error) {
	m, err := s.Store.GetMeeting(meetingID)
	if err != nil {
		return models.Meeting{}, err
	}
	if m == nil {
		return models.Meeting{}, fmt.Errorf("%w: meeting %s", storage.ErrNotFound, meetingID)
	}
	next := make([]models.Bookmark, 0, len(m.Bookmarks))
	found := false
	for _, b := range m.Bookmarks {
		if b.ID == bookmarkID {
			found = true
			continue
		}
		next = append(next, b)
	}
	if !found {
		return models.Meeting{}, fmt.Errorf("%w: bookmark %s", storage.ErrNotFound, bookmarkID)
	}
	m.Bookmarks = next
	saved, err := s.Store.SaveMeeting(*m)
	if err != nil {
		return saved, err
	}
	_ = s.Store.RefreshMarkdownArtifacts(saved.ID)
	s.Emit("meeting_updated", saved)
	return saved, nil
}

func (s *Service) ImportAudio(srcPath string, title *string, track string, tags []string) (models.Meeting, error) {
	track = strings.ToLower(strings.TrimSpace(track))
	if track == "" {
		track = "system"
	}
	if track != "system" && track != "mic" {
		return models.Meeting{}, fmt.Errorf("invalid track '%s': expected 'system' or 'mic'", track)
	}
	if _, err := os.Stat(srcPath); err != nil {
		return models.Meeting{}, err
	}
	derived := ""
	if title != nil {
		derived = strings.TrimSpace(*title)
	}
	if derived == "" {
		base := strings.TrimSuffix(filepath.Base(srcPath), filepath.Ext(srcPath))
		derived = strings.TrimSpace(strings.ReplaceAll(strings.ReplaceAll(base, "_", " "), "-", " "))
	}
	m, err := s.Store.CreateMeeting(&derived, nil, nil, models.StatusRecorded, tags)
	if err != nil {
		return models.Meeting{}, err
	}
	cfg := s.GetConfig()
	destName := "system.wav"
	if track == "mic" {
		destName = "mic.wav"
	}
	destWAV := filepath.Join(m.Directory, destName)
	if err := audio.TranscodeToWAV(srcPath, destWAV, cfg.Audio.SampleRate, cfg.Audio.Channels); err != nil {
		_, _ = s.Store.DeleteMeeting(m.ID, true)
		return models.Meeting{}, err
	}

	var micOut, sysOut string
	if track == "mic" {
		micOut = destWAV
	} else {
		sysOut = destWAV
	}
	var mixedOut string
	if cfg.Audio.GenerateMixedOpus {
		mixedOut = audio.BuildMixedAudio(micOut, sysOut, filepath.Join(m.Directory, "mixed.opus"))
	}
	dur := audio.GetWAVDuration(destWAV)
	now := models.UTCNow()
	m.EndedAt = &now
	m.DurationSeconds = math.Round(dur*100) / 100
	m.Audio.MicPath = strPtrNonEmpty(micOut)
	m.Audio.SystemPath = strPtrNonEmpty(sysOut)
	m.Audio.MixedPath = strPtrNonEmpty(mixedOut)
	saved, err := s.Store.SaveMeeting(m)
	if err != nil {
		return m, err
	}
	s.Emit("meeting_updated", saved)
	return saved, nil
}

func (s *Service) SaveNotes(meetingID string, req models.SaveNotesRequest) (models.MeetingNotes, error) {
	genBy := strings.TrimSpace(req.GeneratedBy)
	if genBy == "" {
		genBy = "mcp-agent"
	}
	var notes models.MeetingNotes
	if req.Notes != nil {
		notes = *req.Notes
		if notes.GeneratedBy == "" {
			notes.GeneratedBy = genBy
		}
		notes.GeneratedAt = models.UTCNow()
		if req.Markdown != nil && (notes.RawMarkdown == nil || *notes.RawMarkdown == "") {
			notes.RawMarkdown = req.Markdown
		}
	} else if req.Markdown != nil {
		notes = models.MeetingNotes{
			RawMarkdown: req.Markdown,
			GeneratedBy: genBy,
			GeneratedAt: models.UTCNow(),
		}
	} else {
		return models.MeetingNotes{}, errors.New("provide either structured `notes` or `markdown`")
	}

	saved, err := s.Store.SaveNotes(meetingID, notes)
	if err != nil {
		return saved, err
	}
	if m, _ := s.Store.GetMeeting(meetingID); m != nil {
		gb := saved.GeneratedBy
		m.LLMProvider = &gb
		savedM, _ := s.Store.SaveMeeting(*m)
		s.Emit("meeting_updated", savedM)
	}
	s.Emit("notes_updated", map[string]any{"meeting_id": meetingID})
	return saved, nil
}

func (s *Service) UpdateMeeting(meetingID string, req models.UpdateMeetingRequest) (models.Meeting, error) {
	m, err := s.Store.GetMeeting(meetingID)
	if err != nil {
		return models.Meeting{}, err
	}
	if m == nil {
		return models.Meeting{}, fmt.Errorf("%w: meeting %s", storage.ErrNotFound, meetingID)
	}
	if req.Title != nil && strings.TrimSpace(*req.Title) != "" {
		m.Title = strings.TrimSpace(*req.Title)
	}
	if req.Tags != nil {
		m.Tags = req.Tags
	}
	saved, err := s.Store.SaveMeeting(*m)
	if err != nil {
		return saved, err
	}
	s.Emit("meeting_updated", saved)
	return saved, nil
}

func (s *Service) RenameSpeaker(meetingID string, req models.RenameSpeakerRequest) (*models.MeetingDetail, error) {
	detail, err := s.Store.RenameSpeaker(meetingID, req.OldLabel, req.NewLabel)
	if err != nil {
		return nil, err
	}
	// Automatically enroll/update the speaker's voiceprint ONLY when labeled with a real name
	if vp, err := s.enrollVoiceprintFromDetail(detail, req.NewLabel); err == nil && vp != nil {
		log.Printf("Enrolled voiceprint for '%s' (%.1fs, %d samples, backend=%s)", vp.Name, vp.SampleSeconds, vp.SampleCount, vp.Backend)
		s.Emit("voiceprints_updated", map[string]any{"enrolled": vp})
	} else if err != nil {
		log.Printf("Skipped voiceprint enrollment for '%s': %v", req.NewLabel, err)
	}
	s.Emit("meeting_updated", detail.Meeting)
	return detail, nil
}

func (s *Service) enrollVoiceprintFromDetail(detail *models.MeetingDetail, speakerName string) (*models.Voiceprint, error) {
	cfg := s.GetConfig()
	if !cfg.Diarization.VoiceprintEnabled || detail == nil {
		return nil, nil
	}
	cleanName := strings.TrimSpace(speakerName)
	if !voiceprint.IsEnrollableSpeakerName(cleanName) {
		return nil, nil
	}
	if detail.Meeting.Audio.SystemPath == nil || *detail.Meeting.Audio.SystemPath == "" {
		return nil, nil
	}
	if _, err := os.Stat(*detail.Meeting.Audio.SystemPath); err != nil {
		return nil, nil
	}
	spans := voiceprint.CleanSpansForSpeaker(detail.Transcript, cleanName)
	if len(spans) == 0 {
		return nil, nil
	}
	samples, err := voiceprint.LoadMono16kFloat(*detail.Meeting.Audio.SystemPath)
	if err != nil {
		return nil, err
	}
	emb, activeSec, err := voiceprint.ExtractEmbeddingFromSpans(samples, spans)
	if err != nil {
		return nil, err
	}

	existing, _ := s.Store.GetVoiceprint(cleanName)
	var finalVP models.Voiceprint
	if existing != nil && existing.Backend == voiceprint.BackendAcousticV1 && len(existing.Embedding) == len(emb) {
		finalVP = models.Voiceprint{
			Name:          cleanName,
			Backend:       voiceprint.BackendAcousticV1,
			Embedding:     voiceprint.MergeEmbeddings(existing.Embedding, existing.SampleSeconds, emb, activeSec),
			SampleSeconds: math.Round((existing.SampleSeconds+activeSec)*100) / 100,
			SampleCount:   existing.SampleCount + 1,
			UpdatedAt:     models.UTCNow(),
		}
	} else {
		finalVP = models.Voiceprint{
			Name:          cleanName,
			Backend:       voiceprint.BackendAcousticV1,
			Embedding:     emb,
			SampleSeconds: activeSec,
			SampleCount:   1,
			UpdatedAt:     models.UTCNow(),
		}
	}
	saved, err := s.Store.UpsertVoiceprint(finalVP)
	if err != nil {
		return nil, err
	}
	return &saved, nil
}

func (s *Service) recognizeSystemSpeakers(sysAudioPath string, sysSegs []models.TranscriptSegment, cfg config.AppConfig) ([]models.TranscriptSegment, []voiceprint.MatchResult) {
	if !cfg.Diarization.VoiceprintEnabled || len(sysSegs) == 0 || sysAudioPath == "" {
		return sysSegs, nil
	}
	stored, err := s.Store.ListVoiceprints()
	if err != nil || len(stored) == 0 {
		return sysSegs, nil
	}
	enrolled := make([]voiceprint.StoredVoiceprint, 0, len(stored))
	for _, vp := range stored {
		enrolled = append(enrolled, voiceprint.StoredVoiceprint{
			Name:          vp.Name,
			Backend:       vp.Backend,
			Embedding:     vp.Embedding,
			SampleSeconds: vp.SampleSeconds,
			SampleCount:   vp.SampleCount,
		})
	}

	// Collect distinct unlabeled/generic speaker clusters on the remote track
	clusters := make(map[string]struct{})
	for _, seg := range sysSegs {
		if seg.Track == "mic" {
			continue
		}
		if !voiceprint.IsEnrollableSpeakerName(seg.Speaker) {
			clusters[seg.Speaker] = struct{}{}
		}
	}
	if len(clusters) == 0 {
		return sysSegs, nil
	}

	samples, err := voiceprint.LoadMono16kFloat(sysAudioPath)
	if err != nil {
		return sysSegs, nil
	}
	clusterEmbs := make(map[string][]float64)
	clusterSecs := make(map[string]float64)
	for lbl := range clusters {
		spans := voiceprint.CleanSpansForSpeaker(sysSegs, lbl)
		if len(spans) == 0 {
			continue
		}
		if emb, sec, err := voiceprint.ExtractEmbeddingFromSpans(samples, spans); err == nil {
			clusterEmbs[lbl] = emb
			clusterSecs[lbl] = sec
		}
	}
	if len(clusterEmbs) == 0 {
		return sysSegs, nil
	}

	matches := voiceprint.MatchClusters(clusterEmbs, clusterSecs, enrolled, voiceprint.BackendAcousticV1, cfg.Diarization.VoiceprintThreshold)
	if len(matches) == 0 {
		return sysSegs, nil
	}
	renameMap := make(map[string]string, len(matches))
	for _, m := range matches {
		renameMap[m.ClusterLabel] = m.MatchedName
	}
	out := append([]models.TranscriptSegment(nil), sysSegs...)
	for i := range out {
		if newName, ok := renameMap[out[i].Speaker]; ok {
			out[i].Speaker = newName
		}
	}
	return out, matches
}

func (s *Service) MatchMeetingVoiceprints(meetingID string) (*models.MeetingDetail, []voiceprint.MatchResult, error) {
	detail, err := s.Store.GetDetail(meetingID)
	if err != nil {
		return nil, nil, err
	}
	if detail == nil {
		return nil, nil, fmt.Errorf("%w: meeting %s", storage.ErrNotFound, meetingID)
	}
	if detail.Meeting.Audio.SystemPath == nil || *detail.Meeting.Audio.SystemPath == "" {
		return detail, []voiceprint.MatchResult{}, nil
	}
	_, matches := s.recognizeSystemSpeakers(*detail.Meeting.Audio.SystemPath, detail.Transcript, s.GetConfig())
	for _, m := range matches {
		updated, err := s.Store.RenameSpeaker(meetingID, m.ClusterLabel, m.MatchedName)
		if err == nil && updated != nil {
			detail = updated
		}
	}
	if len(matches) > 0 {
		s.Emit("meeting_updated", detail.Meeting)
	}
	return detail, matches, nil
}

func (s *Service) DeleteVoiceprint(name string) (bool, error) {
	ok, err := s.Store.DeleteVoiceprint(name)
	if err != nil {
		return false, err
	}
	if ok {
		s.Emit("voiceprints_updated", map[string]any{"deleted": name})
	}
	return ok, nil
}

func (s *Service) DeleteMeeting(meetingID string, deleteFiles bool) (bool, error) {
	rec := s.Recorder.Status()
	if rec.IsRecording && rec.MeetingID != nil && *rec.MeetingID == meetingID {
		return false, errors.New("cannot delete a meeting while it is actively recording")
	}
	s.cancelActiveOnly(meetingID)
	deleted, err := s.Store.DeleteMeeting(meetingID, deleteFiles)
	if err != nil {
		return false, err
	}
	if deleted {
		s.progMu.Lock()
		delete(s.progress, meetingID)
		s.progMu.Unlock()
		s.Emit("meeting_deleted", map[string]any{"meeting_id": meetingID})
	}
	return deleted, nil
}

func (s *Service) GetSpeakerStats(meetingID string) ([]models.SpeakerStats, error) {
	segs, err := s.Store.GetTranscript(meetingID)
	if err != nil {
		return nil, err
	}
	type acc struct {
		segs  int
		words int
		sec   float64
	}
	totals := make(map[string]*acc)
	var totalSec float64
	for _, seg := range segs {
		dur := max(0.0, seg.End-seg.Start)
		totalSec += dur
		a, ok := totals[seg.Speaker]
		if !ok {
			a = &acc{}
			totals[seg.Speaker] = a
		}
		a.segs++
		a.words += len(strings.Fields(seg.Text))
		a.sec += dur
	}
	out := make([]models.SpeakerStats, 0, len(totals))
	for spk, a := range totals {
		share := 0.0
		if totalSec > 0 {
			share = math.Round((a.sec/totalSec)*1000) / 10
		}
		out = append(out, models.SpeakerStats{
			Speaker:         spk,
			SegmentCount:    a.segs,
			WordCount:       a.words,
			SpeakingSeconds: math.Round(a.sec*100) / 100,
			SharePercent:    share,
		})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].SpeakingSeconds > out[j].SpeakingSeconds })
	return out, nil
}

func (s *Service) ListActionItems(owner, status string, limit int) ([]models.CrossMeetingActionItem, error) {
	if limit <= 0 {
		limit = 50
	}
	ownerNeedle := strings.ToLower(strings.TrimSpace(owner))
	statusNeedle := strings.ToLower(strings.TrimSpace(status))
	meetings, err := s.Store.ListMeetings(200, nil)
	if err != nil {
		return nil, err
	}
	items := []models.CrossMeetingActionItem{}
	for _, m := range meetings {
		notes, _ := s.Store.GetNotes(m.ID)
		if notes == nil {
			continue
		}
		for idx, act := range notes.ActionItems {
			if statusNeedle != "" && strings.ToLower(act.Status) != statusNeedle {
				continue
			}
			if ownerNeedle != "" && !strings.Contains(strings.ToLower(act.Owner), ownerNeedle) {
				continue
			}
			items = append(items, models.CrossMeetingActionItem{
				MeetingID:    m.ID,
				MeetingTitle: m.Title,
				CreatedAt:    m.CreatedAt,
				Index:        idx,
				Task:         act.Task,
				Owner:        act.Owner,
				Deadline:     act.Deadline,
				Timestamp:    act.Timestamp,
				Status:       act.Status,
			})
			if len(items) >= limit {
				return items, nil
			}
		}
	}
	return items, nil
}

func (s *Service) UpdateActionItemStatus(meetingID string, index int, status string) (models.ActionItem, error) {
	st := strings.ToLower(strings.TrimSpace(status))
	if st != "open" && st != "done" {
		return models.ActionItem{}, errors.New("status must be 'open' or 'done'")
	}
	notes, err := s.Store.GetNotes(meetingID)
	if err != nil {
		return models.ActionItem{}, err
	}
	if notes == nil || index < 0 || index >= len(notes.ActionItems) {
		return models.ActionItem{}, fmt.Errorf("%w: action item %d in meeting %s", storage.ErrNotFound, index, meetingID)
	}
	notes.ActionItems[index].Status = st
	saved, err := s.Store.SaveNotes(meetingID, *notes)
	if err != nil {
		return models.ActionItem{}, err
	}
	s.Emit("notes_updated", map[string]any{"meeting_id": meetingID})
	return saved.ActionItems[index], nil
}

func (s *Service) ListDecisions(query string, limit int) ([]models.CrossMeetingDecision, error) {
	if limit <= 0 {
		limit = 50
	}
	q := strings.ToLower(strings.TrimSpace(query))
	meetings, err := s.Store.ListMeetings(200, nil)
	if err != nil {
		return nil, err
	}
	out := []models.CrossMeetingDecision{}
	for _, m := range meetings {
		notes, _ := s.Store.GetNotes(m.ID)
		if notes == nil {
			continue
		}
		for _, dec := range notes.Decisions {
			if q != "" && !strings.Contains(strings.ToLower(dec.Decision), q) &&
				!strings.Contains(strings.ToLower(dec.Rationale), q) &&
				!strings.Contains(strings.ToLower(m.Title), q) {
				continue
			}
			out = append(out, models.CrossMeetingDecision{
				MeetingID:    m.ID,
				MeetingTitle: m.Title,
				CreatedAt:    m.CreatedAt,
				Decision:     dec.Decision,
				Timestamp:    dec.Timestamp,
				Rationale:    dec.Rationale,
				DecidedBy:    dec.DecidedBy,
			})
			if len(out) >= limit {
				return out, nil
			}
		}
	}
	return out, nil
}

func (s *Service) ExportMeeting(meetingID, fmtName string) (string, error) {
	detail, err := s.Store.GetDetail(meetingID)
	if err != nil {
		return "", err
	}
	if detail == nil {
		return "", fmt.Errorf("%w: meeting %s", storage.ErrNotFound, meetingID)
	}
	switch strings.ToLower(fmtName) {
	case "json":
		b, _ := json.MarshalIndent(detail, "", "  ")
		return string(b), nil
	case "srt":
		return storage.RenderTranscriptSRT(detail.Transcript), nil
	case "transcript_md":
		return storage.RenderTranscriptMarkdown(detail.Meeting, detail.Transcript), nil
	case "notes_md":
		if detail.Notes == nil {
			return fmt.Sprintf("# Meeting Notes: %s\n\n_No notes generated yet._\n", detail.Meeting.Title), nil
		}
		return storage.RenderNotesMarkdown(detail.Meeting, *detail.Notes), nil
	default:
		var parts []string
		if detail.Notes != nil {
			parts = append(parts, storage.RenderNotesMarkdown(detail.Meeting, *detail.Notes), "\n---\n")
		}
		parts = append(parts, storage.RenderTranscriptMarkdown(detail.Meeting, detail.Transcript))
		return strings.Join(parts, "\n"), nil
	}
}

func (s *Service) GetAudioPath(meetingID, track string) (string, error) {
	m, err := s.Store.GetMeeting(meetingID)
	if err != nil {
		return "", err
	}
	if m == nil {
		return "", fmt.Errorf("%w: meeting %s", storage.ErrNotFound, meetingID)
	}
	var p *string
	switch track {
	case "mixed":
		p = m.Audio.MixedPath
	case "mic":
		p = m.Audio.MicPath
	case "system":
		p = m.Audio.SystemPath
	default:
		return "", fmt.Errorf("unknown audio track '%s'", track)
	}
	if p != nil && *p != "" {
		if _, err := os.Stat(*p); err == nil {
			return *p, nil
		}
	}
	if track == "mixed" {
		for _, fb := range []*string{m.Audio.SystemPath, m.Audio.MicPath} {
			if fb != nil && *fb != "" {
				if _, err := os.Stat(*fb); err == nil {
					return *fb, nil
				}
			}
		}
	}
	return "", fmt.Errorf("%w: audio track %s not available", storage.ErrNotFound, track)
}

// ------------------------------------------------------------------
// Processing Pipeline + Instant Context Cancellation
// ------------------------------------------------------------------

func (s *Service) emitProgress(p models.ProcessingProgress) {
	s.progMu.Lock()
	s.progress[p.MeetingID] = p
	s.progMu.Unlock()
	s.Emit("processing_progress", p)
}

func (s *Service) GetProgress(meetingID string) *models.ProcessingProgress {
	s.progMu.RLock()
	defer s.progMu.RUnlock()
	if p, ok := s.progress[meetingID]; ok {
		return &p
	}
	return nil
}

func (s *Service) cancelActiveOnly(meetingID string) bool {
	s.progMu.Lock()
	cancel, ok := s.cancels[meetingID]
	s.progMu.Unlock()
	if ok && cancel != nil {
		cancel()
		return true
	}
	return false
}

func (s *Service) CancelProcessing(meetingID string) (models.ProcessingProgress, error) {
	m, err := s.Store.GetMeeting(meetingID)
	if err != nil {
		return models.ProcessingProgress{}, err
	}
	if m == nil {
		return models.ProcessingProgress{}, fmt.Errorf("%w: meeting %s", storage.ErrNotFound, meetingID)
	}
	wasRunning := s.cancelActiveOnly(meetingID) || m.Status == models.StatusProcessing

	if m.Status == models.StatusProcessing {
		notes, _ := s.Store.GetNotes(meetingID)
		segs, _ := s.Store.GetTranscript(meetingID)
		switch {
		case notes != nil:
			m.Status = models.StatusCompleted
		case len(segs) > 0:
			m.Status = models.StatusTranscribed
		default:
			m.Status = models.StatusRecorded
		}
		m.ErrorMessage = nil
		saved, _ := s.Store.SaveMeeting(*m)
		s.Emit("meeting_updated", saved)
	}

	msg := "No active processing job"
	if wasRunning {
		msg = "Processing cancelled"
	}
	prog := models.ProcessingProgress{
		MeetingID: meetingID,
		Stage:     "cancelled",
		Progress:  0.0,
		Message:   msg,
	}
	s.emitProgress(prog)
	return prog, nil
}

func (s *Service) StartProcessingJob(meetingID string, req models.ProcessRequest) (models.ProcessingProgress, error) {
	s.progMu.Lock()
	if _, active := s.cancels[meetingID]; active {
		p := s.progress[meetingID]
		s.progMu.Unlock()
		return p, nil
	}
	s.progMu.Unlock()

	m, err := s.Store.GetMeeting(meetingID)
	if err != nil {
		return models.ProcessingProgress{}, err
	}
	if m == nil {
		return models.ProcessingProgress{}, fmt.Errorf("%w: meeting %s", storage.ErrNotFound, meetingID)
	}

	initial := models.ProcessingProgress{
		MeetingID: meetingID,
		Stage:     "queued",
		Progress:  0.0,
		Message:   "Queued for processing...",
	}
	s.emitProgress(initial)

	go func() {
		if _, err := s.ProcessMeeting(context.Background(), meetingID, req); err != nil && !errors.Is(err, context.Canceled) {
			log.Printf("Background processing error for %s: %v", meetingID, err)
		}
	}()
	return initial, nil
}

func (s *Service) ProcessMeeting(parentCtx context.Context, meetingID string, req models.ProcessRequest) (*models.MeetingDetail, error) {
	m, err := s.Store.GetMeeting(meetingID)
	if err != nil {
		return nil, err
	}
	if m == nil {
		return nil, fmt.Errorf("%w: meeting %s", storage.ErrNotFound, meetingID)
	}

	ctx, cancel := context.WithCancel(parentCtx)
	s.progMu.Lock()
	s.cancels[meetingID] = cancel
	s.progMu.Unlock()
	defer func() {
		cancel()
		s.progMu.Lock()
		delete(s.cancels, meetingID)
		s.progMu.Unlock()
	}()

	cfg := s.GetConfig()
	sttName := cfg.STT.Provider
	if req.STTProvider != nil && *req.STTProvider != "" {
		sttName = *req.STTProvider
	}
	diarName := cfg.Diarization.Provider
	if req.DiarizationProvider != nil && *req.DiarizationProvider != "" {
		diarName = *req.DiarizationProvider
	}
	llmName := cfg.LLM.Provider
	if req.SkipLLM {
		llmName = "none"
	} else if req.LLMProvider != nil && *req.LLMProvider != "" {
		llmName = *req.LLMProvider
	}

	emit := func(stage string, p float64, msg string, errMsg *string) {
		if p < 0 {
			p = 0
		}
		if p > 1 {
			p = 1
		}
		s.emitProgress(models.ProcessingProgress{
			MeetingID: meetingID, Stage: stage, Progress: math.Round(p*1000) / 1000, Message: msg, Error: errMsg,
		})
	}

	m.Status = models.StatusProcessing
	m.ErrorMessage = nil
	_, _ = s.Store.SaveMeeting(*m)
	emit("queued", 0.02, "Starting processing pipeline...", nil)

	handleErr := func(err error) (*models.MeetingDetail, error) {
		if errors.Is(err, context.Canceled) || ctx.Err() != nil {
			latest, _ := s.Store.GetMeeting(meetingID)
			if latest != nil {
				notes, _ := s.Store.GetNotes(meetingID)
				segs, _ := s.Store.GetTranscript(meetingID)
				switch {
				case notes != nil:
					latest.Status = models.StatusCompleted
				case len(segs) > 0:
					latest.Status = models.StatusTranscribed
				default:
					latest.Status = models.StatusRecorded
				}
				latest.ErrorMessage = nil
				saved, _ := s.Store.SaveMeeting(*latest)
				s.Emit("meeting_updated", saved)
			}
			emit("cancelled", 0.0, "Processing cancelled", nil)
			return nil, context.Canceled
		}
		errStr := err.Error()
		latest, _ := s.Store.GetMeeting(meetingID)
		if latest != nil {
			latest.Status = models.StatusFailed
			latest.ErrorMessage = &errStr
			saved, _ := s.Store.SaveMeeting(*latest)
			s.Emit("meeting_updated", saved)
		}
		emit("failed", 1.0, "Processing failed: "+errStr, &errStr)
		audio.SendNotification("Processing Failed", fmt.Sprintf("%s: %s", m.Title, errStr), cfg.Audio.Notify, "critical")
		return nil, err
	}

	var segments []models.TranscriptSegment
	if req.SkipSTT {
		segments, _ = s.Store.GetTranscript(meetingID)
		if len(segments) == 0 {
			return handleErr(errors.New("skip_stt=true but no existing transcript found"))
		}
		emit("merging", 0.65, fmt.Sprintf("Loaded %d existing transcript segments", len(segments)), nil)
	} else {
		var micSegs, sysSegs []models.TranscriptSegment
		if !req.SkipMic && m.Audio.MicPath != nil && *m.Audio.MicPath != "" {
			if st, err := os.Stat(*m.Audio.MicPath); err == nil && st.Size() > 100 {
				if ctx.Err() != nil {
					return handleErr(context.Canceled)
				}
				audio.RepairWAVHeader(*m.Audio.MicPath)
				emit("transcribing_mic", 0.08, fmt.Sprintf("Transcribing microphone (%s)...", sttName), nil)
				micSegs, err = ml.Transcribe(ctx, *m.Audio.MicPath, "mic", cfg.Audio.UserSpeakerLabel, cfg,
					req.STTProvider, req.STTModel, req.Language,
					func(p float64, msg string) { emit("transcribing_mic", 0.08+p*0.27, msg, nil) })
				if err != nil {
					return handleErr(err)
				}
			}
		}
		if m.Audio.SystemPath != nil && *m.Audio.SystemPath != "" {
			if st, err := os.Stat(*m.Audio.SystemPath); err == nil && st.Size() > 100 {
				if ctx.Err() != nil {
					return handleErr(context.Canceled)
				}
				audio.RepairWAVHeader(*m.Audio.SystemPath)
				baseP, spanP := 0.36, 0.27
				sysLabel := fmt.Sprintf("Transcribing system audio (%s)...", sttName)
				if req.SkipMic {
					baseP, spanP = 0.08, 0.55
					sysLabel = fmt.Sprintf("Transcribing speaker audio only — mic off (%s)...", sttName)
				}
				emit("transcribing_system", baseP, sysLabel, nil)
				sysSegs, err = ml.Transcribe(ctx, *m.Audio.SystemPath, "system", cfg.Audio.RemoteSpeakerLabel, cfg,
					req.STTProvider, req.STTModel, req.Language,
					func(p float64, msg string) { emit("transcribing_system", baseP+p*spanP, msg, nil) })
				if err != nil {
					return handleErr(err)
				}
				if ctx.Err() != nil {
					return handleErr(context.Canceled)
				}
				if len(sysSegs) > 0 && diarName != "none" && diarName != "" {
					emit("diarizing", 0.65, fmt.Sprintf("Separating remote speakers (%s)...", diarName), nil)
					sysSegs = ml.Diarize(ctx, *m.Audio.SystemPath, sysSegs, cfg, req.DiarizationProvider)
				}
				if len(sysSegs) > 0 && cfg.Diarization.VoiceprintEnabled {
					emit("diarizing", 0.69, "Matching speakers against saved voiceprints...", nil)
					var matches []voiceprint.MatchResult
					sysSegs, matches = s.recognizeSystemSpeakers(*m.Audio.SystemPath, sysSegs, cfg)
					if len(matches) > 0 {
						var labels []string
						for _, mt := range matches {
							m.SpeakerMap[mt.ClusterLabel] = mt.MatchedName
							labels = append(labels, fmt.Sprintf("%s (%.0f%%)", mt.MatchedName, mt.Similarity*100))
						}
						log.Printf("Voiceprint auto-matched in %s: %s", meetingID, strings.Join(labels, ", "))
						emit("diarizing", 0.70, "Recognized voices: "+strings.Join(labels, ", "), nil)
					}
				}
			}
		}
		if ctx.Err() != nil {
			return handleErr(context.Canceled)
		}
		if req.SkipMic {
			emit("merging", 0.72, "Finalizing speaker-only transcript (mic excluded)...", nil)
		} else {
			emit("merging", 0.72, "Merging mic and system tracks chronologically...", nil)
		}
		segments = storage.MergeAndDeduplicateTracks(micSegs, sysSegs, !req.SkipMic && cfg.Audio.BleedDedup)
		if len(m.SpeakerMap) > 0 {
			for i := range segments {
				if mapped, ok := m.SpeakerMap[segments[i].Speaker]; ok {
					segments[i].Speaker = mapped
				}
			}
		}
		m.STTProvider = &sttName
		m.DiarizationProvider = &diarName
		if cfg.Audio.ArchiveWAVAfterTranscription {
			if m.Audio.MicPath != nil {
				if op := audio.ArchiveWAVToOpus(*m.Audio.MicPath); op != "" {
					m.Audio.MicPath = &op
				}
			}
			if m.Audio.SystemPath != nil {
				if op := audio.ArchiveWAVToOpus(*m.Audio.SystemPath); op != "" {
					m.Audio.SystemPath = &op
				}
			}
		}
		_, _ = s.Store.SaveMeeting(*m)
		segments, err = s.Store.SaveTranscript(meetingID, segments)
		if err != nil {
			return handleErr(err)
		}
	}

	if ctx.Err() != nil {
		return handleErr(context.Canceled)
	}
	existingNotes, _ := s.Store.GetNotes(meetingID)
	if llmName != "none" && llmName != "" {
		emit("extracting_notes", 0.78, fmt.Sprintf("Extracting timestamped breakdown & decisions (%s)...", llmName), nil)
		latestM, _ := s.Store.GetMeeting(meetingID)
		var bms []models.Bookmark
		if latestM != nil {
			bms = latestM.Bookmarks
		}
		notes, err := ml.ExtractNotes(ctx, m.Title, segments, bms, cfg, &llmName, req.LLMModel, req.ExtraInstructions)
		if err != nil {
			return handleErr(err)
		}
		if notes != nil {
			m.LLMProvider = &llmName
			_, _ = s.Store.SaveMeeting(*m)
			_, _ = s.Store.SaveNotes(meetingID, *notes)
			emit("completed", 1.0, "Transcript and structured notes ready!", nil)
			audio.SendNotification("Meeting Notes Ready", fmt.Sprintf("%s: %d decisions, %d actions", m.Title, len(notes.Decisions), len(notes.ActionItems)), cfg.Audio.Notify, "normal")
		}
	} else {
		latestM, _ := s.Store.GetMeeting(meetingID)
		if latestM != nil {
			if existingNotes != nil {
				latestM.Status = models.StatusCompleted
			} else {
				latestM.Status = models.StatusTranscribed
			}
			_, _ = s.Store.SaveMeeting(*latestM)
		}
		emit("completed", 1.0, fmt.Sprintf("Transcript ready (%d segments). Ready for MCP agent or LLM!", len(segments)), nil)
		audio.SendNotification("Transcript Ready", fmt.Sprintf("%s: %d timestamped segments ready", m.Title, len(segments)), cfg.Audio.Notify, "normal")
	}

	detail, err := s.Store.GetDetail(meetingID)
	if err != nil || detail == nil {
		return nil, fmt.Errorf("failed to load processed meeting: %v", err)
	}
	s.Emit("meeting_updated", detail.Meeting)
	return detail, nil
}

func strPtrNonEmpty(s string) *string {
	if s == "" {
		return nil
	}
	v := s
	return &v
}
