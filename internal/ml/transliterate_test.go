package ml

import (
	"strings"
	"testing"
)

func TestTransliterateConversationalHindi(t *testing.T) {
	got := DevanagariToHinglish("ठीक है ये मैं देख लूंगा")
	want := "thik hai ye mai dekh lunga"
	if got != want {
		t.Fatalf("got %q, want %q", got, want)
	}
}

func TestTransliterateMixedHindiEnglish(t *testing.T) {
	got := DevanagariToHinglish("कल sprint planning में API deploy करेंगे")
	low := strings.ToLower(got)
	for _, sub := range []string{"kal", "sprint planning", "api deploy", "karenge"} {
		if !strings.Contains(low, sub) {
			t.Fatalf("expected %q to contain %q", got, sub)
		}
	}
	if HasDevanagari(got) {
		t.Fatalf("expected zero remaining Devanagari runes in %q", got)
	}
}

func TestTransliterateNuktaPrecomposedAndDecomposed(t *testing.T) {
	// Precomposed \u095b (ज़) and \u095e (फ़) vs decomposed ज+़ / फ+़
	a := DevanagariToHinglish("\u095bरूरी \u095eाइल")
	b := DevanagariToHinglish("जरूरी फ़ाइल")
	if HasDevanagari(a) || HasDevanagari(b) {
		t.Fatalf("Devanagari remained: a=%q b=%q", a, b)
	}
	if !strings.HasPrefix(strings.ToLower(a), "z") {
		t.Fatalf("expected precomposed nukta z prefix, got %q", a)
	}
}

func TestResolveSTTLanguage(t *testing.T) {
	lang, rom, prompt := ResolveSTTLanguage("hinglish")
	if lang != "hi" || !rom || prompt == "" {
		t.Fatalf("hinglish mismatch: lang=%q rom=%v prompt=%q", lang, rom, prompt)
	}
	lang, rom, _ = ResolveSTTLanguage("auto")
	if lang != "" || rom {
		t.Fatalf("auto mismatch: lang=%q rom=%v", lang, rom)
	}
	lang, rom, _ = ResolveSTTLanguage("en")
	if lang != "en" || rom {
		t.Fatalf("en mismatch: lang=%q rom=%v", lang, rom)
	}
}
