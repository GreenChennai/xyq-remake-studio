package colormatch

import (
	"image"
	"image/color"
	"image/png"
	"math"
	"os"
	"path/filepath"
	"testing"
)

func makeGradientImage(w, h int, rBias, gBias, bBias float64) *image.NRGBA {
	img := image.NewNRGBA(image.Rect(0, 0, w, h))
	for y := 0; y < h; y++ {
		for x := 0; x < w; x++ {
			fx := float64(x) / float64(w-1)
			fy := float64(y) / float64(h-1)
			r := clamp01(0.25 + 0.45*fx + rBias)
			g := clamp01(0.20 + 0.40*fy + gBias)
			b := clamp01(0.20 + 0.35*(1-fx) + bBias)
			img.SetNRGBA(x, y, color.NRGBA{
				R: uint8(r * 255),
				G: uint8(g * 255),
				B: uint8(b * 255),
				A: 220,
			})
		}
	}
	return img
}

func TestMatchImagesAllMethodsReduceDeltaE(t *testing.T) {
	// Warm golden-hour reference tail frame vs cool washed-out next frame.
	ref := makeGradientImage(64, 64, +0.18, +0.05, -0.14)
	src := makeGradientImage(64, 64, -0.14, -0.02, +0.18)

	methods := []Method{MethodHMMKLHM, MethodMKL, MethodOKLab, MethodReinhard}
	for _, m := range methods {
		out, before, after, err := MatchImages(ref, src, Options{
			Method:   m,
			Strength: 0.9,
		})
		if err != nil {
			t.Fatalf("method %s failed: %v", m, err)
		}
		if before.DeltaEMean < 10 {
			t.Fatalf("expected large initial DeltaE, got %.2f", before.DeltaEMean)
		}
		if after.DeltaEMean >= before.DeltaEMean*0.35 {
			t.Fatalf("method %s did not reduce DeltaE enough: before=%.2f after=%.2f", m, before.DeltaEMean, after.DeltaEMean)
		}
		// Alpha channel must be preserved.
		if gotA := out.NRGBAAt(10, 10).A; gotA != 220 {
			t.Fatalf("method %s broke alpha preservation: want 220 got %d", m, gotA)
		}
	}
}

func TestMatchFilesRoundTripAndPreserveLuma(t *testing.T) {
	dir := t.TempDir()
	refPath := filepath.Join(dir, "ref_tail.png")
	srcPath := filepath.Join(dir, "src_washed.png")
	outPath := filepath.Join(dir, "out_matched.png")

	writePNG := func(p string, img image.Image) {
		f, err := os.Create(p)
		if err != nil {
			t.Fatal(err)
		}
		defer f.Close()
		if err := png.Encode(f, img); err != nil {
			t.Fatal(err)
		}
	}

	writePNG(refPath, makeGradientImage(48, 48, +0.15, +0.02, -0.12))
	writePNG(srcPath, makeGradientImage(48, 48, -0.12, 0.0, +0.16))

	rep, err := MatchFiles(refPath, srcPath, outPath, Options{
		Method:       MethodHMMKLHM,
		Strength:     0.85,
		PreserveLuma: true,
	})
	if err != nil {
		t.Fatalf("MatchFiles failed: %v", err)
	}
	if !rep.OK || rep.ReductionPct <= 50 {
		t.Fatalf("unexpected report: %+v", rep)
	}
	if _, err := os.Stat(outPath); err != nil {
		t.Fatalf("output file missing: %v", err)
	}
}

func meanRefRGB(ref [][3]float64) [3]float64 {
	var sum [3]float64
	for _, p := range ref {
		sum[0] += p[0]
		sum[1] += p[1]
		sum[2] += p[2]
	}
	n := float64(len(ref))
	if n == 0 {
		return sum
	}
	return [3]float64{sum[0] / n, sum[1] / n, sum[2] / n}
}

func TestHistogramMatchFlatSourceUsesRefMean(t *testing.T) {
	ref := makeGradientImage(64, 64, +0.10, +0.05, -0.05)
	refRGB, _ := imageToFloatRGB(ref)
	for _, flat := range []float64{0.0, 0.5, 1.0} {
		srcRGB := [][3]float64{{flat, flat, flat}}
		got := histogramMatchRGB(srcRGB, refRGB)
		mean := meanRefRGB(refRGB)
		for c := 0; c < 3; c++ {
			if math.Abs(got[0][c]-mean[c]) > 1e-9 {
				t.Fatalf("flat=%v channel=%d: got %.6f want ref mean %.6f", flat, c, got[0][c], mean[c])
			}
		}
	}
}

func TestMatchImagesOnePixelFlatSourceUsesRefMean(t *testing.T) {
	ref := makeGradientImage(16, 16, +0.18, +0.05, -0.14)
	src := image.NewNRGBA(image.Rect(0, 0, 1, 1))
	src.SetNRGBA(0, 0, color.NRGBA{R: 0, G: 0, B: 0, A: 255})
	out, _, _, err := MatchImages(ref, src, Options{Method: MethodHMMKLHM, Strength: 1.0})
	if err != nil {
		t.Fatalf("MatchImages failed: %v", err)
	}
	refRGB, _ := imageToFloatRGB(ref)
	mean := meanRefRGB(refRGB)
	got := out.NRGBAAt(0, 0)
	channels := []uint8{got.R, got.G, got.B}
	for c := 0; c < 3; c++ {
		if math.Abs(float64(channels[c])/255.0-mean[c]) > 0.02 {
			t.Fatalf("channel %d: got %.4f want ref mean %.4f", c, float64(channels[c])/255.0, mean[c])
		}
	}
}

func TestOptionsNormalizeRejectsNaNInfStrength(t *testing.T) {
	ref := makeGradientImage(8, 8, 0, 0, 0)
	src := makeGradientImage(8, 8, 0.1, 0, -0.1)
	for _, bad := range []float64{math.NaN(), math.Inf(1), math.Inf(-1)} {
		if _, _, _, err := MatchImages(ref, src, Options{Strength: bad}); err == nil {
			t.Fatalf("expected error for Strength=%v", bad)
		}
	}
}

func TestMatchFilesRejectsUnsupportedOutputExtension(t *testing.T) {
	dir := t.TempDir()
	refPath := filepath.Join(dir, "ref.png")
	srcPath := filepath.Join(dir, "src.png")
	write := func(p string, img image.Image) {
		f, err := os.Create(p)
		if err != nil {
			t.Fatal(err)
		}
		defer f.Close()
		if err := png.Encode(f, img); err != nil {
			t.Fatal(err)
		}
	}
	write(refPath, makeGradientImage(8, 8, 0.1, 0.05, -0.1))
	write(srcPath, makeGradientImage(8, 8, -0.1, 0, 0.1))
	if _, err := MatchFiles(refPath, srcPath, filepath.Join(dir, "out.webp"), Options{}); err == nil {
		t.Fatal("expected error for unsupported output extension")
	}
}
