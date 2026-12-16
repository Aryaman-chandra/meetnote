// Package storage provides pure-Go SQLite + FTS5 indexing and human-readable
// per-meeting folders, 100% schema-compatible with existing MeetNote meetnote.db files.
package storage

import (
	"crypto/rand"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	_ "modernc.org/sqlite"

	"github.com/Aryaman-chandra/meetnote/internal/models"
)

var ErrNotFound = errors.New("not found")

type Store struct {
	DataDir     string
	MeetingsDir string
	DBPath      string
	db          *sql.DB
}

func New(dataDir string) (*Store, error) {
	meetingsDir := filepath.Join(dataDir, "meetings")
	if err := os.MkdirAll(meetingsDir, 0o755); err != nil {
		return nil, err
	}
	dbPath := filepath.Join(dataDir, "meetnote.db")
	dsn := fmt.Sprintf("file:%s?_pragma=journal_mode(WAL)&_pragma=foreign_keys(ON)&_pragma=busy_timeout(5000)", dbPath)
	db, err := sql.Open("sqlite", dsn)
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(4)

	s := &Store{
		DataDir:     dataDir,
		MeetingsDir: meetingsDir,
		DBPath:      dbPath,
		db:          db,
	}
	if err := s.initDB(); err != nil {
		_ = db.Close()
		return nil, err
	}
	return s, nil
}

func (s *Store) Close() error {
	if s.db != nil {
		return s.db.Close()
	}
	return nil
}

func (s *Store) initDB() error {
	_, err := s.db.Exec(`
		CREATE TABLE IF NOT EXISTS meetings (
			id TEXT PRIMARY KEY,
			title TEXT NOT NULL,
			created_at TEXT NOT NULL,
			ended_at TEXT,
			duration_seconds REAL NOT NULL DEFAULT 0.0,
			status TEXT NOT NULL,
			directory TEXT NOT NULL,
			metadata_json TEXT NOT NULL
		);

		CREATE VIRTUAL TABLE IF NOT EXISTS search_index USING fts5(
			meeting_id UNINDEXED,
			match_type UNINDEXED,
			timestamp UNINDEXED,
			speaker UNINDEXED,
			content
		);

		CREATE TABLE IF NOT EXISTS voiceprints (
			name TEXT PRIMARY KEY COLLATE NOCASE,
			backend TEXT NOT NULL,
			embedding_json TEXT NOT NULL,
			sample_seconds REAL NOT NULL DEFAULT 0.0,
			sample_count INTEGER NOT NULL DEFAULT 1,
			updated_at TEXT NOT NULL
		);
	`)
	return err
}

