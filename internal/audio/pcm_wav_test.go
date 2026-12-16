package audio

import (
	"encoding/binary"
	"math"
	"path/filepath"
	"testing"
)

func TestStreamingWAVWriterResamplesFloat32StereoTo16kMono(t *testing.T) {
	dir := t.TempDir()
	outPath := filepath.Join(dir, "loopback.wav")

	w, err := NewStreamingWAVWriter(outPath, 16000, 1)
	if err != nil {
		t.Fatalf("NewStreamingWAVWriter: %v", err)
	}

	// Feed 1.0 second of 48 kHz stereo float32 (48000 frames) in 480-frame packets (10ms each)
	const srcRate = 48000
	const srcCh = 2
	const pktFrames = 480
	pkt := make([]byte, pktFrames*srcCh*4)
	for p := 0; p < 100; p++ {
		for i := 0; i < pktFrames; i++ {
			sampleIdx := p*pktFrames + i
			val := float32(0.5 * math.Sin(2*math.Pi*440*float64(sampleIdx)/srcRate))
			off := i * srcCh * 4
			binary.LittleEndian.PutUint32(pkt[off:off+4], math.Float32bits(val))
			binary.LittleEndian.PutUint32(pkt[off+4:off+8], math.Float32bits(val))
		}
		if err := w.WriteInterleaved(pkt, pktFrames, srcRate, srcCh, 32, true, false); err != nil {
			t.Fatalf("WriteInterleaved packet %d: %v", p, err)
		}
	}
	if err := w.Close(); err != nil {
		t.Fatalf("Close: %v", err)
	}

	dur := GetWAVDuration(outPath)
	if dur < 0.95 || dur > 1.05 {
		t.Fatalf("expected ~1.0s resampled 16kHz mono WAV, got %.3fs", dur)
	}
}
