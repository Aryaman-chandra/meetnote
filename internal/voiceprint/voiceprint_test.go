package voiceprint

import (
	"math"
	"testing"
)

// synthVoice creates a synthetic vowel-like human voice at fundamental frequency f0
// with distinct formant peaks (f1, f2) and subtle natural vibrato & amplitude modulation.
func synthVoice(f0, f1, f2, gain, durSec float64, phaseShift float64) []float64 {
	const sr = 16000
	n := int(durSec * sr)
	out := make([]float64, n)
	for i := 0; i < n; i++ {
		t := float64(i) / sr
		// Mild syllabic envelope + vibrato
		env := 0.65 + 0.35*math.Sin(2*math.Pi*3.5*t+phaseShift)
		vib := 1.0 + 0.015*math.Sin(2*math.Pi*5.0*t+phaseShift)
		var s float64
		for h := 1; h <= 24; h++ {
			freq := f0 * float64(h) * vib
			if freq >= 7500 {
				break
			}
			// Two vocal-tract formant resonances (Gaussian spectral envelope)
			w1 := math.Exp(-0.5 * math.Pow((freq-f1)/140.0, 2))
			w2 := 0.7 * math.Exp(-0.5*math.Pow((freq-f2)/240.0, 2))
			amp := (0.15 + w1 + w2) / math.Pow(float64(h), 0.35)
			s += amp * math.Sin(2*math.Pi*freq*t+float64(h)*phaseShift)
		}
		out[i] = gain * env * (s / 8.0)
	}
	return out
}

func TestIsEnrollableSpeakerName(t *testing.T) {
	yes := []string{"Monty", "Ashish", "Priya Sharma", "Dr. Rao"}
	for _, n := range yes {
		if !IsEnrollableSpeakerName(n) {
			t.Fatalf("expected %q to be enrollable", n)
		}
	}
	no := []string{"", " ", "A", "Speaker 1", "speaker 12", "Remote", "Remote 2", "Me", "Unknown", "Guest 1"}
	for _, n := range no {
		if IsEnrollableSpeakerName(n) {
			t.Fatalf("expected generic label %q NOT to be enrollable", n)
		}
	}
}

func TestVoiceprintDistinguishesSpeakersAcrossVolumeAndMatchesOneToOne(t *testing.T) {
	// 3 distinct speakers:
	//   Monty  (baritone: 112Hz, F1=480Hz, F2=1150Hz)
	//   Priya  (soprano:  235Hz, F1=780Hz, F2=2200Hz)
	//   Ashish (unknown:  162Hz, F1=620Hz, F2=1680Hz)
	montyEnrollPCM := synthVoice(112, 480, 1150, 0.8, 4.0, 0.1)
	priyaEnrollPCM := synthVoice(235, 780, 2200, 0.7, 4.0, 0.4)

	montyEmb, montySec, err := ExtractEmbeddingFromPCM(montyEnrollPCM)
	if err != nil {
		t.Fatalf("Monty enroll failed: %v", err)
	}
	priyaEmb, priyaSec, err := ExtractEmbeddingFromPCM(priyaEnrollPCM)
	if err != nil {
		t.Fatalf("Priya enroll failed: %v", err)
	}

	// Next meeting: Monty speaks quieter (gain=0.25 vs 0.8!), Priya speaks louder, Ashish is new!
	montyTestEmb, sec1, err := ExtractEmbeddingFromPCM(synthVoice(114, 490, 1170, 0.25, 3.5, 1.7))
	if err != nil {
		t.Fatalf("Monty test failed: %v", err)
	}
	priyaTestEmb, sec2, err := ExtractEmbeddingFromPCM(synthVoice(232, 770, 2180, 0.95, 3.5, 2.3))
	if err != nil {
		t.Fatalf("Priya test failed: %v", err)
	}
	ashishTestEmb, sec3, err := ExtractEmbeddingFromPCM(synthVoice(162, 620, 1680, 0.6, 3.5, 0.9))
	if err != nil {
		t.Fatalf("Ashish test failed: %v", err)
	}

	simMM := CosineSimilarity(montyEmb, montyTestEmb)
	simMP := CosineSimilarity(montyEmb, priyaTestEmb)
	t.Logf("Cosine similarity: Monty-Monty=%.3f (different gain!), Monty-Priya=%.3f", simMM, simMP)
	if simMM < 0.90 {
		t.Fatalf("expected high volume-invariant self-similarity for Monty, got %.3f", simMM)
	}
	if simMP >= simMM-0.10 {
		t.Fatalf("expected clear separation between Monty and Priya: MM=%.3f MP=%.3f", simMM, simMP)
	}

	enrolled := []StoredVoiceprint{
		{Name: "Monty", Backend: BackendAcousticV1, Embedding: montyEmb, SampleSeconds: montySec, SampleCount: 1},
		{Name: "Priya", Backend: BackendAcousticV1, Embedding: priyaEmb, SampleSeconds: priyaSec, SampleCount: 1},
	}
	matches := MatchClusters(
		map[string][]float64{
			"Speaker 1": montyTestEmb,
			"Speaker 2": priyaTestEmb,
			"Speaker 3": ashishTestEmb,
		},
		map[string]float64{"Speaker 1": sec1, "Speaker 2": sec2, "Speaker 3": sec3},
		enrolled,
		BackendAcousticV1,
		DefaultThreshold,
	)

	got := make(map[string]string)
	for _, m := range matches {
		got[m.ClusterLabel] = m.MatchedName
	}
	if got["Speaker 1"] != "Monty" {
		t.Fatalf("expected Speaker 1 -> Monty, got matches=%+v", matches)
	}
	if got["Speaker 2"] != "Priya" {
		t.Fatalf("expected Speaker 2 -> Priya, got matches=%+v", matches)
	}
	if _, matchedAshish := got["Speaker 3"]; matchedAshish {
		t.Fatalf("unknown speaker Ashish should remain unlabeled, got %q", got["Speaker 3"])
	}
}
