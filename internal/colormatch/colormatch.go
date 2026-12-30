// Package colormatch implements pure-Go perceptual and statistical color transfer
// algorithms (HM-MKL-HM, MKL, OKLab, Reinhard) designed to eliminate visible color
// and tone jumps between a previous video clip's extracted tail frame (--ref) and
// a washed/repainted next-shot keyframe (--src).
//
// References:
//   - hahnec/color-matcher (https://github.com/hahnec/color-matcher)
//   - Pitié & Kokaram (2007), "The Linear Monge-Kantorovitch Linear Colour Mapping"
//   - Reinhard et al. (2001), "Color Transfer between Images"
//   - Björn Ottosson (2020), "A perceptual color space for image processing (OKLab)"
//   - artboard skill scripts/_px_adjust.py (strength blending & alpha preservation)
package colormatch

import (
	"errors"
	"fmt"
	"image"
	"image/color"
	"image/jpeg"
	"image/png"
	"math"
	"os"
	"path/filepath"
	"strings"
)

// Method selects the color-matching algorithm.
type Method string

const (
	MethodHMMKLHM  Method = "hm-mkl-hm" // Default: Histogram Matching + MKL + Histogram Matching
	MethodMKL      Method = "mkl"       // Monge-Kantorovich Linear Colour Transfer
	MethodOKLab    Method = "oklab"     // Perceptual OKLab mean/std transfer
	MethodReinhard Method = "reinhard"  // Classic CIELAB mean/std transfer
)

// Options controls color matching behavior.
type Options struct {
	Method       Method  `json:"method"`
	Strength     float64 `json:"strength"`      // 0.0 .. 1.0 (default 0.85)
	PreserveLuma bool    `json:"preserve_luma"` // Keep source luminance (OKLab L), match chromaticity only
	JPEGQuality  int     `json:"jpeg_quality"`  // 1..100 when saving .jpg/.jpeg (default 95)
}

// ColorStats summarizes mean Lab difference between an image and the reference image.
type ColorStats struct {
	DeltaEMean float64 `json:"delta_e_mean"`
	DeltaL     float64 `json:"delta_l"`
	DeltaA     float64 `json:"delta_a"`
	DeltaB     float64 `json:"delta_b"`
}

// Report provides structured diagnostics before and after color matching.
type Report struct {
	OK           bool       `json:"ok"`
	Method       Method     `json:"method"`
	Strength     float64    `json:"strength"`
	PreserveLuma bool       `json:"preserve_luma"`
	RefPath      string     `json:"ref_path"`
	SrcPath      string     `json:"src_path"`
	OutPath      string     `json:"out_path"`
	SrcSize      string     `json:"src_size"`
	RefSize      string     `json:"ref_size"`
	Before       ColorStats `json:"before"`
	After        ColorStats `json:"after"`
	ReductionPct float64    `json:"reduction_pct"`
}

func (o *Options) normalize() error {
	if o.Method == "" {
		o.Method = MethodHMMKLHM
	}
	switch Method(strings.ToLower(strings.TrimSpace(string(o.Method)))) {
	case MethodHMMKLHM:
		o.Method = MethodHMMKLHM
	case MethodMKL:
		o.Method = MethodMKL
	case MethodOKLab:
		o.Method = MethodOKLab
	case MethodReinhard:
		o.Method = MethodReinhard
	default:
		return fmt.Errorf("不支持的调色算法 %q（可选: hm-mkl-hm | mkl | oklab | reinhard）", o.Method)
	}
	if math.IsNaN(o.Strength) || math.IsInf(o.Strength, 0) {
		return fmt.Errorf("调色强度 --strength 不能为 NaN 或 Inf")
	}
	if o.Strength < 0 {
		o.Strength = 0
	}
	if o.Strength > 1 {
		o.Strength = 1
	}
	if o.JPEGQuality <= 0 || o.JPEGQuality > 100 {
		o.JPEGQuality = 95
	}
	return nil
}