func randomHexID(nBytes int) string {
	b := make([]byte, nBytes)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

func strPtr(s string) *string { return &s }

func (s *Store) CreateMeeting(title *string, micDev, sysDev *string, status models.MeetingStatus, tags []string) (models.Meeting, error) {
	now := models.UTCNow()
	id := randomHexID(5) // 10 hex chars, identical to Python uuid4().hex[:10]
	localStamp := now.Local().Format("2006-01-02_15-04-05")
	finalTitle := ""
	if title != nil {
		finalTitle = strings.TrimSpace(*title)
	}
	if finalTitle == "" {
		finalTitle = fmt.Sprintf("Meeting %s", now.Local().Format("2006-01-02 15:04"))
	}
	folderName := fmt.Sprintf("%s_%s_%s", localStamp, Slugify(finalTitle, 40), id)
	meetingDir := filepath.Join(s.MeetingsDir, folderName)
	if err := os.MkdirAll(meetingDir, 0o755); err != nil {
		return models.Meeting{}, err
	}
	if tags == nil {
		tags = []string{}
	}
	m := models.Meeting{
		ID:        id,
		Title:     finalTitle,
		CreatedAt: now,
		Status:    status,
		Directory: meetingDir,
		Audio: models.AudioFiles{
			MicPath:    strPtr(filepath.Join(meetingDir, "mic.wav")),
			SystemPath: strPtr(filepath.Join(meetingDir, "system.wav")),
			MixedPath:  strPtr(filepath.Join(meetingDir, "mixed.opus")),
		},
		MicDevice:    micDev,
		SystemDevice: sysDev,
		SpeakerMap:   map[string]string{},
		Tags:         tags,
		Bookmarks:    []models.Bookmark{},
	}
	return s.SaveMeeting(m)
}

func (s *Store) SaveMeeting(m models.Meeting) (models.Meeting, error) {
	if m.SpeakerMap == nil {
		m.SpeakerMap = map[string]string{}
	}
	if m.Tags == nil {
		m.Tags = []string{}
	}
	if m.Bookmarks == nil {
		m.Bookmarks = []models.Bookmark{}
	}
	if err := os.MkdirAll(m.Directory, 0o755); err != nil {
		return m, err
	}
	metaBytes, err := json.MarshalIndent(m, "", "  ")
	if err != nil {
		return m, err
	}
	if err := os.WriteFile(filepath.Join(m.Directory, "meeting.json"), metaBytes, 0o644); err != nil {
		return m, err
	}

	var endedStr any
	if m.EndedAt != nil {
		endedStr = m.EndedAt.UTC().Format(time.RFC3339Nano)
	}

	tx, err := s.db.Begin()
	if err != nil {
		return m, err
	}
	defer func() { _ = tx.Rollback() }()

	_, err = tx.Exec(`
		INSERT INTO meetings (id, title, created_at, ended_at, duration_seconds, status, directory, metadata_json)
		VALUES (?, ?, ?, ?, ?, ?, ?, ?)
		ON CONFLICT(id) DO UPDATE SET
			title=excluded.title,
			ended_at=excluded.ended_at,
			duration_seconds=excluded.duration_seconds,
			status=excluded.status,
			directory=excluded.directory,
			metadata_json=excluded.metadata_json
	`, m.ID, m.Title, m.CreatedAt.UTC().Format(time.RFC3339Nano), endedStr,
		m.DurationSeconds, string(m.Status), m.Directory, string(metaBytes))
	if err != nil {
		return m, err
	}

	_, _ = tx.Exec(`DELETE FROM search_index WHERE meeting_id = ? AND match_type IN ('title', 'bookmark')`, m.ID)
	_, _ = tx.Exec(`INSERT INTO search_index (meeting_id, match_type, timestamp, speaker, content) VALUES (?, 'title', '', '', ?)`, m.ID, m.Title)
	for _, bm := range m.Bookmarks {
		if strings.TrimSpace(bm.Label) != "" {
			_, _ = tx.Exec(`INSERT INTO search_index (meeting_id, match_type, timestamp, speaker, content) VALUES (?, 'bookmark', ?, '', ?)`,
				m.ID, models.FormatTimestamp(bm.TimestampSeconds), bm.Label)
		}
	}

	if err := tx.Commit(); err != nil {
		return m, err
	}
	return m, nil
}

func decodeMeeting(metaJSON string) (models.Meeting, error) {
	var m models.Meeting
	if err := json.Unmarshal([]byte(metaJSON), &m); err != nil {
		return m, err
	}
	if m.SpeakerMap == nil {
		m.SpeakerMap = map[string]string{}
	}
	if m.Tags == nil {
		m.Tags = []string{}
	}
	if m.Bookmarks == nil {
		m.Bookmarks = []models.Bookmark{}
	}
	return m, nil
}

func (s *Store) GetMeeting(id string) (*models.Meeting, error) {
	var meta string
	err := s.db.QueryRow(`SELECT metadata_json FROM meetings WHERE id = ?`, id).Scan(&meta)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	m, err := decodeMeeting(meta)
	if err != nil {
		return nil, err
	}
	return &m, nil
}

func (s *Store) ListMeetings(limit int, status *models.MeetingStatus) ([]models.Meeting, error) {
	if limit <= 0 {
		limit = 50
	}
	var rows *sql.Rows
	var err error
	if status != nil && *status != "" {
		rows, err = s.db.Query(`SELECT metadata_json FROM meetings WHERE status = ? ORDER BY created_at DESC LIMIT ?`, string(*status), limit)
	} else {
		rows, err = s.db.Query(`SELECT metadata_json FROM meetings ORDER BY created_at DESC LIMIT ?`, limit)
	}
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	out := []models.Meeting{}
	for rows.Next() {
		var meta string
		if err := rows.Scan(&meta); err != nil {
			return nil, err
		}
		if m, err := decodeMeeting(meta); err == nil {
			out = append(out, m)
		}
	}
	return out, nil
}

func (s *Store) DeleteMeeting(id string, deleteFiles bool) (bool, error) {
	m, err := s.GetMeeting(id)
	if err != nil || m == nil {
		return false, err
	}
	tx, err := s.db.Begin()
	if err != nil {
		return false, err
	}
	defer func() { _ = tx.Rollback() }()
	_, _ = tx.Exec(`DELETE FROM search_index WHERE meeting_id = ?`, id)
	_, err = tx.Exec(`DELETE FROM meetings WHERE id = ?`, id)
	if err != nil {
		return false, err
	}
	if err := tx.Commit(); err != nil {
		return false, err
	}
	if deleteFiles && m.Directory != "" {
		_ = os.RemoveAll(m.Directory)
	}
	return true, nil
}

func (s *Store) SaveTranscript(meetingID string, segments []models.TranscriptSegment) ([]models.TranscriptSegment, error) {
	m, err := s.GetMeeting(meetingID)
	if err != nil {
		return nil, err
	}
	if m == nil {
		return nil, fmt.Errorf("%w: meeting %s", ErrNotFound, meetingID)
	}
	if segments == nil {
		segments = []models.TranscriptSegment{}
	}
	for i := range segments {
		if segments[i].Words == nil {
			segments[i].Words = []models.WordTimestamp{}
		}
	}

	raw, err := json.MarshalIndent(segments, "", "  ")
	if err != nil {
		return nil, err
	}
	if err := os.WriteFile(filepath.Join(m.Directory, "transcript.json"), raw, 0o644); err != nil {
		return nil, err
	}
	md := RenderTranscriptMarkdown(*m, segments)
	if err := os.WriteFile(filepath.Join(m.Directory, "transcript.md"), []byte(md), 0o644); err != nil {
		return nil, err
	}

	m.SegmentCount = len(segments)
	if m.Status == models.StatusRecorded || m.Status == models.StatusProcessing {
		m.Status = models.StatusTranscribed
	}
	if _, err := s.SaveMeeting(*m); err != nil {
		return nil, err
	}

	tx, err := s.db.Begin()
	if err == nil {
		_, _ = tx.Exec(`DELETE FROM search_index WHERE meeting_id = ? AND match_type = 'transcript'`, meetingID)
		stmt, prepErr := tx.Prepare(`INSERT INTO search_index (meeting_id, match_type, timestamp, speaker, content) VALUES (?, 'transcript', ?, ?, ?)`)
		if prepErr == nil {
			for _, seg := range segments {
				_, _ = stmt.Exec(meetingID, models.FormatTimestamp(seg.Start), seg.Speaker, seg.Text)
			}
			_ = stmt.Close()
		}
		_ = tx.Commit()
	}
	return segments, nil
}

func (s *Store) GetTranscript(meetingID string) ([]models.TranscriptSegment, error) {
	m, err := s.GetMeeting(meetingID)
	if err != nil || m == nil {
		return []models.TranscriptSegment{}, err
	}
	raw, err := os.ReadFile(filepath.Join(m.Directory, "transcript.json"))
	if os.IsNotExist(err) {
		return []models.TranscriptSegment{}, nil
	}
	if err != nil {
		return nil, err
	}
	var segs []models.TranscriptSegment
	if err := json.Unmarshal(raw, &segs); err != nil {
		return []models.TranscriptSegment{}, nil
	}
	for i := range segs {
		if segs[i].Words == nil {
			segs[i].Words = []models.WordTimestamp{}
		}
	}
	return segs, nil
}

func (s *Store) SaveNotes(meetingID string, notes models.MeetingNotes) (models.MeetingNotes, error) {
	m, err := s.GetMeeting(meetingID)
	if err != nil {
		return notes, err
	}
	if m == nil {
		return notes, fmt.Errorf("%w: meeting %s", ErrNotFound, meetingID)
	}
	if notes.Topics == nil {
		notes.Topics = []models.TopicBreakdown{}
	}
	if notes.Decisions == nil {
		notes.Decisions = []models.DecisionItem{}
	}
	if notes.ActionItems == nil {
		notes.ActionItems = []models.ActionItem{}
	}
	if notes.OpenQuestions == nil {
		notes.OpenQuestions = []models.OpenQuestion{}
	}
	if notes.GeneratedAt.IsZero() {
		notes.GeneratedAt = models.UTCNow()
	}

	raw, err := json.MarshalIndent(notes, "", "  ")
	if err != nil {
		return notes, err
	}
	if err := os.WriteFile(filepath.Join(m.Directory, "notes.json"), raw, 0o644); err != nil {
		return notes, err
	}
	md := RenderNotesMarkdown(*m, notes)
	if err := os.WriteFile(filepath.Join(m.Directory, "notes.md"), []byte(md), 0o644); err != nil {
		return notes, err
	}

	m.DecisionCount = len(notes.Decisions)
	m.ActionItemCount = len(notes.ActionItems)
	m.Status = models.StatusCompleted
	if _, err := s.SaveMeeting(*m); err != nil {
		return notes, err
	}

	tx, err := s.db.Begin()
	if err == nil {
		_, _ = tx.Exec(`DELETE FROM search_index WHERE meeting_id = ? AND match_type = 'notes'`, meetingID)
		_, _ = tx.Exec(`INSERT INTO search_index (meeting_id, match_type, timestamp, speaker, content) VALUES (?, 'notes', '', '', ?)`, meetingID, md)
		_ = tx.Commit()
	}
	return notes, nil
}

func (s *Store) GetNotes(meetingID string) (*models.MeetingNotes, error) {
	m, err := s.GetMeeting(meetingID)
	if err != nil || m == nil {
		return nil, err
	}
	raw, err := os.ReadFile(filepath.Join(m.Directory, "notes.json"))
	if os.IsNotExist(err) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var notes models.MeetingNotes
	if err := json.Unmarshal(raw, &notes); err != nil {
		return nil, nil
	}
	if notes.Topics == nil {
		notes.Topics = []models.TopicBreakdown{}
	}
	if notes.Decisions == nil {
		notes.Decisions = []models.DecisionItem{}
	}
	if notes.ActionItems == nil {
		notes.ActionItems = []models.ActionItem{}
	}
	if notes.OpenQuestions == nil {
		notes.OpenQuestions = []models.OpenQuestion{}
	}
	return &notes, nil
}

func (s *Store) GetDetail(meetingID string) (*models.MeetingDetail, error) {
	m, err := s.GetMeeting(meetingID)
	if err != nil || m == nil {
		return nil, err
	}
	segs, _ := s.GetTranscript(meetingID)
	notes, _ := s.GetNotes(meetingID)
	return &models.MeetingDetail{
		Meeting:    *m,
		Transcript: segs,
		Notes:      notes,
	}, nil
}

func (s *Store) RefreshMarkdownArtifacts(meetingID string) error {
	m, err := s.GetMeeting(meetingID)
	if err != nil || m == nil {
		return err
	}
	segs, _ := s.GetTranscript(meetingID)
	if len(segs) > 0 {
		_ = os.WriteFile(filepath.Join(m.Directory, "transcript.md"), []byte(RenderTranscriptMarkdown(*m, segs)), 0o644)
	}
	notes, _ := s.GetNotes(meetingID)
	if notes != nil {
		_ = os.WriteFile(filepath.Join(m.Directory, "notes.md"), []byte(RenderNotesMarkdown(*m, *notes)), 0o644)
	}
	return nil
}

func (s *Store) RenameSpeaker(meetingID, oldLabel, newLabel string) (*models.MeetingDetail, error) {
	m, err := s.GetMeeting(meetingID)
	if err != nil {
		return nil, err
	}
	if m == nil {
		return nil, fmt.Errorf("%w: meeting %s", ErrNotFound, meetingID)
	}
	m.SpeakerMap[oldLabel] = newLabel
	if _, err := s.SaveMeeting(*m); err != nil {
		return nil, err
	}

	segs, _ := s.GetTranscript(meetingID)
	if len(segs) > 0 {
		for i := range segs {
			if segs[i].Speaker == oldLabel {
				segs[i].Speaker = newLabel
			}
		}
		_, _ = s.SaveTranscript(meetingID, segs)
	}

	notes, _ := s.GetNotes(meetingID)
	if notes != nil {
		changed := false
		for i := range notes.ActionItems {
			if notes.ActionItems[i].Owner == oldLabel {
				notes.ActionItems[i].Owner = newLabel
				changed = true
			}
		}
		for i := range notes.Decisions {
			for j, who := range notes.Decisions[i].DecidedBy {
				if who == oldLabel {
					notes.Decisions[i].DecidedBy[j] = newLabel
					changed = true
				}
			}
		}
		for i := range notes.Topics {
			for j, spk := range notes.Topics[i].Speakers {
				if spk == oldLabel {
					notes.Topics[i].Speakers[j] = newLabel
					changed = true
				}
			}
		}
		if changed {
			_, _ = s.SaveNotes(meetingID, *notes)
		}
	}
	return s.GetDetail(meetingID)
}

func (s *Store) Search(query string, limit int) ([]models.SearchResult, error) {
	q := strings.TrimSpace(query)
	if q == "" {
		return []models.SearchResult{}, nil
	}
	if limit <= 0 {
		limit = 30
	}
	escaped := `"` + strings.ReplaceAll(q, `"`, `""`) + `"`

	rows, err := s.db.Query(`
		SELECT
			si.meeting_id,
			m.title,
			m.created_at,
			si.match_type,
			si.timestamp,
			si.speaker,
			snippet(search_index, 4, '', '', '...', 24)
		FROM search_index si
		JOIN meetings m ON m.id = si.meeting_id
		WHERE search_index MATCH ?
		ORDER BY rank
		LIMIT ?
	`, escaped, limit)
	if err != nil {
		// Fallback to LIKE if FTS syntax rejects input
		rows, err = s.db.Query(`
			SELECT
				si.meeting_id,
				m.title,
				m.created_at,
				si.match_type,
				si.timestamp,
				si.speaker,
				substr(si.content, 1, 180)
			FROM search_index si
			JOIN meetings m ON m.id = si.meeting_id
			WHERE si.content LIKE ?
			LIMIT ?
		`, "%"+q+"%", limit)
		if err != nil {
			return []models.SearchResult{}, err
		}
	}
	defer rows.Close()

	results := []models.SearchResult{}
	for rows.Next() {
		var mid, title, createdStr, mtype, ts, spk, snip string
		if err := rows.Scan(&mid, &title, &createdStr, &mtype, &ts, &spk, &snip); err != nil {
			continue
		}
		ct, _ := time.Parse(time.RFC3339Nano, createdStr)
		if ct.IsZero() {
			ct, _ = time.Parse(time.RFC3339, createdStr)
		}
		var tsPtr, spkPtr *string
		if ts != "" {
			tsCopy := ts
			tsPtr = &tsCopy
		}
		if spk != "" {
			spkCopy := spk
			spkPtr = &spkCopy
		}
		results = append(results, models.SearchResult{
			MeetingID:    mid,
			MeetingTitle: title,
			CreatedAt:    ct,
			MatchType:    mtype,
			Snippet:      snip,
			Timestamp:    tsPtr,
			Speaker:      spkPtr,
		})
	}
	return results, nil
}

// ------------------------------------------------------------------
// Cross-Meeting Speaker Voiceprints
// ------------------------------------------------------------------

func (s *Store) ListVoiceprints() ([]models.Voiceprint, error) {
	rows, err := s.db.Query(`
		SELECT name, backend, embedding_json, sample_seconds, sample_count, updated_at
		FROM voiceprints
		ORDER BY updated_at DESC
	`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	out := []models.Voiceprint{}
	for rows.Next() {
		var vp models.Voiceprint
		var embJSON, updStr string
		if err := rows.Scan(&vp.Name, &vp.Backend, &embJSON, &vp.SampleSeconds, &vp.SampleCount, &updStr); err != nil {
			continue
		}
		_ = json.Unmarshal([]byte(embJSON), &vp.Embedding)
		if t, err := time.Parse(time.RFC3339Nano, updStr); err == nil {
			vp.UpdatedAt = t
		} else if t, err := time.Parse(time.RFC3339, updStr); err == nil {
			vp.UpdatedAt = t
		}
		out = append(out, vp)
	}
	return out, nil
}

func (s *Store) GetVoiceprint(name string) (*models.Voiceprint, error) {
	clean := strings.TrimSpace(name)
	if clean == "" {
		return nil, nil
	}
	var vp models.Voiceprint
	var embJSON, updStr string
	err := s.db.QueryRow(`
		SELECT name, backend, embedding_json, sample_seconds, sample_count, updated_at
		FROM voiceprints
		WHERE name = ? COLLATE NOCASE
	`, clean).Scan(&vp.Name, &vp.Backend, &embJSON, &vp.SampleSeconds, &vp.SampleCount, &updStr)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	_ = json.Unmarshal([]byte(embJSON), &vp.Embedding)
	if t, err := time.Parse(time.RFC3339Nano, updStr); err == nil {
		vp.UpdatedAt = t
	}
	return &vp, nil
}

func (s *Store) UpsertVoiceprint(vp models.Voiceprint) (models.Voiceprint, error) {
	vp.Name = strings.TrimSpace(vp.Name)
	if vp.Name == "" {
		return vp, errors.New("voiceprint name cannot be empty")
	}
	if vp.UpdatedAt.IsZero() {
		vp.UpdatedAt = models.UTCNow()
	}
	embBytes, err := json.Marshal(vp.Embedding)
	if err != nil {
		return vp, err
	}
	_, err = s.db.Exec(`
		INSERT INTO voiceprints (name, backend, embedding_json, sample_seconds, sample_count, updated_at)
		VALUES (?, ?, ?, ?, ?, ?)
		ON CONFLICT(name) DO UPDATE SET
			name = excluded.name,
			backend = excluded.backend,
			embedding_json = excluded.embedding_json,
			sample_seconds = excluded.sample_seconds,
			sample_count = excluded.sample_count,
			updated_at = excluded.updated_at
	`, vp.Name, vp.Backend, string(embBytes), vp.SampleSeconds, vp.SampleCount, vp.UpdatedAt.Format(time.RFC3339Nano))
	return vp, err
}

func (s *Store) DeleteVoiceprint(name string) (bool, error) {
	clean := strings.TrimSpace(name)
	if clean == "" {
		return false, nil
	}
	res, err := s.db.Exec(`DELETE FROM voiceprints WHERE name = ? COLLATE NOCASE`, clean)
	if err != nil {
		return false, err
	}
	n, _ := res.RowsAffected()
	return n > 0, nil
}
