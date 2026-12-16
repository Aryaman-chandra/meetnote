// Package voiceprint implements pure-Go, privacy-preserving acoustic voice
// signature extraction and cross-meeting speaker recognition (zero CGO, zero cloud).
//
// Only compact L2-normalized feature vectors (MFCC timbre excluding c0 loudness,
// delta-MFCC articulation, voiced F0 pitch distribution, and spectral shape) are
// persisted — never raw audio clips.
package voiceprint

import (
	"bytes"
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"math"
	"math/cmplx"
	"os"
	"os/exec"
	"regexp"
	"sort"
	"strings"
	"time"

	"github.com/Aryaman-chandra/meetnote/internal/models"
)

const (
	BackendAcousticV1   = "go-acoustic-v1"
	DefaultThreshold    = 0.86
	DefaultMargin       = 0.025
	MinSpeechSeconds    = 2.0
	MaxAnalyzedSeconds  = 45.0
	targetSampleRate    = 16000
	frameSize           = 400 // 25ms @ 16kHz
	frameHop            = 160 // 10ms @ 16kHz
	fftSize             = 512
	numMelBands         = 26
	numMFCC             = 20 // c0..c19; we keep c1..c19 (19 dims) for volume invariance
)

var genericSpeakerRe = regexp.MustCompile(`(?i)^(speaker\s*\d+|remote(\s*\d+)?|unknown(\s*\d+)?|person\s*\d+|participant\s*\d+|guest\s*\d+|me|you|user|host|interviewer|caller)$`)

// IsEnrollableSpeakerName returns true only when the user labels a speaker with
// a real name (e.g. "Monty", "Ashish") rather than a generic placeholder.
func IsEnrollableSpeakerName(name string) bool {
	s := strings.TrimSpace(name)
	if len(s) < 2 {
		return false
	}
	return !genericSpeakerRe.MatchString(s)
}

// StoredVoiceprint represents a speaker's saved signature for matching.
type StoredVoiceprint struct {
	Name          string
	Backend       string
	Embedding     []float64
	SampleSeconds float64
	SampleCount   int
}

// MatchResult describes an automatic speaker identification match.
type MatchResult struct {
	ClusterLabel string  `json:"cluster_label"`
	MatchedName  string  `json:"matched_name"`
	Similarity   float64 `json:"similarity"`
	SampleSec    float64 `json:"sample_seconds"`
}

// SegmentSpan is a time span [Start, End] in seconds.
type SegmentSpan struct {
	Start float64
	End   float64
}

// CleanSpansForSpeaker returns non-overlapping remote-track time spans belonging
// to targetSpeaker (avoiding cross-talk contamination from other speakers).
func CleanSpansForSpeaker(segments []models.TranscriptSegment, targetSpeaker string) []SegmentSpan {
	targetLow := strings.ToLower(strings.TrimSpace(targetSpeaker))
	var others []SegmentSpan
	var mine []SegmentSpan

	for _, s := range segments {
		if s.Track == "mic" {
			continue
		}
		if s.End <= s.Start {
			continue
		}
		if strings.ToLower(strings.TrimSpace(s.Speaker)) == targetLow {
			mine = append(mine, SegmentSpan{Start: s.Start, End: s.End})
		} else {
			others = append(others, SegmentSpan{Start: s.Start, End: s.End})
		}
	}

	var clean []SegmentSpan
	for _, m := range mine {
		if m.End-m.Start < 0.75 {
			continue
		}
		overlap := 0.0
		for _, o := range others {
			lo := math.Max(m.Start, o.Start)
			hi := math.Min(m.End, o.End)
			if hi > lo {
				overlap += hi - lo
			}
		}
		if overlap > 0.35 && overlap/(m.End-m.Start) > 0.25 {
			continue
		}
		clean = append(clean, m)
	}
	// Sort longest segments first so we capture the cleanest speech up to MaxAnalyzedSeconds
	sort.Slice(clean, func(i, j int) bool {
		return (clean[i].End - clean[i].Start) > (clean[j].End - clean[j].Start)
	})
	return clean
}