// MatchFiles loads refPath and srcPath, matches src's color distribution to ref,
// writes the result to outPath, and returns quantitative CIELAB ΔE diagnostics.
func MatchFiles(refPath, srcPath, outPath string, opts Options) (Report, error) {
	if err := opts.normalize(); err != nil {
		return Report{}, err
	}
	ext := strings.ToLower(filepath.Ext(outPath))
	if ext != ".png" && ext != ".jpg" && ext != ".jpeg" {
		return Report{}, fmt.Errorf("不支持的输出图片格式 %q（仅支持 .png/.jpg/.jpeg）", ext)
	}
	refImg, err := loadImage(refPath)
	if err != nil {
		return Report{}, fmt.Errorf("读取参考图 (--ref) 失败: %w", err)
	}
	srcImg, err := loadImage(srcPath)
	if err != nil {
		return Report{}, fmt.Errorf("读取待调色图 (--src) 失败: %w", err)
	}

	outImg, beforeStats, afterStats, err := MatchImages(refImg, srcImg, opts)
	if err != nil {
		return Report{}, err
	}
	if err := saveImage(outPath, outImg, opts.JPEGQuality); err != nil {
		return Report{}, fmt.Errorf("保存调色输出图 (--out) 失败: %w", err)
	}

	reduction := 0.0
	if beforeStats.DeltaEMean > 1e-6 {
		reduction = (beforeStats.DeltaEMean - afterStats.DeltaEMean) / beforeStats.DeltaEMean * 100.0
	}

	sb := srcImg.Bounds()
	rb := refImg.Bounds()
	return Report{
		OK:           true,
		Method:       opts.Method,
		Strength:     opts.Strength,
		PreserveLuma: opts.PreserveLuma,
		RefPath:      refPath,
		SrcPath:      srcPath,
		OutPath:      outPath,
		SrcSize:      fmt.Sprintf("%dx%d", sb.Dx(), sb.Dy()),
		RefSize:      fmt.Sprintf("%dx%d", rb.Dx(), rb.Dy()),
		Before:       beforeStats,
		After:        afterStats,
		ReductionPct: math.Round(reduction*100) / 100,
	}, nil
}

// MatchImages transfers the color grading of refImg onto srcImg while preserving
// srcImg's spatial structure and alpha channel.
func MatchImages(refImg, srcImg image.Image, opts Options) (*image.NRGBA, ColorStats, ColorStats, error) {
	if err := opts.normalize(); err != nil {
		return nil, ColorStats{}, ColorStats{}, err
	}
	refRGB, _ := imageToFloatRGB(refImg)
	srcRGB, srcAlpha := imageToFloatRGB(srcImg)
	if len(refRGB) == 0 || len(srcRGB) == 0 {
		return nil, ColorStats{}, ColorStats{}, errors.New("输入图片尺寸为空")
	}

	before := computeDistributionDeltaE(srcRGB, refRGB)

	var matched [][3]float64
	switch opts.Method {
	case MethodHMMKLHM:
		step1 := histogramMatchRGB(srcRGB, refRGB)
		step2 := mklTransferRGB(step1, refRGB)
		matched = histogramMatchRGB(step2, refRGB)
	case MethodMKL:
		matched = mklTransferRGB(srcRGB, refRGB)
	case MethodOKLab:
		matched = oklabTransferRGB(srcRGB, refRGB)
	case MethodReinhard:
		matched = reinhardLabTransferRGB(srcRGB, refRGB)
	}

	if opts.PreserveLuma {
		matched = preserveSourceOKLabLuma(srcRGB, matched)
	}

	// Blend matched result with original source using Strength (artboard _px_adjust style).
	outRGB := make([][3]float64, len(srcRGB))
	s := opts.Strength
	invS := 1.0 - s
	for i := range srcRGB {
		for c := 0; c < 3; c++ {
			v := srcRGB[i][c]*invS + matched[i][c]*s
			outRGB[i][c] = clamp01(v)
		}
	}

	after := computeDistributionDeltaE(outRGB, refRGB)
	outImg := floatRGBToNRGBA(srcImg.Bounds(), outRGB, srcAlpha)
	return outImg, before, after, nil
}

