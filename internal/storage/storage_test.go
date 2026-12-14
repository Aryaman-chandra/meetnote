package storage

import (
	"path/filepath"
	"strings"
	"testing"

	"github.com/Aryaman-chandra/meetnote/internal/models"
)

func TestSQLiteStoreCRUDFTS5AndExports(t *testing.T) {
	dir := t.TempDir()
	store, err := New(dir)
	if err != nil {
		t.Fatalf("New failed: %v", err)
	}
	defer store.Close()

	mDir := filepath.Join(dir, "meetings", "test-meet")
	m := models.Meeting{
		ID:              "abc1234567",
		Title:           "Q4 Architecture Review",
		CreatedAt:       models.UTCNow(),
		DurationSeconds: 185.0,
		Status:          models.StatusTranscribed,
		Directory:       mDir,
		SpeakerMap:      map[string]string{},
		Tags:            []string{"architecture", "go-port"},
		Bookmarks:       []models.Bookmark{{ID: "bm1", TimestampSeconds: 42.0, Label: "Port core to Go", CreatedAt: models.UTCNow()}},
	}
	if _, err := store.SaveMeeting(m); err != nil {
		t.Fatalf("SaveMeeting failed: %v", err)
	}

	segs := []models.TranscriptSegment{
		{Start: 0.0, End: 4.5, Speaker: "Me", Track: "mic", Text: "Let's migrate MeetNote core to Go for lower RAM."},
		{Start: 5.0, End: 9.2, Speaker: "Speaker 1", Track: "system", Text: "Thik hai ye mai dekh lunga, pure Go SQLite sounds great."},
	}
	if _, err := store.SaveTranscript(m.ID, segs); err != nil {
		t.Fatalf("SaveTranscript failed: %v", err)
	}

	notes := models.MeetingNotes{
		Overview:    "Decided to port MeetNote daemon and CLI to pure Go.",
		Decisions:   []models.DecisionItem{{Decision: "Adopt pure-Go SQLite FTS5", Timestamp: "00:05", Rationale: "Zero CGO cross-compilation", DecidedBy: []string{"Me", "Speaker 1"}}},
		ActionItems: []models.ActionItem{{Task: "Benchmark Go idle RAM", Owner: "Speaker 1", Timestamp: "00:08", Status: "open"}},
		GeneratedBy: "test",
		GeneratedAt: models.UTCNow(),
	}
	if _, err := store.SaveNotes(m.ID, notes); err != nil {
		t.Fatalf("SaveNotes failed: %v", err)
	}

	// FTS5 full-text search
	hits, err := store.Search("SQLite", 10)
	if err != nil || len(hits) == 0 {
		t.Fatalf("expected FTS5 hit for 'SQLite', err=%v hits=%+v", err, hits)
	}

	// Verify SRT and Markdown exports
	srt := RenderTranscriptSRT(segs)
	if !strings.Contains(srt, "00:00:00,000 --> 00:00:04,500") || !strings.Contains(srt, "Me: Let's migrate") {
		t.Fatalf("unexpected SRT output: %s", srt)
	}
	md := RenderNotesMarkdown(m, notes)
	if !strings.Contains(md, "Adopt pure-Go SQLite FTS5") || !strings.Contains(md, "Benchmark Go idle RAM") {
		t.Fatalf("unexpected notes markdown: %s", md)
	}

	// Echo-bleed deduplication: near-identical system bleed within 1.5s of mic segment
	merged := MergeAndDeduplicateTracks(
		[]models.TranscriptSegment{{Start: 10.0, End: 13.0, Speaker: "Me", Track: "mic", Text: "we should ship the beta release on Friday"}},
		[]models.TranscriptSegment{{Start: 10.4, End: 13.2, Speaker: "Speaker 1", Track: "system", Text: "we should ship the beta release on Friday"}},
		true,
	)
	if len(merged) != 1 || merged[0].Track != "system" {
		t.Fatalf("expected speaker-to-mic bleed deduplication to keep clean system track, got %+v", merged)
	}
}