// LoadMono16kFloat loads a WAV (directly in Go) or Opus/other media (via ffmpeg)
// as normalized mono 16kHz float64 samples in [-1, 1].
func LoadMono16kFloat(audioPath string) ([]float64, error) {
	if samples, sr, err := readWAVMonoFloat(audioPath); err == nil && len(samples) > 0 {
		if sr == targetSampleRate {
			return samples, nil
		}
		return resampleLinear(samples, sr, targetSampleRate), nil
	}
	// Fallback: decode compressed audio (e.g. archived .opus) via ffmpeg to raw s16le pipe
	if _, err := exec.LookPath("ffmpeg"); err != nil {
		return nil, errors.New("cannot decode non-WAV audio without ffmpeg")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	out, err := exec.CommandContext(ctx, "ffmpeg",
		"-hide_banner", "-loglevel", "error",
		"-i", audioPath,
		"-ac", "1", "-ar", fmt.Sprintf("%d", targetSampleRate),
		"-f", "s16le", "-acodec", "pcm_s16le", "pipe:1",
	).Output()
	if err != nil || len(out) < 320 {
		return nil, fmt.Errorf("failed to decode audio %s: %w", audioPath, err)
	}
	n := len(out) / 2
	samples := make([]float64, n)
	for i := 0; i < n; i++ {
		samples[i] = float64(int16(binary.LittleEndian.Uint16(out[i*2:i*2+2]))) / 32768.0
	}
	return samples, nil
}

func readWAVMonoFloat(path string) ([]float64, int, error) {
	raw, err := os.ReadFile(path)
	if err != nil || len(raw) < 44 {
		return nil, 0, errors.New("invalid wav")
	}
	if string(raw[0:4]) != "RIFF" || string(raw[8:12]) != "WAVE" {
		return nil, 0, errors.New("not a riff wave file")
	}
	var channels, bits uint16
	var sampleRate uint32
	var audioFmt uint16
	var data []byte

	off := 12
	for off+8 <= len(raw) {
		chunkID := string(raw[off : off+4])
		chunkSize := int(binary.LittleEndian.Uint32(raw[off+4 : off+8]))
		off += 8
		if chunkID == "fmt " && off+16 <= len(raw) {
			audioFmt = binary.LittleEndian.Uint16(raw[off : off+2])
			channels = binary.LittleEndian.Uint16(raw[off+2 : off+4])
			sampleRate = binary.LittleEndian.Uint32(raw[off+4 : off+8])
			bits = binary.LittleEndian.Uint16(raw[off+14 : off+16])
		} else if chunkID == "data" {
			end := off + chunkSize
			if chunkSize == 0 || end > len(raw) {
				end = len(raw)
			}
			data = raw[off:end]
			break
		}
		if chunkSize < 0 {
			break
		}
		off += chunkSize
		if chunkSize%2 == 1 {
			off++
		}
	}
	if len(data) == 0 || channels == 0 || sampleRate == 0 || (audioFmt != 1 && audioFmt != 3) {
		return nil, 0, errors.New("unsupported wav format")
	}
	bps := int(bits) / 8
	if bps != 2 && bps != 4 {
		return nil, 0, errors.New("unsupported bit depth")
	}
	stride := int(channels) * bps
	nFrames := len(data) / stride
	samples := make([]float64, nFrames)
	for i := 0; i < nFrames; i++ {
		var sum float64
		for c := 0; c < int(channels); c++ {
			pos := i*stride + c*bps
			if audioFmt == 3 && bps == 4 {
				sum += float64(math.Float32frombits(binary.LittleEndian.Uint32(data[pos : pos+4])))
			} else if bps == 2 {
				sum += float64(int16(binary.LittleEndian.Uint16(data[pos:pos+2]))) / 32768.0
			} else {
				sum += float64(int32(binary.LittleEndian.Uint32(data[pos:pos+4]))) / 2147483648.0
			}
		}
		samples[i] = sum / float64(channels)
	}
	return samples, int(sampleRate), nil
}

func resampleLinear(in []float64, srcRate, dstRate int) []float64 {
	if srcRate <= 0 || dstRate <= 0 || len(in) == 0 || srcRate == dstRate {
		return in
	}
	ratio := float64(srcRate) / float64(dstRate)
	outLen := int(float64(len(in)) / ratio)
	out := make([]float64, outLen)
	for i := 0; i < outLen; i++ {
		pos := float64(i) * ratio
		idx := int(pos)
		frac := pos - float64(idx)
		if idx+1 < len(in) {
			out[i] = in[idx]*(1-frac) + in[idx+1]*frac
		} else if idx < len(in) {
			out[i] = in[idx]
		}
	}
	return out
}

// ExtractEmbeddingFromSpans computes a compact L2-normalized voiceprint vector
// from the given time spans inside mono 16kHz PCM samples.
// Returns (embedding, activeSpeechSeconds, error).
func ExtractEmbeddingFromSpans(samples []float64, spans []SegmentSpan) ([]float64, float64, error) {
	if len(samples) < frameSize || len(spans) == 0 {
		return nil, 0, errors.New("insufficient audio spans for voiceprint")
	}

	// Collect speech chunks up to MaxAnalyzedSeconds
	maxSamples := int(MaxAnalyzedSeconds * targetSampleRate)
	var collected []float64
	for _, sp := range spans {
		sIdx := max(0, int(sp.Start*targetSampleRate))
		eIdx := min(len(samples), int(sp.End*targetSampleRate))
		if eIdx-sIdx < frameSize {
			continue
		}
		need := maxSamples - len(collected)
		if need <= 0 {
			break
		}
		chunk := samples[sIdx:eIdx]
		if len(chunk) > need {
			chunk = chunk[:need]
		}
		collected = append(collected, chunk...)
	}
	return ExtractEmbeddingFromPCM(collected)
}

// ExtractEmbeddingFromPCM computes a ~62-dim L2-normalized voice signature directly from 16kHz mono PCM.
func ExtractEmbeddingFromPCM(pcm []float64) ([]float64, float64, error) {
	if len(pcm) < frameSize*10 {
		return nil, 0, errors.New("not enough audio for voiceprint")
	}

	nFrames := (len(pcm) - frameSize) / frameHop
	if nFrames < 20 {
		return nil, 0, errors.New("too few audio frames")
	}

	// 1. Frame RMS energy for adaptive VAD (ignore pauses/silence inside segments)
	energies := make([]float64, nFrames)
	for i := 0; i < nFrames; i++ {
		off := i * frameHop
		var e float64
		for j := 0; j < frameSize; j++ {
			v := pcm[off+j]
			e += v * v
		}
		energies[i] = math.Sqrt(e / float64(frameSize))
	}
	sortedE := append([]float64(nil), energies...)
	sort.Float64s(sortedE)
	p90 := sortedE[int(float64(len(sortedE)-1)*0.90)]
	if p90 < 1e-4 {
		return nil, 0, errors.New("audio segment is effectively silent")
	}
	energyThresh := math.Max(p90*0.18, 0.002)

	melFilters := buildMelFilterbank(fftSize, targetSampleRate, numMelBands, 80.0, 7600.0)
	hann := buildHannWindow(frameSize)
	dctCos := buildDCTMatrix(numMFCC, numMelBands)

	var mfccFrames [][]float64
	var pitches []float64
	var centroids, bandwidths, rolloffs, flatnesses []float64

	buf := make([]complex128, fftSize)
	power := make([]float64, fftSize/2+1)
	melE := make([]float64, numMelBands)

	for i := 0; i < nFrames; i++ {
		if energies[i] < energyThresh {
			continue
		}
		off := i * frameHop
		seg := pcm[off : off+frameSize]

		// Normalize frame RMS to unit amplitude so mic gain / speaker volume has ZERO effect on timbre!
		invRMS := 1.0 / (energies[i] + 1e-9)

		// Pre-emphasis + Hann window into FFT buffer
		for j := 0; j < frameSize; j++ {
			cur := seg[j] * invRMS
			prev := 0.0
			if j > 0 {
				prev = seg[j-1] * invRMS
			}
			buf[j] = complex((cur-0.97*prev)*hann[j], 0)
		}
		for j := frameSize; j < fftSize; j++ {
			buf[j] = 0
		}

		fftInPlace(buf)

		var totalPow, sumFreqPow, logPowSum float64
		binHz := float64(targetSampleRate) / float64(fftSize)
		for k := 0; k <= fftSize/2; k++ {
			re, im := real(buf[k]), imag(buf[k])
			p := re*re + im*im
			power[k] = p
			totalPow += p
			sumFreqPow += float64(k) * binHz * p
			logPowSum += math.Log(p + 1e-12)
		}
		if totalPow < 1e-12 {
			continue
		}

		// Spectral centroid, bandwidth, 85% rolloff, flatness
		cent := sumFreqPow / totalPow
		var varSum, cum float64
		rollHz := cent
		rollTarget := totalPow * 0.85
		foundRoll := false
		for k := 0; k <= fftSize/2; k++ {
			f := float64(k) * binHz
			d := f - cent
			varSum += d * d * power[k]
			cum += power[k]
			if !foundRoll && cum >= rollTarget {
				rollHz = f
				foundRoll = true
			}
		}
		bw := math.Sqrt(varSum / totalPow)
		geoMean := math.Exp(logPowSum / float64(fftSize/2+1))
		arithMean := totalPow / float64(fftSize/2+1)
		flat := geoMean / (arithMean + 1e-12)

		centroids = append(centroids, math.Log2(cent+1.0)/13.0)
		bandwidths = append(bandwidths, math.Log2(bw+1.0)/13.0)
		rolloffs = append(rolloffs, math.Log2(rollHz+1.0)/13.0)
		flatnesses = append(flatnesses, flat)

		// Mel filterbank energies -> log -> DCT -> MFCC c1..c19
		for m := 0; m < numMelBands; m++ {
			var s float64
			fb := melFilters[m]
			for k := 0; k <= fftSize/2; k++ {
				if fb[k] != 0 {
					s += fb[k] * power[k]
				}
			}
			melE[m] = math.Log(s + 1e-10)
		}
		cep := make([]float64, numMFCC-1)
		for c := 1; c < numMFCC; c++ {
			var s float64
			row := dctCos[c]
			for m := 0; m < numMelBands; m++ {
				s += melE[m] * row[m]
			}
			// Mild liftering to balance higher-order vocal tract formants
			lift := 1.0 + 11.0*math.Sin(math.Pi*float64(c)/22.0)
			cep[c-1] = (s * lift) / 100.0
		}
		mfccFrames = append(mfccFrames, cep)

		// Voiced pitch (F0) via normalized autocorrelation (70Hz..350Hz)
		if f0, ok := estimateVoicedF0(seg, targetSampleRate); ok {
			pitches = append(pitches, math.Log2(f0/70.0)/2.5) // roughly [0, 1] across 70..400Hz
		}
	}

	activeSec := float64(len(mfccFrames)) * float64(frameHop) / float64(targetSampleRate)
	if activeSec < MinSpeechSeconds || len(mfccFrames) < 40 {
		return nil, activeSec, fmt.Errorf("need at least %.1fs of clean speech (got %.1fs)", MinSpeechSeconds, activeSec)
	}

	// Build 69-dimensional acoustic signature:
	//   - 19 MFCC means (vocal tract timbre, weighted 1.4x)
	//   - 19 MFCC stds (timbral variance, weighted 0.7x)
	//   - 19 Delta-MFCC stds (speaking dynamics, weighted 0.6x)
	//   - 4  Log-F0 pitch quartiles (p25, median, p75, IQR, weighted 2.2x — strong speaker cue!)
	//   - 8  Spectral shape (centroid/bw/rolloff/flatness mean + std)
	dim := numMFCC - 1
	means := make([]float64, dim)
	stds := make([]float64, dim)
	dStds := make([]float64, dim)

	for _, fr := range mfccFrames {
		for d := 0; d < dim; d++ {
			means[d] += fr[d]
		}
	}
	invN := 1.0 / float64(len(mfccFrames))
	for d := 0; d < dim; d++ {
		means[d] *= invN
	}
	for _, fr := range mfccFrames {
		for d := 0; d < dim; d++ {
			diff := fr[d] - means[d]
			stds[d] += diff * diff
		}
	}
	for d := 0; d < dim; d++ {
		stds[d] = math.Sqrt(stds[d] * invN)
	}
	for i := 1; i < len(mfccFrames)-1; i++ {
		for d := 0; d < dim; d++ {
			delta := 0.5 * (mfccFrames[i+1][d] - mfccFrames[i-1][d])
			dStds[d] += delta * delta
		}
	}
	invD := 1.0 / float64(max(1, len(mfccFrames)-2))
	for d := 0; d < dim; d++ {
		dStds[d] = math.Sqrt(dStds[d] * invD)
	}

	vec := make([]float64, 0, dim*3+4+8)
	for d := 0; d < dim; d++ {
		vec = append(vec, means[d]*1.4)
	}
	for d := 0; d < dim; d++ {
		vec = append(vec, stds[d]*0.7)
	}
	for d := 0; d < dim; d++ {
		vec = append(vec, dStds[d]*0.6)
	}

	var p25, p50, p75, iqr float64
	if len(pitches) >= 10 {
		sort.Float64s(pitches)
		p25 = pitches[int(float64(len(pitches)-1)*0.25)]
		p50 = pitches[int(float64(len(pitches)-1)*0.50)]
		p75 = pitches[int(float64(len(pitches)-1)*0.75)]
		iqr = p75 - p25
	}
	vec = append(vec, p25*2.2, p50*2.6, p75*2.2, iqr*1.4)

	for _, arr := range [][]float64{centroids, bandwidths, rolloffs, flatnesses} {
		m, sd := meanStd(arr)
		vec = append(vec, m*1.2, sd*0.8)
	}

	return NormalizeL2(vec), math.Round(activeSec*100) / 100, nil
}

// MergeEmbeddings computes a weighted running average of an existing voiceprint
// and a newly enrolled sample, re-normalized to unit L2 length.
func MergeEmbeddings(oldVec []float64, oldSec float64, newVec []float64, newSec float64) []float64 {
	if len(oldVec) != len(newVec) || len(oldVec) == 0 {
		return NormalizeL2(newVec)
	}
	// Cap historical weight at 180s so voiceprints remain adaptive over time
	wOld := math.Min(math.Max(oldSec, 1.0), 180.0)
	wNew := math.Max(newSec, 1.0)
	out := make([]float64, len(newVec))
	for i := range out {
		out[i] = oldVec[i]*wOld + newVec[i]*wNew
	}
	return NormalizeL2(out)
}

func NormalizeL2(v []float64) []float64 {
	var sum float64
	for _, x := range v {
		sum += x * x
	}
	norm := math.Sqrt(sum)
	out := make([]float64, len(v))
	if norm < 1e-12 {
		return out
	}
	for i, x := range v {
		out[i] = x / norm
	}
	return out
}

func CosineSimilarity(a, b []float64) float64 {
	if len(a) == 0 || len(a) != len(b) {
		return 0
	}
	var dot, na, nb float64
	for i := range a {
		dot += a[i] * b[i]
		na += a[i] * a[i]
		nb += b[i] * b[i]
	}
	denom := math.Sqrt(na) * math.Sqrt(nb)
	if denom < 1e-12 {
		return 0
	}
	return dot / denom
}

// MatchClusters performs greedy 1-to-1 optimal assignment between diarized
// cluster embeddings and enrolled voiceprints, enforcing threshold & margin guards.
func MatchClusters(
	clusterEmbeddings map[string][]float64,
	clusterSeconds map[string]float64,
	enrolled []StoredVoiceprint,
	backend string,
	threshold float64,
) []MatchResult {
	if len(clusterEmbeddings) == 0 || len(enrolled) == 0 {
		return nil
	}
	if threshold <= 0 {
		threshold = DefaultThreshold
	}

	var compatible []StoredVoiceprint
	for _, vp := range enrolled {
		if vp.Backend == backend && len(vp.Embedding) > 0 {
			compatible = append(compatible, vp)
		}
	}
	if len(compatible) == 0 {
		return nil
	}

	type candidate struct {
		cluster string
		name    string
		score   float64
		margin  float64
	}
	var cands []candidate

	for cluster, emb := range clusterEmbeddings {
		type pair struct {
			name  string
			score float64
		}
		var scores []pair
		for _, vp := range compatible {
			scores = append(scores, pair{name: vp.Name, score: CosineSimilarity(emb, vp.Embedding)})
		}
		sort.Slice(scores, func(i, j int) bool { return scores[i].score > scores[j].score })
		best := scores[0]
		margin := 1.0
		if len(scores) > 1 {
			margin = best.score - scores[1].score
		}
		if best.score >= threshold && (len(scores) == 1 || margin >= DefaultMargin) {
			cands = append(cands, candidate{
				cluster: cluster,
				name:    best.name,
				score:   best.score,
				margin:  margin,
			})
		}
	}

	// Highest similarity first so each enrolled person matches at most one cluster per meeting
	sort.Slice(cands, func(i, j int) bool { return cands[i].score > cands[j].score })
	usedClusters := make(map[string]bool)
	usedNames := make(map[string]bool)
	var results []MatchResult
	for _, c := range cands {
		if usedClusters[c.cluster] || usedNames[c.name] {
			continue
		}
		usedClusters[c.cluster] = true
		usedNames[c.name] = true
		results = append(results, MatchResult{
			ClusterLabel: c.cluster,
			MatchedName:  c.name,
			Similarity:   math.Round(c.score*1000) / 1000,
			SampleSec:    clusterSeconds[c.cluster],
		})
	}
	return results
}

func estimateVoicedF0(frame []float64, sr int) (float64, bool) {
	// Zero-mean frame
	var mean float64
	for _, x := range frame {
		mean += x
	}
	mean /= float64(len(frame))
	var r0 float64
	zm := make([]float64, len(frame))
	for i, x := range frame {
		v := x - mean
		zm[i] = v
		r0 += v * v
	}
	if r0 < 1e-8 {
		return 0, false
	}

	minLag := sr / 350 // ~45 samples @ 16kHz (350 Hz)
	maxLag := sr / 70  // ~228 samples @ 16kHz (70 Hz)
	if maxLag >= len(frame)-1 {
		maxLag = len(frame) - 2
	}

	bestLag := -1
	bestVal := 0.0
	for lag := minLag; lag <= maxLag; lag++ {
		var num, e1, e2 float64
		n := len(zm) - lag
		for i := 0; i < n; i++ {
			a, b := zm[i], zm[i+lag]
			num += a * b
			e1 += a * a
			e2 += b * b
		}
		denom := math.Sqrt(e1 * e2)
		if denom < 1e-10 {
			continue
		}
		r := num / denom
		if r > bestVal {
			bestVal = r
			bestLag = lag
		}
	}
	if bestLag <= 0 || bestVal < 0.45 {
		return 0, false
	}
	return float64(sr) / float64(bestLag), true
}

func meanStd(vals []float64) (float64, float64) {
	if len(vals) == 0 {
		return 0, 0
	}
	var sum float64
	for _, v := range vals {
		sum += v
	}
	m := sum / float64(len(vals))
	var vsum float64
	for _, v := range vals {
		d := v - m
		vsum += d * d
	}
	return m, math.Sqrt(vsum / float64(len(vals)))
}

func buildHannWindow(n int) []float64 {
	w := make([]float64, n)
	for i := 0; i < n; i++ {
		w[i] = 0.5 * (1.0 - math.Cos(2.0*math.Pi*float64(i)/float64(n-1)))
	}
	return w
}

func hzToMel(hz float64) float64 { return 2595.0 * math.Log10(1.0+hz/700.0) }
func melToHz(mel float64) float64 { return 700.0 * (math.Pow(10.0, mel/2595.0) - 1.0) }

func buildMelFilterbank(nfft, sr, nBands int, fMin, fMax float64) [][]float64 {
	mMin, mMax := hzToMel(fMin), hzToMel(fMax)
	bins := make([]int, nBands+2)
	for i := 0; i < nBands+2; i++ {
		mel := mMin + (mMax-mMin)*float64(i)/float64(nBands+1)
		hz := melToHz(mel)
		b := int(math.Floor(float64(nfft+1) * hz / float64(sr)))
		if b < 0 {
			b = 0
		}
		if b > nfft/2 {
			b = nfft / 2
		}
		bins[i] = b
	}
	fb := make([][]float64, nBands)
	for m := 0; m < nBands; m++ {
		row := make([]float64, nfft/2+1)
		l, c, r := bins[m], bins[m+1], bins[m+2]
		if c > l {
			for k := l; k < c; k++ {
				row[k] = float64(k-l) / float64(c-l)
			}
		}
		if r > c {
			for k := c; k <= r; k++ {
				row[k] = float64(r-k) / float64(r-c)
			}
		}
		fb[m] = row
	}
	return fb
}

func buildDCTMatrix(nCoeffs, nBands int) [][]float64 {
	mat := make([][]float64, nCoeffs)
	for c := 0; c < nCoeffs; c++ {
		row := make([]float64, nBands)
		for m := 0; m < nBands; m++ {
			row[m] = math.Cos(math.Pi * float64(c) * (float64(m) + 0.5) / float64(nBands))
		}
		mat[c] = row
	}
	return mat
}

// fftInPlace performs an iterative radix-2 Cooley-Tukey FFT (len(a) must be power of 2).
func fftInPlace(a []complex128) {
	n := len(a)
	for i, j := 1, 0; i < n; i++ {
		bit := n >> 1
		for ; j&bit != 0; bit >>= 1 {
			j ^= bit
		}
		j ^= bit
		if i < j {
			a[i], a[j] = a[j], a[i]
		}
	}
	for l := 2; l <= n; l <<= 1 {
		ang := -2.0 * math.Pi / float64(l)
		wlen := cmplx.Rect(1, ang)
		for i := 0; i < n; i += l {
			w := complex(1, 0)
			half := l >> 1
			for j := 0; j < half; j++ {
				u := a[i+j]
				v := a[i+j+half] * w
				a[i+j] = u + v
				a[i+j+half] = u - v
				w *= wlen
			}
		}
	}
}

var _ = bytes.NewReader