// --- Image I/O ---

func loadImage(p string) (image.Image, error) {
	f, err := os.Open(p)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	img, _, err := image.Decode(f)
	if err != nil {
		return nil, fmt.Errorf("解码图片 %s 失败（仅支持 PNG/JPEG）: %w", filepath.Base(p), err)
	}
	return img, nil
}

func saveImage(p string, img image.Image, jpegQuality int) error {
	dir := filepath.Dir(p)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return err
	}
	ext := strings.ToLower(filepath.Ext(p))
	if ext != ".png" && ext != ".jpg" && ext != ".jpeg" {
		return fmt.Errorf("不支持的输出图片格式 %q（仅支持 .png/.jpg/.jpeg）", ext)
	}
	tmp, err := os.CreateTemp(dir, "."+filepath.Base(p)+".*.tmp")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	cleanup := func() { _ = os.Remove(tmpName) }
	var encErr error
	switch ext {
	case ".jpg", ".jpeg":
		encErr = jpeg.Encode(tmp, img, &jpeg.Options{Quality: jpegQuality})
	default:
		encErr = png.Encode(tmp, img)
	}
	closeErr := tmp.Close()
	if encErr != nil {
		cleanup()
		return encErr
	}
	if closeErr != nil {
		cleanup()
		return closeErr
	}
	if err := os.Rename(tmpName, p); err != nil {
		cleanup()
		return err
	}
	return nil
}

func imageToFloatRGB(img image.Image) ([][3]float64, []uint8) {
	b := img.Bounds()
	w, h := b.Dx(), b.Dy()
	n := w * h
	rgb := make([][3]float64, n)
	alpha := make([]uint8, n)
	idx := 0
	for y := b.Min.Y; y < b.Max.Y; y++ {
		for x := b.Min.X; x < b.Max.X; x++ {
			c := color.NRGBAModel.Convert(img.At(x, y)).(color.NRGBA)
			rgb[idx][0] = float64(c.R) / 255.0
			rgb[idx][1] = float64(c.G) / 255.0
			rgb[idx][2] = float64(c.B) / 255.0
			alpha[idx] = c.A
			idx++
		}
	}
	return rgb, alpha
}

func floatRGBToNRGBA(bounds image.Rectangle, rgb [][3]float64, alpha []uint8) *image.NRGBA {
	w, h := bounds.Dx(), bounds.Dy()
	dst := image.NewNRGBA(image.Rect(0, 0, w, h))
	idx := 0
	for y := 0; y < h; y++ {
		rowOff := y * dst.Stride
		for x := 0; x < w; x++ {
			p := rowOff + x*4
			dst.Pix[p+0] = uint8(math.Round(clamp01(rgb[idx][0]) * 255.0))
			dst.Pix[p+1] = uint8(math.Round(clamp01(rgb[idx][1]) * 255.0))
			dst.Pix[p+2] = uint8(math.Round(clamp01(rgb[idx][2]) * 255.0))
			dst.Pix[p+3] = alpha[idx]
			idx++
		}
	}
	return dst
}

// --- 1. 1D CDF Histogram Matching (per channel, 1024 bins for smooth gradients) ---

const histBins = 1024

