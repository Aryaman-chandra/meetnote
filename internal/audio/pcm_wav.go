package audio

import (
	"encoding/binary"
	"math"
	"os"
)

// StreamingWAVWriter writes 16-bit PCM WAV audio with arbitrary source-to-target
// channel downmixing and linear resampling, patching RIFF/data headers cleanly on Close.
type StreamingWAVWriter struct {
	f          *os.File
	dstRate    int
	dstCh      int
	dataBytes  uint32
	fracPos    float64
	prevSample []float64
	hasPrev    bool
}

func NewStreamingWAVWriter(path string, dstRate, dstCh int) (*StreamingWAVWriter, error) {
	if dstRate <= 0 {
		dstRate = 16000
	}
	if dstCh <= 0 {
		dstCh = 1
	}
	f, err := os.Create(path)
	if err != nil {
		return nil, err
	}
	hdr := make([]byte, 44)
	copy(hdr[0:4], "RIFF")
	copy(hdr[8:12], "WAVE")
	copy(hdr[12:16], "fmt ")
	binary.LittleEndian.PutUint32(hdr[16:20], 16)
	binary.LittleEndian.PutUint16(hdr[20:22], 1) // PCM
	binary.LittleEndian.PutUint16(hdr[22:24], uint16(dstCh))
	binary.LittleEndian.PutUint32(hdr[24:28], uint32(dstRate))
	binary.LittleEndian.PutUint32(hdr[28:32], uint32(dstRate*dstCh*2))
	binary.LittleEndian.PutUint16(hdr[32:34], uint16(dstCh*2))
	binary.LittleEndian.PutUint16(hdr[34:36], 16)
	copy(hdr[36:40], "data")
	if _, err := f.Write(hdr); err != nil {
		_ = f.Close()
		return nil, err
	}
	return &StreamingWAVWriter{
		f:          f,
		dstRate:    dstRate,
		dstCh:      dstCh,
		prevSample: make([]float64, dstCh),
	}, nil
}

// WriteInterleaved converts interleaved float32 (when isFloat=true) or PCM16 (isFloat=false)
// frames at (srcRate, srcCh) into the writer's target (dstRate, dstCh) 16-bit PCM stream.
func (w *StreamingWAVWriter) WriteInterleaved(raw []byte, numFrames, srcRate, srcCh, bitsPerSample int, isFloat, silent bool) error {
	if numFrames <= 0 || srcRate <= 0 || srcCh <= 0 {
		return nil
	}
	// Downmix/convert input frames to dstCh float64 samples in [-1, 1]
	inSamples := make([]float64, numFrames*w.dstCh)
	if !silent && len(raw) > 0 {
		bytesPerSample := bitsPerSample / 8
		if bytesPerSample <= 0 {
			bytesPerSample = 2
		}
		frameStride := srcCh * bytesPerSample
		for i := 0; i < numFrames; i++ {
			base := i * frameStride
			if base+frameStride > len(raw) {
				break
			}
			if w.dstCh == 1 {
				var sum float64
				for c := 0; c < srcCh; c++ {
					sum += readNormalizedSample(raw, base+c*bytesPerSample, bitsPerSample, isFloat)
				}
				inSamples[i] = sum / float64(srcCh)
			} else {
				for dc := 0; dc < w.dstCh; dc++ {
					sc := dc
					if sc >= srcCh {
						sc = srcCh - 1
					}
					inSamples[i*w.dstCh+dc] = readNormalizedSample(raw, base+sc*bytesPerSample, bitsPerSample, isFloat)
				}
			}
		}
	}

	// Fast path: identical sample rate
	if srcRate == w.dstRate {
		return w.writeFloatSamples(inSamples)
	}

	// Linear interpolation resampler preserving phase across packets
	step := float64(srcRate) / float64(w.dstRate)
	estOut := int(float64(numFrames)/step) + 4
	out := make([]float64, 0, estOut*w.dstCh)

	pos := w.fracPos
	for pos < float64(numFrames) {
		idx := int(math.Floor(pos))
		frac := pos - float64(idx)
		for dc := 0; dc < w.dstCh; dc++ {
			var s0, s1 float64
			if idx < 0 {
				if w.hasPrev {
					s0 = w.prevSample[dc]
				}
				s1 = inSamples[dc]
			} else if idx+1 < numFrames {
				s0 = inSamples[idx*w.dstCh+dc]
				s1 = inSamples[(idx+1)*w.dstCh+dc]
			} else {
				s0 = inSamples[(numFrames-1)*w.dstCh+dc]
				s1 = s0
			}
			out = append(out, s0+(s1-s0)*frac)
		}
		pos += step
	}
	w.fracPos = pos - float64(numFrames)
	for dc := 0; dc < w.dstCh; dc++ {
		w.prevSample[dc] = inSamples[(numFrames-1)*w.dstCh+dc]
	}
	w.hasPrev = true
	return w.writeFloatSamples(out)
}

func readNormalizedSample(raw []byte, off, bitsPerSample int, isFloat bool) float64 {
	if isFloat && bitsPerSample == 32 && off+4 <= len(raw) {
		v := math.Float32frombits(binary.LittleEndian.Uint32(raw[off : off+4]))
		return float64(v)
	}
	if bitsPerSample == 16 && off+2 <= len(raw) {
		return float64(int16(binary.LittleEndian.Uint16(raw[off:off+2]))) / 32768.0
	}
	if bitsPerSample == 32 && off+4 <= len(raw) {
		return float64(int32(binary.LittleEndian.Uint32(raw[off:off+4]))) / 2147483648.0
	}
	if bitsPerSample == 24 && off+3 <= len(raw) {
		v := int32(raw[off]) | int32(raw[off+1])<<8 | int32(raw[off+2])<<16
		if v&0x800000 != 0 {
			v |= ^0xFFFFFF
		}
		return float64(v) / 8388608.0
	}
	return 0
}

func (w *StreamingWAVWriter) writeFloatSamples(samples []float64) error {
	if len(samples) == 0 {
		return nil
	}
	buf := make([]byte, len(samples)*2)
	for i, s := range samples {
		if s > 1.0 {
			s = 1.0
		} else if s < -1.0 {
			s = -1.0
		}
		v := int16(math.Round(s * 32767.0))
		binary.LittleEndian.PutUint16(buf[i*2:i*2+2], uint16(v))
	}
	n, err := w.f.Write(buf)
	w.dataBytes += uint32(n)
	return err
}

func (w *StreamingWAVWriter) Close() error {
	if w.f == nil {
		return nil
	}
	var b4 [4]byte
	binary.LittleEndian.PutUint32(b4[:], 36+w.dataBytes)
	_, _ = w.f.WriteAt(b4[:], 4)
	binary.LittleEndian.PutUint32(b4[:], w.dataBytes)
	_, _ = w.f.WriteAt(b4[:], 40)
	err := w.f.Close()
	w.f = nil
	return err
}