func histogramMatchRGB(src, ref [][3]float64) [][3]float64 {
	out := make([][3]float64, len(src))
	invMax := 1.0 / float64(histBins-1)

	for c := 0; c < 3; c++ {
		var srcHist, refHist [histBins]float64
		for i := range src {
			b := int(math.Round(clamp01(src[i][c]) * float64(histBins-1)))
			srcHist[b]++
		}
		for i := range ref {
			b := int(math.Round(clamp01(ref[i][c]) * float64(histBins-1)))
			refHist[b]++
		}

		// Zero-variance source channel (constant/pure-color): map to ref channel mean instead of
		// pushing the constant through an extreme CDF quantile.
		nonzeroSrcBins := 0
		refMinBin := -1
		for b := 0; b < histBins; b++ {
			if srcHist[b] > 0 {
				nonzeroSrcBins++
			}
			if refMinBin < 0 && refHist[b] > 0 {
				refMinBin = b
			}
		}
		if refMinBin < 0 {
			refMinBin = 0
		}
		if nonzeroSrcBins <= 1 {
			var sumRef float64
			for i := range ref {
				sumRef += clamp01(ref[i][c])
			}
			meanRef := 0.0
			if len(ref) > 0 {
				meanRef = sumRef / float64(len(ref))
			}
			for i := range src {
				out[i][c] = meanRef
			}
			continue
		}

		var srcCDF, refCDF [histBins]float64
		srcN := float64(len(src))
		refN := float64(len(ref))
		accS, accR := 0.0, 0.0
		for b := 0; b < histBins; b++ {
			accS += srcHist[b]
			accR += refHist[b]
			srcCDF[b] = accS / srcN
			refCDF[b] = accR / refN
		}

		// Monotonic two-pointer LUT with linear interpolation across flat CDF segments.
		var lut [histBins]float64
		j := 0
		for i := 0; i < histBins; i++ {
			target := srcCDF[i]
			if target <= 0 {
				lut[i] = float64(refMinBin) * invMax
				continue
			}
			for j < histBins-1 && refCDF[j] < target {
				j++
			}
			if j == 0 {
				lut[i] = 0
			} else {
				denom := refCDF[j] - refCDF[j-1]
				if denom > 1e-12 {
					t := (target - refCDF[j-1]) / denom
					lut[i] = (float64(j-1) + clamp01(t)) * invMax
				} else {
					lut[i] = float64(j) * invMax
				}
			}
		}

		for i := range src {
			v := clamp01(src[i][c]) * float64(histBins-1)
			lo := int(math.Floor(v))
			hi := lo + 1
			if hi >= histBins {
				out[i][c] = lut[histBins-1]
			} else {
				frac := v - float64(lo)
				out[i][c] = lut[lo]*(1-frac) + lut[hi]*frac
			}
		}
	}
	return out
}

// --- 2. Monge-Kantorovich Linear Colour Transfer (MKL) ---

type mat3 [3][3]float64

func meanAndCov(pixels [][3]float64) ([3]float64, mat3) {
	var mu [3]float64
	n := float64(len(pixels))
	for _, p := range pixels {
		mu[0] += p[0]
		mu[1] += p[1]
		mu[2] += p[2]
	}
	mu[0] /= n
	mu[1] /= n
	mu[2] /= n

	var cov mat3
	for _, p := range pixels {
		d0 := p[0] - mu[0]
		d1 := p[1] - mu[1]
		d2 := p[2] - mu[2]
		cov[0][0] += d0 * d0
		cov[0][1] += d0 * d1
		cov[0][2] += d0 * d2
		cov[1][1] += d1 * d1
		cov[1][2] += d1 * d2
		cov[2][2] += d2 * d2
	}
	denom := math.Max(1.0, n-1.0)
	cov[0][0] /= denom
	cov[0][1] /= denom
	cov[0][2] /= denom
	cov[1][0] = cov[0][1]
	cov[1][1] /= denom
	cov[1][2] /= denom
	cov[2][0] = cov[0][2]
	cov[2][1] = cov[1][2]
	cov[2][2] /= denom

	// Tikhonov regularization prevents singular covariance matrices on monochrome/flat images.
	const eps = 1e-6
	cov[0][0] += eps
	cov[1][1] += eps
	cov[2][2] += eps
	return mu, cov
}

func matMul(a, b mat3) mat3 {
	var r mat3
	for i := 0; i < 3; i++ {
		for j := 0; j < 3; j++ {
			r[i][j] = a[i][0]*b[0][j] + a[i][1]*b[1][j] + a[i][2]*b[2][j]
		}
	}
	return r
}

// jacobiSymmetricEigen computes eigenvalues and orthonormal eigenvectors (columns of V)
// for a 3x3 real symmetric matrix A = V * diag(w) * V^T.
func jacobiSymmetricEigen(a mat3) ([3]float64, mat3) {
	v := mat3{
		{1, 0, 0},
		{0, 1, 0},
		{0, 0, 1},
	}
	for iter := 0; iter < 50; iter++ {
		// Find largest off-diagonal element.
		p, q := 0, 1
		maxVal := math.Abs(a[0][1])
		if math.Abs(a[0][2]) > maxVal {
			p, q, maxVal = 0, 2, math.Abs(a[0][2])
		}
		if math.Abs(a[1][2]) > maxVal {
			p, q, maxVal = 1, 2, math.Abs(a[1][2])
		}
		if maxVal < 1e-13 {
			break
		}
		app := a[p][p]
		aqq := a[q][q]
		apq := a[p][q]
		tau := (aqq - app) / (2.0 * apq)
		var t float64
		if tau >= 0 {
			t = 1.0 / (tau + math.Sqrt(1.0+tau*tau))
		} else {
			t = -1.0 / (-tau + math.Sqrt(1.0+tau*tau))
		}
		c := 1.0 / math.Sqrt(1.0+t*t)
		s := t * c

		a[p][p] = app - t*apq
		a[q][q] = aqq + t*apq
		a[p][q] = 0
		a[q][p] = 0

		for r := 0; r < 3; r++ {
			if r != p && r != q {
				arp := a[r][p]
				arq := a[r][q]
				a[r][p] = c*arp - s*arq
				a[p][r] = a[r][p]
				a[r][q] = s*arp + c*arq
				a[q][r] = a[r][q]
			}
		}
		for r := 0; r < 3; r++ {
			vrp := v[r][p]
			vrq := v[r][q]
			v[r][p] = c*vrp - s*vrq
			v[r][q] = s*vrp + c*vrq
		}
	}
	return [3]float64{a[0][0], a[1][1], a[2][2]}, v
}

func symMatrixPow(a mat3, power float64) mat3 {
	w, v := jacobiSymmetricEigen(a)
	var d mat3
	for i := 0; i < 3; i++ {
		val := math.Max(w[i], 1e-9)
		d[i][i] = math.Pow(val, power)
	}
	var vt mat3
	for i := 0; i < 3; i++ {
		for j := 0; j < 3; j++ {
			vt[i][j] = v[j][i]
		}
	}
	return matMul(matMul(v, d), vt)
}

func mklTransferRGB(src, ref [][3]float64) [][3]float64 {
	muU, covU := meanAndCov(src)
	muV, covV := meanAndCov(ref)

	// T = Σ_u^{-1/2} (Σ_u^{1/2} Σ_v Σ_u^{1/2})^{1/2} Σ_u^{-1/2}
	sqrtU := symMatrixPow(covU, 0.5)
	invSqrtU := symMatrixPow(covU, -0.5)
	mid := matMul(matMul(sqrtU, covV), sqrtU)
	// Symmetrize mid against minor floating-point drift before eigendecomposition.
	mid[0][1] = 0.5 * (mid[0][1] + mid[1][0])
	mid[1][0] = mid[0][1]
	mid[0][2] = 0.5 * (mid[0][2] + mid[2][0])
	mid[2][0] = mid[0][2]
	mid[1][2] = 0.5 * (mid[1][2] + mid[2][1])
	mid[2][1] = mid[1][2]

	sqrtMid := symMatrixPow(mid, 0.5)
	T := matMul(matMul(invSqrtU, sqrtMid), invSqrtU)

	out := make([][3]float64, len(src))
	for i, p := range src {
		d0 := p[0] - muU[0]
		d1 := p[1] - muU[1]
		d2 := p[2] - muU[2]
		out[i][0] = clamp01(T[0][0]*d0 + T[0][1]*d1 + T[0][2]*d2 + muV[0])
		out[i][1] = clamp01(T[1][0]*d0 + T[1][1]*d1 + T[1][2]*d2 + muV[1])
		out[i][2] = clamp01(T[2][0]*d0 + T[2][1]*d1 + T[2][2]*d2 + muV[2])
	}
	return out
}

// --- 3. Perceptual OKLab Transfer & Luminance Preservation ---

func srgbToLinear(c float64) float64 {
	if c <= 0.04045 {
		return c / 12.92
	}
	return math.Pow((c+0.055)/1.055, 2.4)
}

func linearToSRGB(c float64) float64 {
	c = clamp01(c)
	if c <= 0.0031308 {
		return 12.92 * c
	}
	return 1.055*math.Pow(c, 1.0/2.4) - 0.055
}

func srgbToOKLab(rgb [3]float64) [3]float64 {
	r := srgbToLinear(rgb[0])
	g := srgbToLinear(rgb[1])
	b := srgbToLinear(rgb[2])

	l := math.Cbrt(0.4122214708*r + 0.5363325363*g + 0.0514459929*b)
	m := math.Cbrt(0.2119034982*r + 0.6806995451*g + 0.1073969566*b)
	s := math.Cbrt(0.0883024619*r + 0.2817188376*g + 0.6299787005*b)

	return [3]float64{
		0.2104542553*l + 0.7936177850*m - 0.0040720468*s,
		1.9779984951*l - 2.4285922050*m + 0.4505937099*s,
		0.0259040371*l + 0.7827717662*m - 0.8086757660*s,
	}
}

func oklabToSRGB(lab [3]float64) [3]float64 {
	l := lab[0] + 0.3963377774*lab[1] + 0.2158037573*lab[2]
	m := lab[0] - 0.1055613458*lab[1] - 0.0638541728*lab[2]
	s := lab[0] - 0.0894841775*lab[1] - 1.2914855480*lab[2]

	l3 := l * l * l
	m3 := m * m * m
	s3 := s * s * s

	r := +4.0767416621*l3 - 3.3077115913*m3 + 0.2309699292*s3
	g := -1.2684380046*l3 + 2.6097574011*m3 - 0.3413193965*s3
	b := -0.0041960863*l3 - 0.7034186147*m3 + 1.7076147010*s3
	return [3]float64{linearToSRGB(r), linearToSRGB(g), linearToSRGB(b)}
}

func meanStd3(data [][3]float64) ([3]float64, [3]float64) {
	var mu, sd [3]float64
	n := float64(len(data))
	for _, p := range data {
		mu[0] += p[0]
		mu[1] += p[1]
		mu[2] += p[2]
	}
	mu[0] /= n
	mu[1] /= n
	mu[2] /= n
	for _, p := range data {
		for c := 0; c < 3; c++ {
			d := p[c] - mu[c]
			sd[c] += d * d
		}
	}
	for c := 0; c < 3; c++ {
		sd[c] = math.Sqrt(sd[c]/n + 1e-10)
	}
	return mu, sd
}

func oklabTransferRGB(src, ref [][3]float64) [][3]float64 {
	srcLab := make([][3]float64, len(src))
	refLab := make([][3]float64, len(ref))
	for i, p := range src {
		srcLab[i] = srgbToOKLab(p)
	}
	for i, p := range ref {
		refLab[i] = srgbToOKLab(p)
	}
	muS, sdS := meanStd3(srcLab)
	muR, sdR := meanStd3(refLab)

	out := make([][3]float64, len(src))
	for i, p := range srcLab {
		var t [3]float64
		for c := 0; c < 3; c++ {
			ratio := math.Min(math.Max(sdR[c]/sdS[c], 0.25), 4.0)
			t[c] = (p[c]-muS[c])*ratio + muR[c]
		}
		out[i] = oklabToSRGB(t)
	}
	return out
}

func preserveSourceOKLabLuma(src, matched [][3]float64) [][3]float64 {
	out := make([][3]float64, len(src))
	for i := range src {
		sLab := srgbToOKLab(src[i])
		mLab := srgbToOKLab(matched[i])
		out[i] = oklabToSRGB([3]float64{sLab[0], mLab[1], mLab[2]})
	}
	return out
}

// --- 4. Classic Reinhard CIELAB Transfer & ΔE Diagnostics ---

func srgbToCIELAB(rgb [3]float64) [3]float64 {
	r := srgbToLinear(rgb[0])
	g := srgbToLinear(rgb[1])
	b := srgbToLinear(rgb[2])

	// D65 illuminant XYZ
	x := (0.4124564*r + 0.3575761*g + 0.1804375*b) / 0.95047
	y := (0.2126729*r + 0.7151522*g + 0.0721750*b) / 1.00000
	z := (0.0193339*r + 0.1191920*g + 0.9503041*b) / 1.08883

	f := func(t float64) float64 {
		if t > 0.008856 {
			return math.Cbrt(t)
		}
		return 7.787*t + 16.0/116.0
	}
	fx, fy, fz := f(x), f(y), f(z)
	return [3]float64{
		116.0*fy - 16.0,
		500.0 * (fx - fy),
		200.0 * (fy - fz),
	}
}

func cielabToSRGB(lab [3]float64) [3]float64 {
	fy := (lab[0] + 16.0) / 116.0
	fx := lab[1]/500.0 + fy
	fz := fy - lab[2]/200.0

	invF := func(t float64) float64 {
		t3 := t * t * t
		if t3 > 0.008856 {
			return t3
		}
		return (t - 16.0/116.0) / 7.787
	}
	x := invF(fx) * 0.95047
	y := invF(fy) * 1.00000
	z := invF(fz) * 1.08883

	r := +3.2404542*x - 1.5371385*y - 0.4985314*z
	g := -0.9692660*x + 1.8760108*y + 0.0415560*z
	b := +0.0556434*x - 0.2040259*y + 1.0572252*z
	return [3]float64{linearToSRGB(r), linearToSRGB(g), linearToSRGB(b)}
}

func reinhardLabTransferRGB(src, ref [][3]float64) [][3]float64 {
	srcLab := make([][3]float64, len(src))
	refLab := make([][3]float64, len(ref))
	for i, p := range src {
		srcLab[i] = srgbToCIELAB(p)
	}
	for i, p := range ref {
		refLab[i] = srgbToCIELAB(p)
	}
	muS, sdS := meanStd3(srcLab)
	muR, sdR := meanStd3(refLab)

	out := make([][3]float64, len(src))
	for i, p := range srcLab {
		var t [3]float64
		for c := 0; c < 3; c++ {
			ratio := math.Min(math.Max(sdR[c]/sdS[c], 0.25), 4.0)
			t[c] = (p[c]-muS[c])*ratio + muR[c]
		}
		out[i] = cielabToSRGB(t)
	}
	return out
}

// computeDistributionDeltaE measures the perceptual CIELAB distance between
// the global mean color of img and ref (standard metric for cross-cut seam continuity).
func computeDistributionDeltaE(img, ref [][3]float64) ColorStats {
	meanLab := func(pixels [][3]float64) [3]float64 {
		var sum [3]float64
		step := 1
		if len(pixels) > 200000 {
			step = len(pixels) / 200000
		}
		cnt := 0.0
		for i := 0; i < len(pixels); i += step {
			lab := srgbToCIELAB(pixels[i])
			sum[0] += lab[0]
			sum[1] += lab[1]
			sum[2] += lab[2]
			cnt++
		}
		return [3]float64{sum[0] / cnt, sum[1] / cnt, sum[2] / cnt}
	}
	mImg := meanLab(img)
	mRef := meanLab(ref)
	dL := mImg[0] - mRef[0]
	dA := mImg[1] - mRef[1]
	dB := mImg[2] - mRef[2]
	de := math.Sqrt(dL*dL + dA*dA + dB*dB)
	return ColorStats{
		DeltaEMean: round2(de),
		DeltaL:     round2(dL),
		DeltaA:     round2(dA),
		DeltaB:     round2(dB),
	}
}

func clamp01(v float64) float64 {
	if math.IsNaN(v) || v < 0 {
		return 0
	}
	if v > 1 {
		return 1
	}
	return v
}

func round2(v float64) float64 {
	return math.Round(v*100) / 100
}
